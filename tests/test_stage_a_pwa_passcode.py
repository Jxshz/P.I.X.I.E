import json
import struct
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from backend.main import app
from backend.security.passcode import (
    hash_passcode,
    is_passcode_configured,
    verify_passcode,
)

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(app)


def _read_png_dimensions(path: Path) -> tuple[int, int]:
    raw = path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


def test_pwa_manifest_icons_and_service_worker():
    icons_dir = ROOT / "frontend" / "icons"
    assert _read_png_dimensions(icons_dir / "icon-192.png") == (192, 192)
    assert _read_png_dimensions(icons_dir / "icon-512.png") == (512, 512)
    assert _read_png_dimensions(icons_dir / "apple-touch-icon.png") == (180, 180)

    manifest = json.loads(
        (ROOT / "frontend" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["name"] == "P.I.X.I.E."
    assert manifest["short_name"] == "P.I.X.I.E."
    assert manifest["display"] == "standalone"
    assert manifest["background_color"] == "#000000"
    assert manifest["theme_color"] == "#000000"
    assert manifest["start_url"] == "/"
    icon_srcs = {entry["src"] for entry in manifest["icons"]}
    assert "/icons/icon-192.png" in icon_srcs
    assert "/icons/icon-512.png" in icon_srcs

    sw_path = ROOT / "frontend" / "sw.js"
    sw_src = sw_path.read_text(encoding="utf-8")
    assert "SHELL_ASSET_SET" in sw_src
    assert "/chat" not in sw_src
    assert "/sessions" not in sw_src
    assert "/usage" not in sw_src
    assert "request.method !== 'GET'" in sw_src
    assert (
        subprocess.run(["node", "--check", str(sw_path)], check=False).returncode == 0
    )

    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'rel="manifest"' in html
    assert 'href="manifest.json"' in html
    assert 'rel="apple-touch-icon"' in html
    assert 'href="icons/apple-touch-icon.png"' in html
    assert 'name="apple-mobile-web-app-capable"' in html


def test_pwa_assets_remain_public_under_auth(monkeypatch):
    monkeypatch.setenv("PIXIE_API_TOKEN", "pwa-api-token")
    monkeypatch.setenv("PIXIE_PASSCODE", "1357")

    for path in (
        "/manifest.json",
        "/sw.js",
        "/icons/icon-192.png",
        "/icons/icon-512.png",
        "/icons/apple-touch-icon.png",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"Expected public 200 for {path}"

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "passcode_required": True}


def test_salted_sha256_passcode_hashing_and_verification(monkeypatch):
    h1 = hash_passcode("9944")
    h2 = hash_passcode("9944")
    assert h1 != h2
    assert h1.startswith("sha256$")

    monkeypatch.setenv("PIXIE_PASSCODE_HASH", h1)
    assert is_passcode_configured() is True
    assert verify_passcode("9944") is True
    assert verify_passcode("0000") is False

    # Malformed hash fails closed
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", "not-a-valid-hash")
    assert is_passcode_configured() is True
    assert verify_passcode("9944") is False


def test_passcode_gate_disabled_by_default():
    assert is_passcode_configured() is False
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/sessions").status_code == 200
    assert client.get("/usage/history").status_code == 200
    assert client.post("/api/auth/unlock", json={"passcode": "1234"}).status_code == 400


def test_passcode_gate_enforced_and_unlock_lock_lifecycle(monkeypatch):
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("4242"))

    protected = [
        ("POST", "/chat", {"message": "Hi"}),
        ("POST", "/voice", {"message": "Hi"}),
        ("POST", "/confirm", {"confirmation_id": "c1", "approved": False}),
        ("GET", "/sessions", None),
        ("POST", "/sessions", {"title": "Locked"}),
        ("GET", "/sessions/default", None),
        ("PATCH", "/sessions/default", {"title": "Renamed"}),
        ("DELETE", "/sessions/default", None),
        ("GET", "/sessions/default/messages", None),
        ("GET", "/usage/history", None),
    ]
    for method, path, body in protected:
        resp = client.request(method, path, json=body)
        assert resp.status_code == 401, f"{method} {path} should require unlock"
        assert resp.headers.get("www-authenticate") == "Pixie-Unlock"
        assert resp.json()["passcode_required"] is True

    # Tampered token rejected
    assert (
        client.get("/sessions", headers={"X-Pixie-Unlock": "bad.token.sig"}).status_code
        == 401
    )

    # Wrong passcode rejected
    bad_unlock = client.post("/api/auth/unlock", json={"passcode": "0000"})
    assert bad_unlock.status_code == 401
    assert bad_unlock.headers.get("www-authenticate") == "Pixie-Unlock"

    # Valid passcode unlocks and issues X-Pixie-Unlock token
    unlock_res = client.post("/api/auth/unlock", json={"passcode": "4242"})
    assert unlock_res.status_code == 200
    unlock_token = unlock_res.headers.get("X-Pixie-Unlock")
    assert unlock_token
    assert unlock_res.json()["unlocked"] is True
    assert unlock_res.json()["token"] == unlock_token

    unlock_headers = {"X-Pixie-Unlock": unlock_token}
    created = client.post(
        "/sessions", json={"title": "Unlocked Session"}, headers=unlock_headers
    )
    assert created.status_code == 201
    sid = created.json()["id"]

    assert client.get("/sessions", headers=unlock_headers).status_code == 200
    assert client.get(f"/sessions/{sid}", headers=unlock_headers).status_code == 200
    assert (
        client.get(f"/sessions/{sid}/messages", headers=unlock_headers).status_code
        == 200
    )
    assert client.get("/usage/history", headers=unlock_headers).status_code == 200
    assert (
        client.post(
            "/confirm",
            json={"confirmation_id": "missing", "approved": False, "session_id": sid},
            headers=unlock_headers,
        ).status_code
        == 200
    )

    mock_comp = MagicMock()
    mock_choice = MagicMock()
    mock_msg = MagicMock()
    mock_msg.content = "Unlocked reply"
    mock_msg.tool_calls = None
    mock_choice.message = mock_msg
    mock_comp.choices = [mock_choice]
    mock_comp.usage = None
    with patch(
        "backend.agent.core.AsyncGroq",
        return_value=MagicMock(
            chat=MagicMock(
                completions=MagicMock(create=AsyncMock(return_value=mock_comp))
            )
        ),
    ):
        from backend.main import session_manager

        target_agent = session_manager.get_session(sid)
        target_agent.client.chat.completions.create = AsyncMock(return_value=mock_comp)
        assert (
            client.post(
                "/chat",
                json={"message": "Hello", "session_id": sid},
                headers=unlock_headers,
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/voice",
                json={"message": "Hello voice", "session_id": sid},
                headers=unlock_headers,
            ).status_code
            == 200
        )

    # Immediate re-lock revokes token
    lock_res = client.post("/api/auth/lock", headers=unlock_headers)
    assert lock_res.status_code == 200
    assert lock_res.json()["locked"] is True
    assert client.get("/sessions", headers=unlock_headers).status_code == 401
    assert client.get("/usage/history", headers=unlock_headers).status_code == 401


def test_passcode_unlock_rate_limit_and_ttl(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setenv("PIXIE_PASSCODE", "pass-9876")
    monkeypatch.setenv("PIXIE_UNLOCK_TTL_MINUTES", "2")

    # 5 failed attempts allowed; 6th attempt within 60s returns 429 even with correct passcode
    for _ in range(5):
        r = client.post("/api/auth/unlock", json={"passcode": "wrong"})
        assert r.status_code == 401

    blocked = client.post("/api/auth/unlock", json={"passcode": "pass-9876"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1

    # Advancing past 60s clears the lockout window
    now += 61.0
    ok = client.post("/api/auth/unlock", json={"passcode": "pass-9876"})
    assert ok.status_code == 200
    token = ok.headers["X-Pixie-Unlock"]
    assert client.get("/sessions", headers={"X-Pixie-Unlock": token}).status_code == 200

    # Advancing past 2-minute TTL expires token
    now += 121.0
    assert client.get("/sessions", headers={"X-Pixie-Unlock": token}).status_code == 401


def test_passcode_lock_without_header_invalidates_all_tokens(monkeypatch):
    monkeypatch.setenv("PIXIE_PASSCODE", "alpha-pass")
    tok = client.post("/api/auth/unlock", json={"passcode": "alpha-pass"}).headers[
        "X-Pixie-Unlock"
    ]
    assert client.get("/sessions", headers={"X-Pixie-Unlock": tok}).status_code == 200

    assert client.post("/api/auth/lock").status_code == 200
    assert client.get("/sessions", headers={"X-Pixie-Unlock": tok}).status_code == 401


def test_frontend_passcode_overlay_and_lock_button():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    header_part = html.split("</header>", 1)[0]
    dashboard_part = html.split('id="usage-dashboard"', 1)[1].split("</section>", 1)[0]

    assert 'id="passcode-lock-overlay"' in html
    assert 'id="passcode-lock-form"' in html
    assert 'id="passcode-input"' in html
    assert 'id="passcode-unlock-btn"' in html
    assert 'id="passcode-error"' in html
    assert 'id="lock-session-btn"' not in header_part
    assert 'id="lock-session-btn"' in dashboard_part

    assert ".passcode-lock-overlay" in css
    assert ".passcode-lock-card" in css
    assert ".lock-action-btn" in css

    assert "passcode_required" in js
    assert "sessionStorage" in js
    assert "X-Pixie-Unlock" in js
    assert "/api/auth/unlock" in js
    assert "/api/auth/lock" in js
    assert (
        subprocess.run(
            ["node", "--check", str(ROOT / "frontend" / "app.js")], check=False
        ).returncode
        == 0
    )
