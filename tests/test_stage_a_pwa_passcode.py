import json
import struct
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

import backend.main as main_module
from backend.security.passcode import (
    DEFAULT_UNLOCK_TTL_MINUTES,
    STORAGE_UNLOCK_HEADER_NAME,
    hash_passcode,
    is_passcode_configured,
    verify_passcode,
)

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _read_png_dimensions(path: Path) -> tuple[int, int]:
    raw = path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


def _mock_completion(content=None, tool_calls=None):
    comp = MagicMock()
    choice = MagicMock()
    msg = MagicMock()
    msg.content = content
    msg.tool_calls = tool_calls
    choice.message = msg
    comp.choices = [choice]
    comp.usage = None
    return comp


def _mock_tool_call(tc_id: str, name: str, arguments: dict):
    tc = MagicMock()
    tc.id = tc_id
    tc.function = MagicMock()
    tc.function.name = name
    tc.function.arguments = json.dumps(arguments)
    return tc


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


def test_pwa_assets_remain_public_under_api_token(monkeypatch):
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

    assert client.get("/health").json() == {"status": "ok"}


def test_storage_tools_marked_requires_storage_passcode():
    agent = main_module.session_manager.create_session(title="Tool Flags")
    gated_tools = (
        "read_file",
        "list_directory",
        "search_files",
        "write_file",
        "create_directory",
        "move_file",
        "delete_file",
    )
    for name in gated_tools:
        tool = agent.tool_registry.get_tool(name)
        assert tool.requires_storage_passcode is True, f"{name} must require passcode"

    for non_storage in ("system_diagnostics", "list_events", "read_emails"):
        tool = agent.tool_registry.get_tool(non_storage)
        assert tool.requires_storage_passcode is False


def test_salted_sha256_hashing_and_disabled_by_default(monkeypatch):
    assert DEFAULT_UNLOCK_TTL_MINUTES == 15.0
    assert STORAGE_UNLOCK_HEADER_NAME == "X-Pixie-Storage-Unlock"
    assert is_passcode_configured() is False
    assert (
        client.post("/api/storage/unlock", json={"passcode": "1234"}).status_code == 400
    )

    h1 = hash_passcode("9944")
    h2 = hash_passcode("9944")
    assert h1 != h2
    assert h1.startswith("sha256$")

    monkeypatch.setenv("PIXIE_PASSCODE_HASH", h1)
    assert is_passcode_configured() is True
    assert verify_passcode("9944") is True
    assert verify_passcode("0000") is False


def test_normal_chat_and_non_storage_tools_remain_accessible(monkeypatch):
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("4242"))

    sid = client.post("/sessions", json={"title": "Normal Chat"}).json()["id"]
    target_agent = main_module.session_manager.get_session(sid)
    target_agent.governor.tpm_limit = 1000000
    target_agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[_mock_tool_call("tc-diag", "system_diagnostics", {})]
            ),
            _mock_completion(content="Diagnostics nominal."),
        ]
    )

    chat_res = client.post(
        "/chat", json={"message": "Check system diagnostics", "session_id": sid}
    )
    assert chat_res.status_code == 200
    body = chat_res.json()
    assert body["response"] == "Diagnostics nominal."
    assert body["action_required"] is None
    assert client.get("/sessions").status_code == 200
    assert client.get("/usage/history").status_code == 200


