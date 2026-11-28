from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.personality import SYSTEM_PROMPT

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _make_fake_edge_tts(
    captured: dict | None = None,
    chunks: list[dict] | None = None,
    error: Exception | None = None,
):
    payload_chunks = (
        chunks
        if chunks is not None
        else [
            {"type": "WordBoundary", "offset": 0},
            {"type": "audio", "data": b"ID3"},
            {"type": "audio", "data": b"\xff\xfb\x90\x00"},
        ]
    )

    class _FakeCommunicate:
        def __init__(self, text: str, voice: str, rate: str):
            if captured is not None:
                captured["text"] = text
                captured["voice"] = voice
                captured["rate"] = rate

        async def stream(self):
            if error is not None:
                raise error
            for item in payload_chunks:
                yield item

    return SimpleNamespace(Communicate=_FakeCommunicate)


def test_requirements_include_edge_tts():
    root_reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    backend_reqs = (ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    assert "edge-tts" in root_reqs.splitlines()
    assert "edge-tts" in backend_reqs.splitlines()


def test_tts_strips_markdown_uses_defaults_and_streams_mp3(monkeypatch):
    captured: dict = {}
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("PIXIE_TTS_VOICE", raising=False)
    monkeypatch.delenv("PIXIE_TTS_RATE", raising=False)
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts(captured))

    res = client.post(
        "/api/tts",
        json={
            "text": "# Morning Brief\n**Good morning** P.I.X.I.E., check `inbox` and [notes](https://example.com)!"
        },
    )

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("audio/mpeg")
    assert res.headers["content-length"] == "7"
    assert res.content == b"ID3\xff\xfb\x90\x00"
    assert captured["voice"] == "en-GB-RyanNeural"
    assert captured["rate"] == "+8%"
    assert "Pixie" in captured["text"]
    assert "*" not in captured["text"]
    assert "#" not in captured["text"]
    assert "`" not in captured["text"]
    assert "https://example.com" not in captured["text"]


def test_tts_respects_env_defaults_and_explicit_overrides(monkeypatch):
    captured: dict = {}
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("PIXIE_TTS_VOICE", "en-US-AndrewNeural")
    monkeypatch.setenv("PIXIE_TTS_RATE", "+12%")
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts(captured))

    res_env = client.post("/api/tts", json={"text": "Hello from Pixie."})
    assert res_env.status_code == 200
    assert captured["voice"] == "en-US-AndrewNeural"
    assert captured["rate"] == "+12%"

    res_override = client.post(
        "/api/tts",
        json={"text": "Custom settings.", "voice": "en-GB-SoniaNeural", "rate": "+5%"},
    )
    assert res_override.status_code == 200
    assert captured["voice"] == "en-GB-SoniaNeural"
    assert captured["rate"] == "+5%"


def test_tts_rejects_empty_and_caps_oversized_input(monkeypatch):
    captured: dict = {}
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts(captured))

    for bad_text in ("", "   ", "***", "---\n---"):
        res_empty = client.post("/api/tts", json={"text": bad_text})
        assert res_empty.status_code == 400

    long_text = "word " * 400
    res_long = client.post("/api/tts", json={"text": long_text})
    assert res_long.status_code == 200
    assert 0 < len(captured["text"]) <= 1200


def test_tts_requires_bearer_token_when_configured(monkeypatch):
    captured: dict = {}
    monkeypatch.setenv("PIXIE_API_TOKEN", "tts-secret-token")
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts(captured))

    unauth = client.post("/api/tts", json={"text": "Hello"})
    assert unauth.status_code == 401

    wrong = client.post(
        "/api/tts",
        headers={"Authorization": "Bearer wrong-token"},
        json={"text": "Hello"},
    )
    assert wrong.status_code == 401

    authed = client.post(
        "/api/tts",
        headers={"Authorization": "Bearer tts-secret-token"},
        json={"text": "Hello"},
    )
    assert authed.status_code == 200
    assert authed.content == b"ID3\xff\xfb\x90\x00"


def test_tts_handles_missing_package_and_upstream_failure(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    monkeypatch.setattr(main_module, "edge_tts", None)
    unavailable = client.post("/api/tts", json={"text": "Hello"})
    assert unavailable.status_code == 503

    monkeypatch.setattr(
        main_module,
        "edge_tts",
        _make_fake_edge_tts(error=RuntimeError("network unreachable")),
    )
    failed = client.post("/api/tts", json={"text": "Hello"})
    assert failed.status_code == 502

    monkeypatch.setattr(
        main_module,
        "edge_tts",
        _make_fake_edge_tts(chunks=[{"type": "WordBoundary", "offset": 0}]),
    )
    empty_audio = client.post("/api/tts", json={"text": "Hello"})
    assert empty_audio.status_code == 502


def test_tts_is_exempt_from_llm_rate_limits(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts())

    for _ in range(10):
        res = client.post("/api/tts", json={"text": "Quick voice check."})
        assert res.status_code == 200


def test_persona_and_frontend_voice_upgrade():
    assert "personal AI companion" in SYSTEM_PROMPT
    assert "macOS" not in SYSTEM_PROMPT

    app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "/tts" in app_js
    assert "new Audio(" in app_js
    assert "audioPlaybackRate: 1.05" in app_js
    assert "rate: 1.12" in app_js
    assert "voiceschanged" in app_js
    for voice_name in (
        "Daniel",
        "Ava",
        "Samantha",
        "Google UK English Male",
        "Google US English",
    ):
        assert voice_name in app_js