def test_on_demand_storage_passcode_challenge_unlock_resume_and_lock(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("7788"))
    (tmp_path / "notes.txt").write_text(
        "Top secret local file content", encoding="utf-8"
    )

    sid = client.post("/sessions", json={"title": "Storage Read"}).json()["id"]
    target_agent = main_module.session_manager.get_session(sid)
    target_agent.governor.tpm_limit = 1000000
    target_agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call("tc-read-1", "read_file", {"path": "notes.txt"})
                ]
            ),
            _mock_completion(content="The file says: Top secret local file content."),
            _mock_completion(
                tool_calls=[_mock_tool_call("tc-ls-1", "list_directory", {"path": "."})]
            ),
            _mock_completion(content="Directory contains notes.txt."),
            _mock_completion(
                tool_calls=[
                    _mock_tool_call("tc-read-2", "read_file", {"path": "notes.txt"})
                ]
            ),
        ]
    )

    # 1. Locked storage does NOT block /chat; returns structured PASSCODE_REQUIRED challenge
    r1 = client.post("/chat", json={"message": "Read notes.txt", "session_id": sid})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["action_required"] == "PASSCODE_REQUIRED"
    assert d1["challenge_id"]
    assert "notes.txt" in d1["target_summary"]
    assert d1["passcode_challenge"]["tool_name"] == "read_file"
    assert d1["passcode_challenge"]["session_id"] == sid

    # 2. Wrong passcode rejected
    bad_unlock = client.post(
        "/api/storage/unlock",
        json={
            "passcode": "wrong",
            "challenge_id": d1["challenge_id"],
            "session_id": sid,
        },
    )
    assert bad_unlock.status_code == 401

    # 3. Valid passcode unlocks, returns X-Pixie-Storage-Unlock token, and resumes pending read
    ok_unlock = client.post(
        "/api/storage/unlock",
        json={
            "passcode": "7788",
            "challenge_id": d1["challenge_id"],
            "session_id": sid,
        },
    )
    assert ok_unlock.status_code == 200
    storage_token = ok_unlock.headers.get("X-Pixie-Storage-Unlock")
    assert storage_token
    unlock_body = ok_unlock.json()
    assert unlock_body["unlocked"] is True
    assert unlock_body["token"] == storage_token
    assert unlock_body["ttl_minutes"] == 15.0
    assert "Top secret local file content" in unlock_body["response"]
    assert unlock_body["action_required"] is None

    # /status reflects unlocked storage state when token header is sent
    assert client.get("/status").json()["storage_unlocked"] is False
    st_unlocked = client.get(
        "/status", headers={"X-Pixie-Storage-Unlock": storage_token}
    ).json()
    assert st_unlocked["storage_passcode_enabled"] is True
    assert st_unlocked["storage_unlocked"] is True

    # 4. Subsequent storage calls with X-Pixie-Storage-Unlock succeed immediately
    r2 = client.post(
        "/chat",
        json={"message": "List directory", "session_id": sid},
        headers={"X-Pixie-Storage-Unlock": storage_token},
    )
    assert r2.status_code == 200
    assert r2.json()["response"] == "Directory contains notes.txt."
    assert r2.json()["action_required"] is None

    # 5. Re-locking immediately invalidates the token
    lock_res = client.post(
        "/api/storage/lock", headers={"X-Pixie-Storage-Unlock": storage_token}
    )
    assert lock_res.status_code == 200
    assert lock_res.json()["locked"] is True

    r3 = client.post(
        "/chat",
        json={"message": "Read notes.txt again", "session_id": sid},
        headers={"X-Pixie-Storage-Unlock": storage_token},
    )
    assert r3.status_code == 200
    assert r3.json()["action_required"] == "PASSCODE_REQUIRED"


def test_storage_unlock_rate_limit_and_15min_ttl(monkeypatch, tmp_path):
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.setenv("PIXIE_PASSCODE", "pass-9876")
    (tmp_path / "doc.txt").write_text("hello", encoding="utf-8")

    # 5 failed attempts allowed; 6th within 60s returns 429 even with correct passcode
    for _ in range(5):
        r = client.post("/api/storage/unlock", json={"passcode": "bad"})
        assert r.status_code == 401

    blocked = client.post("/api/storage/unlock", json={"passcode": "pass-9876"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1

    # After 60s window passes, unlock succeeds
    now += 61.0
    ok = client.post("/api/storage/unlock", json={"passcode": "pass-9876"})
    assert ok.status_code == 200
    token = ok.headers["X-Pixie-Storage-Unlock"]

    sid = client.post("/sessions", json={"title": "TTL Check"}).json()["id"]
    target_agent = main_module.session_manager.get_session(sid)
    target_agent.governor.tpm_limit = 1000000
    target_agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[_mock_tool_call("tc-ttl", "read_file", {"path": "doc.txt"})]
            )
        ]
    )

    # Advance past 15-minute default TTL -> token expires and challenge triggers
    now += (15 * 60) + 1
    expired_res = client.post(
        "/chat",
        json={"message": "Read doc.txt", "session_id": sid},
        headers={"X-Pixie-Storage-Unlock": token},
    )
    assert expired_res.status_code == 200
    assert expired_res.json()["action_required"] == "PASSCODE_REQUIRED"


def test_write_file_gates_passcode_before_confirmation_and_supports_cancel(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.setenv("PIXIE_PASSCODE", "write-pin")
    monkeypatch.setenv("REQUIRE_CONFIRMATION", "true")

    sid = client.post("/sessions", json={"title": "Write Flow"}).json()["id"]
    target_agent = main_module.session_manager.get_session(sid)
    target_agent.governor.tpm_limit = 1000000
    target_agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc-write",
                        "write_file",
                        {"path": "out.txt", "content": "saved"},
                    )
                ]
            ),
            _mock_completion(content="Wrote out.txt."),
            _mock_completion(
                tool_calls=[
                    _mock_tool_call("tc-read-cancel", "read_file", {"path": "out.txt"})
                ]
            ),
            _mock_completion(content="Sure, moving on."),
        ]
    )

    # 1. write_file raises PASSCODE_REQUIRED before confirmation and does not touch disk
    r1 = client.post("/chat", json={"message": "Write out.txt", "session_id": sid})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["action_required"] == "PASSCODE_REQUIRED"
    assert not (tmp_path / "out.txt").exists()

    # 2. Unlocking storage resumes into HITL confirmation card for write_file
    u1 = client.post(
        "/api/storage/unlock",
        json={
            "passcode": "write-pin",
            "challenge_id": d1["challenge_id"],
            "session_id": sid,
        },
    )
    assert u1.status_code == 200
    token = u1.headers["X-Pixie-Storage-Unlock"]
    u1_body = u1.json()
    assert u1_body["action_required"]["tool_name"] == "write_file"
    conf_id = u1_body["action_required"]["confirmation_id"]
    assert not (tmp_path / "out.txt").exists()

    # 3. Confirming with token completes the write
    c1 = client.post(
        "/confirm",
        json={"confirmation_id": conf_id, "approved": True, "session_id": sid},
        headers={"X-Pixie-Storage-Unlock": token},
    )
    assert c1.status_code == 200
    assert c1.json()["response"] == "Wrote out.txt."
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "saved"

    # 4. Re-lock and verify cancel keeps conversation valid for normal chat
    client.post("/api/storage/lock", headers={"X-Pixie-Storage-Unlock": token})
    r2 = client.post("/chat", json={"message": "Read out.txt", "session_id": sid})
    assert r2.json()["action_required"] == "PASSCODE_REQUIRED"

    cancel_res = client.post(
        "/api/storage/cancel",
        json={"challenge_id": r2.json()["challenge_id"], "session_id": sid},
    )
    assert cancel_res.status_code == 200
    assert "cancelled" in cancel_res.json()["response"].lower()

    r_normal = client.post("/chat", json={"message": "Just chat", "session_id": sid})
    assert r_normal.status_code == 200
    assert r_normal.json()["response"] == "Sure, moving on."


def test_frontend_inline_passcode_card_and_no_launch_overlay():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    header_part = html.split("</header>", 1)[0]
    dashboard_part = html.split('id="usage-dashboard"', 1)[1].split("</section>", 1)[0]

    # No full-screen lock overlay on app launch
    assert "passcode-lock-overlay" not in html
    assert "passcode-lock-overlay" not in css
    assert "passcode-lock-overlay" not in js

    # Lock Storage button inside Status/Usage drawer (not header)
    assert 'id="lock-storage-btn"' not in header_part
    assert 'id="lock-storage-btn"' in dashboard_part
    assert "Lock Storage" in dashboard_part

    # Inline chat passcode card in CSS + JS
    assert ".passcode-card" in css
    assert ".lock-storage-btn" in css
    assert "max-height: 75vh;" in css
    assert "overscroll-behavior: contain;" in css
    assert "PASSCODE_REQUIRED" in js
    assert "appendStoragePasscodeCard" in js
    assert "storage-passcode-card" in js
    assert "Unlock & Continue" in js
    assert "X-Pixie-Storage-Unlock" in js
    assert "/api/storage/unlock" in js
    assert "/api/storage/lock" in js
    assert "sessionStorage" in js
    assert (
        subprocess.run(
            ["node", "--check", str(ROOT / "frontend" / "app.js")], check=False
        ).returncode
        == 0
    )


def test_passcode_unlock_no_redundant_llm_or_card_rate_limit_error(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("2468"))
    (tmp_path / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "readme.txt").write_text("Unlocked secret text.", encoding="utf-8")

    sid = client.post("/sessions", json={"title": "Passcode Optimal"}).json()["id"]
    target_agent = main_module.session_manager.get_session(sid)
    assert target_agent.governor.get_status()["governor_status"] == "OPTIMAL"

    # 1. grab_file -> PASSCODE_REQUIRED -> unlock returns attachment with ZERO secondary LLM call
    target_agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[_mock_tool_call("tc-grab-unlock", "grab_file", {"path": "shot.png"})]
            ),
        ]
    )
    r_grab = client.post(
        "/chat", json={"message": "Grab shot.png from Mac", "session_id": sid}
    )
    assert r_grab.status_code == 200
    d_grab = r_grab.json()
    assert d_grab["action_required"] == "PASSCODE_REQUIRED"
    assert target_agent.client.chat.completions.create.call_count == 1

    u_grab = client.post(
        "/api/storage/unlock",
        json={
            "passcode": "2468",
            "challenge_id": d_grab["challenge_id"],
            "session_id": sid,
        },
    )
    assert u_grab.status_code == 200
    u_grab_body = u_grab.json()
    assert u_grab_body["unlocked"] is True
    assert u_grab_body["attachments"][0]["filename"] == "shot.png"
    assert target_agent.client.chat.completions.create.call_count == 1

    # 2. Frontend runtime check: unlocked 429 payload never injects rate-limit error inside .storage-passcode-card
    node_script = """
    const assert = require('node:assert/strict');
    const fs = require('node:fs');
    const vm = require('node:vm');

    function makeElement(tag = 'div', id = '') {
        const classes = new Set();
        return {
            tagName: tag.toUpperCase(),
            id,
            value: '',
            textContent: '',
            attrs: {},
            dataset: {},
            style: {},
            listeners: {},
            children: [],
            parentNode: null,
            scrollTop: 0,
            scrollHeight: 0,
            disabled: false,
            type: '',
            placeholder: '',
            autocomplete: '',
            classList: {
                add(...n) { n.forEach(x => classes.add(x)); },
                remove(...n) { n.forEach(x => classes.delete(x)); },
                contains(n) { return classes.has(n); },
                toggle(n, force) {
                    if (force === true) { classes.add(n); return true; }
                    if (force === false) { classes.delete(n); return false; }
                    if (classes.has(n)) { classes.delete(n); return false; }
                    classes.add(n); return true;
                },
            },
            set className(v) {
                classes.clear();
                String(v || '').split(/\\s+/).filter(Boolean).forEach(x => classes.add(x));
            },
            get className() {
                return Array.from(classes).join(' ');
            },
            setAttribute(k, v) { this.attrs[k] = String(v); },
            getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
            removeAttribute(k) { delete this.attrs[k]; },
            appendChild(c) { if (c) { c.parentNode = this; this.children.push(c); } return c; },
            prepend(c) { if (c) { c.parentNode = this; this.children.unshift(c); } return c; },
            remove() {
                if (this.parentNode && Array.isArray(this.parentNode.children)) {
                    this.parentNode.children = this.parentNode.children.filter(x => x !== this);
                    this.parentNode = null;
                }
            },
            querySelector(sel) {
                if (sel.startsWith('.')) {
                    const cls = sel.slice(1);
                    const walk = (n) => {
                        if (n.classList && n.classList.contains(cls)) return n;
                        for (const ch of n.children || []) { const r = walk(ch); if (r) return r; }
                        return null;
                    };
                    return walk(this);
                }
                return null;
            },
            querySelectorAll() { return []; },
            addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
            focus() {},
            getBoundingClientRect() { return { left: 0, top: 0, width: 220, height: 220 }; },
            getContext() { return null; },
        };
    }

    const els = {};
    const reg = (id, tag = 'div') => (els[id] = els[id] || makeElement(tag, id));
    ['chat-box', 'hero-stage', 'hero-greeting', 'initial-greeting', 'agent-status', 'agent-status-pill',
     'plasma-orb-container', 'plasma-orb-canvas', 'user-input', 'send-btn', 'mic-btn', 'usage-toggle-btn',
     'usage-dashboard', 'session-sidebar', 'session-list'].forEach(id => reg(id));

    const fetchCalls = [];
    const fakeFetch = (url, opts = {}) => {
        const u = String(url);
        fetchCalls.push(u);
        if (u.endsWith('/api/storage/unlock')) {
            return Promise.resolve({
                ok: false,
                status: 429,
                headers: new Headers({ 'X-Pixie-Storage-Unlock': 'tok-ok' }),
                json: async () => ({
                    unlocked: true,
                    token: 'tok-ok',
                    response: 'Unlocked response.',
                }),
            });
        }
        return Promise.resolve({ ok: true, status: 200, headers: new Headers(), json: async () => ({}) });
    };

    const sMap = new Map();
    const sStore = { getItem: k => sMap.get(k) ?? null, setItem: (k, v) => sMap.set(k, String(v)), removeItem: k => sMap.delete(k) };

    const context = {
        console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
        requestAnimationFrame: fn => fn(), Headers, AbortController, fetch: fakeFetch,
        localStorage: sStore, sessionStorage: sStore,
        navigator: { userAgent: 'Mozilla/5.0' },
        window: { location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' }, localStorage: sStore, sessionStorage: sStore, addEventListener: () => {} },
        document: {
            readyState: 'complete',
            body: makeElement('body'),
            getElementById: id => els[id] || null,
            createElement: tag => makeElement(tag),
            querySelectorAll: () => [],
            addEventListener: () => {},
        },
    };
    vm.createContext(context);
    vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);
    vm.runInContext('VOICE_CONFIG.enabled = false;', context);

    (async () => {
        const beforeCount = fetchCalls.length;
        context.handleAssistantResponsePayload({
            response: 'Passcode required to access mac · grab_file (shot.png).',
            action_required: 'PASSCODE_REQUIRED',
            challenge_id: 'ch-1',
            target_summary: 'mac · grab_file (shot.png)',
        }, 'sess-1');
        // No redundant /chat call triggered by passcode prompt
        assert.equal(fetchCalls.filter(u => u.endsWith('/chat')).length, 0);
        const card = els['chat-box'].querySelector('.storage-passcode-card');
        assert.ok(card, 'Expected .storage-passcode-card in chatBox');
        const input = card.querySelector('.passcode-card-input');
        const form = card.querySelector('.passcode-card-form');
        const errorEl = card.querySelector('.passcode-card-error');
        const statusEl = card.querySelector('.passcode-card-status');
        input.value = '2468';
        await form.listeners.submit[0]({ preventDefault() {} });
        assert.equal(errorEl.textContent, '');
        assert.ok(errorEl.classList.contains('hidden'));
        assert.equal(statusEl.textContent, 'Storage unlocked.');
        assert.ok(!statusEl.classList.contains('hidden'));
        assert.equal(sStore.getItem('pixie_storage_unlock_token'), 'tok-ok');
    })().catch(err => { console.error(err); process.exit(1); });
    """
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node script failed:\n{proc.stderr}\n{proc.stdout}"
