import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.personality import SYSTEM_PROMPT
from backend.integrations.gmail.auth import GmailAuthenticator
from backend.integrations.gmail.scopes import GMAIL_SCOPES

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _make_fake_edge_tts(
    captured: dict | None = None,
    chunks: list[dict] | None = None,
    error: Exception | None = None,
    attempt_outcomes: list[dict] | None = None,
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
    state = {"calls": 0}

    class _FakeCommunicate:
        def __init__(self, text: str, voice: str, rate: str):
            self.call_index = state["calls"]
            state["calls"] += 1
            if captured is not None:
                captured["text"] = text
                captured["voice"] = voice
                captured["rate"] = rate
                captured["calls"] = state["calls"]

        async def stream(self):
            if attempt_outcomes is not None and self.call_index < len(attempt_outcomes):
                outcome = attempt_outcomes[self.call_index]
                if outcome.get("error") is not None:
                    raise outcome["error"]
                for item in outcome.get("chunks", []):
                    yield item
                return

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
    with main_module.session_manager.session_store._lock:
        conn = main_module.session_manager.session_store._get_connection()
        conn.execute("DELETE FROM settings WHERE key = ?", (main_module.TTS_SETTING_KEY,))
        conn.commit()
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
    assert res.headers["x-pixie-tts-voice"] == "en-GB-RyanNeural"
    assert res.headers["x-pixie-tts-rate"] == "+0%"
    assert res.content == b"ID3\xff\xfb\x90\x00"
    assert captured["voice"] == "en-GB-RyanNeural"
    assert captured["rate"] == "+0%"
    assert "Pixie" in captured["text"]
    assert "*" not in captured["text"]
    assert "#" not in captured["text"]
    assert "`" not in captured["text"]
    assert "https://example.com" not in captured["text"]


def test_tts_respects_env_defaults_and_explicit_overrides(monkeypatch):
    captured: dict = {}
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    with main_module.session_manager.session_store._lock:
        conn = main_module.session_manager.session_store._get_connection()
        conn.execute("DELETE FROM settings WHERE key = ?", (main_module.TTS_SETTING_KEY,))
        conn.commit()
    with main_module._tts_cache_lock:
        main_module._tts_audio_cache.clear()
    monkeypatch.setenv("PIXIE_TTS_VOICE", "en-US-AndrewNeural")
    monkeypatch.setenv("PIXIE_TTS_RATE", "+15%")
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts(captured))

    res_env = client.post("/api/tts", json={"text": "Hello from Pixie."})
    assert res_env.status_code == 200
    assert captured["voice"] == "en-US-AndrewNeural"
    assert captured["rate"] == "+15%"

    res_override = client.post(
        "/api/tts",
        json={"text": "Custom settings.", "voice": "en-GB-SoniaNeural", "rate": "+5%"},
    )
    assert res_override.status_code == 200
    assert captured["voice"] == "en-GB-SoniaNeural"
    assert captured["rate"] == "+5%"

    # Numeric multipliers [0.85, 1.25] convert cleanly and clamp safely
    res_numeric = client.post(
        "/api/tts",
        json={"text": "Numeric neutral.", "rate": 1.0},
    )
    assert res_numeric.status_code == 200
    assert captured["rate"] == "+0%"

    res_slow = client.post(
        "/voice/tts",
        json={"text": "No sluggish speed.", "rate": 0.5},
    )
    assert res_slow.status_code == 200
    assert captured["rate"] == "-15%"

    res_fast = client.post(
        "/voice/tts",
        json={"text": "Capped speed.", "rate": 2.0},
    )
    assert res_fast.status_code == 200
    assert captured["rate"] == "+25%"

    # Cache keys isolate rate so 1.0x and 1.15x synthesize separately
    calls_before = captured["calls"]
    res_rate_a = client.post("/api/tts", json={"text": "Speed cache check.", "rate": 1.0})
    assert res_rate_a.status_code == 200
    assert captured["calls"] == calls_before + 1
    assert captured["rate"] == "+0%"

    res_rate_b = client.post("/api/tts", json={"text": "Speed cache check.", "rate": 1.15})
    assert res_rate_b.status_code == 200
    assert captured["calls"] == calls_before + 2
    assert captured["rate"] == "+15%"


def test_tts_rejects_invalid_voice_and_persists_global_voice_selection(monkeypatch):
    captured: dict = {}
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("PIXIE_TTS_VOICE", raising=False)
    with main_module.session_manager.session_store._lock:
        conn = main_module.session_manager.session_store._get_connection()
        conn.execute("DELETE FROM settings WHERE key = ?", (main_module.TTS_SETTING_KEY,))
        conn.commit()
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts(captured))

    try:
        bad_tts = client.post(
            "/api/tts",
            json={"text": "Hello.", "voice": "en-XX-InvalidVoice"},
        )
        assert bad_tts.status_code == 400
        assert "Unsupported TTS voice" in bad_tts.json()["detail"]

        bad_select = client.post(
            "/api/tts/voices",
            json={"voice": "en-XX-InvalidVoice"},
        )
        assert bad_select.status_code == 400

        voices_resp = client.get("/api/tts/voices")
        assert voices_resp.status_code == 200
        assert voices_resp.json()["active_voice"] == "en-GB-RyanNeural"

        set_resp = client.post("/api/tts/voices", json={"voice": "en-US-AriaNeural"})
        assert set_resp.status_code == 200
        assert set_resp.json()["active_voice"] == "en-US-AriaNeural"

        # Subsequent /api/tts with no voice uses the globally persisted voice
        synth_resp = client.post("/api/tts", json={"text": "Synced across devices."})
        assert synth_resp.status_code == 200
        assert synth_resp.headers["x-pixie-tts-voice"] == "en-US-AriaNeural"
        assert captured["voice"] == "en-US-AriaNeural"

        # Repeated short phrase hits in-memory MP3 cache instead of re-synthesizing
        calls_before_cache = captured["calls"]
        cached_resp = client.post("/api/tts", json={"text": "Synced across devices."})
        assert cached_resp.status_code == 200
        assert cached_resp.content == synth_resp.content
        assert captured["calls"] == calls_before_cache
    finally:
        with main_module.session_manager.session_store._lock:
            conn = main_module.session_manager.session_store._get_connection()
            conn.execute(
                "DELETE FROM settings WHERE key = ?", (main_module.TTS_SETTING_KEY,)
            )
            conn.commit()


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

    captured_err: dict = {}
    monkeypatch.setattr(
        main_module,
        "edge_tts",
        _make_fake_edge_tts(
            captured=captured_err, error=RuntimeError("network unreachable")
        ),
    )
    failed = client.post("/api/tts", json={"text": "Hello"})
    assert failed.status_code == 502
    assert captured_err["calls"] == 3

    captured_empty: dict = {}
    monkeypatch.setattr(
        main_module,
        "edge_tts",
        _make_fake_edge_tts(
            captured=captured_empty,
            chunks=[{"type": "WordBoundary", "offset": 0}],
        ),
    )
    empty_audio = client.post("/api/tts", json={"text": "Hello"})
    assert empty_audio.status_code == 502
    assert captured_empty["calls"] == 3


def test_tts_retries_once_on_transient_synthesis_failure(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    captured_err_retry: dict = {}
    monkeypatch.setattr(
        main_module,
        "edge_tts",
        _make_fake_edge_tts(
            captured=captured_err_retry,
            attempt_outcomes=[
                {"error": RuntimeError("transient blip")},
                {
                    "chunks": [
                        {"type": "audio", "data": b"ID3"},
                        {"type": "audio", "data": b"\xff\xfb\x90\x00"},
                    ]
                },
            ],
        ),
    )
    recovered_from_error = client.post("/api/tts", json={"text": "Retry please."})
    assert recovered_from_error.status_code == 200
    assert recovered_from_error.content == b"ID3\xff\xfb\x90\x00"
    assert captured_err_retry["calls"] == 2

    captured_empty_retry: dict = {}
    monkeypatch.setattr(
        main_module,
        "edge_tts",
        _make_fake_edge_tts(
            captured=captured_empty_retry,
            attempt_outcomes=[
                {"chunks": [{"type": "WordBoundary", "offset": 0}]},
                {"chunks": [{"type": "audio", "data": b"MP3OK"}]},
            ],
        ),
    )
    recovered_from_empty = client.post("/api/tts", json={"text": "Retry empty audio."})
    assert recovered_from_empty.status_code == 200
    assert recovered_from_empty.content == b"MP3OK"
    assert captured_empty_retry["calls"] == 2


def test_tts_is_exempt_from_llm_rate_limits(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setattr(main_module, "edge_tts", _make_fake_edge_tts())

    for _ in range(10):
        res = client.post("/api/tts", json={"text": "Quick voice check."})
        assert res.status_code == 200


def test_persona_render_defaults_and_frontend_config():
    assert "personal AI companion" in SYSTEM_PROMPT
    assert "macOS" not in SYSTEM_PROMPT

    render_yaml = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "PIXIE_TTS_VOICE" in render_yaml
    assert "en-GB-RyanNeural" in render_yaml
    assert "PIXIE_TTS_RATE" in render_yaml
    assert "+0%" in render_yaml

    index_html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="voice-speed-select"' in index_html

    app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "/api/tts" in app_js
    assert "/api/tts/voices" in app_js
    assert "new Audio(" in app_js
    assert "neuralVoice: 'en-GB-RyanNeural'" in app_js
    assert "neuralRate: speedMultiplierToNeuralRate(initialSpeechRate)" in app_js
    assert "audioPlaybackRate: 1.0" in app_js
    assert "const DEFAULT_SPEECH_RATE = 1.0;" in app_js
    assert "enqueueSpeech" in app_js
    assert "clearSpeechQueue" in app_js
    assert "interruptSpeech" in app_js
    assert "formatTextForSpeech" in app_js
    assert "voiceschanged" in app_js
    assert "AltRight" in app_js
    assert "AudioVolumeDown" in app_js
    assert "MediaStop" in app_js
    assert "volumechange" in app_js
    assert "voice-toggle-btn" in app_js
    assert "voice-profile-select" in app_js
    assert "voice-speed-select" in app_js
    for voice_name in (
        "Ryan",
        "Daniel",
        "Google UK English Male",
        "Sonia",
        "Andrew",
        "Aria",
        "en-gb",
        "en-us",
    ):
        assert voice_name in app_js


def test_frontend_altright_and_volumechange_stop_shortcuts_runtime():
    node_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeElement(id) {
    return {
        id,
        value: '',
        textContent: '',
        style: {},
        attrs: {},
        listeners: {},
        classList: {
            add() {},
            remove() {},
            toggle() {},
            contains() { return false; }
        },
        setAttribute(k, v) { this.attrs[k] = v; },
        getAttribute(k) { return this.attrs[k]; },
        addEventListener(type, fn) {
            this.listeners[type] = this.listeners[type] || [];
            this.listeners[type].push(fn);
        },
        appendChild() {},
        focus() {},
        scrollTop: 0,
        scrollHeight: 0,
    };
}

const elements = {};
const docListeners = {};
function getEl(id) {
    if (!elements[id]) elements[id] = makeElement(id);
    return elements[id];
}

const storageMap = new Map();
const fakeStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
};

const synthCancelled = [];
const spokenUtterances = [];
let synthVoices = [
    { name: 'Albert', lang: 'en-US' },
    { name: 'Alex', lang: 'en-US' },
    { name: 'Samantha', lang: 'en-US' },
    { name: 'Microsoft Emma Online (Natural)', lang: 'en-US' },
];
let failTtsEndpoint = false;
let failTtsCount = 0;
let ttsAttemptCount = 0;

class FakeUtterance {
    constructor(text) {
        this.text = text;
        this.voice = null;
        this.lang = '';
        this.pitch = 1.0;
        this.rate = 1.0;
        this.onend = null;
        this.onerror = null;
    }
}

const createdAudios = [];
class FakeAudio {
    constructor(src) {
        this.src = src;
        this.volume = 1.0;
        this.muted = false;
        this.playbackRate = 1.0;
        this.defaultPlaybackRate = 1.0;
        this.paused = false;
        this.listeners = {};
        this.onended = null;
        this.onerror = null;
        createdAudios.push(this);
    }
    addEventListener(type, fn) {
        this.listeners[type] = this.listeners[type] || [];
        this.listeners[type].push(fn);
    }
    removeEventListener(type, fn) {
        if (!this.listeners[type]) return;
        this.listeners[type] = this.listeners[type].filter((cb) => cb !== fn);
    }
    dispatchEvent(evt) {
        for (const cb of [...(this.listeners[evt.type] || [])]) cb(evt);
    }
    play() {
        return Promise.resolve();
    }
    pause() {
        this.paused = true;
    }
}

const ttsFetchBodies = [];
const fakeFetch = async (url, options = {}) => {
    const u = String(url);
    if (u.endsWith('/tts')) {
        ttsAttemptCount += 1;
        if (failTtsEndpoint || failTtsCount > 0) {
            if (failTtsCount > 0) failTtsCount -= 1;
            return {
                ok: false,
                status: 502,
                headers: new Headers(),
                blob: async () => new Blob([]),
            };
        }
        ttsFetchBodies.push(JSON.parse(options.body));
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            blob: async () => new Blob(['fake-mp3'], { type: 'audio/mpeg' }),
        };
    }
    if (u.includes('/sessions?')) {
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => [],
        };
    }
    return {
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => ({ sessions: [], id: 's1', status: 'ok' }),
    };
};

const voiceListeners = {};
const context = {
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    URL,
    Blob,
    Headers,
    AbortController,
    Audio: FakeAudio,
    SpeechSynthesisUtterance: FakeUtterance,
    fetch: fakeFetch,
    localStorage: fakeStorage,
    sessionStorage: fakeStorage,
    navigator: { userAgent: 'Mozilla/5.0' },
    document: {
        readyState: 'complete',
        body: makeElement('body'),
        getElementById: getEl,
        querySelector: (sel) => getEl(sel),
        createElement: (tag) => makeElement(tag),
        addEventListener(type, fn) {
            docListeners[type] = docListeners[type] || [];
            docListeners[type].push(fn);
        },
        removeEventListener(type, fn) {
            if (!docListeners[type]) return;
            docListeners[type] = docListeners[type].filter((cb) => cb !== fn);
        },
        dispatchEvent(evt) {
            for (const cb of [...(docListeners[evt.type] || [])]) cb(evt);
        },
    },
    window: {
        location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
        isSecureContext: false,
        addEventListener: () => {},
        removeEventListener: () => {},
        speechSynthesis: {
            speaking: false,
            getVoices: () => synthVoices,
            cancel: () => { synthCancelled.push(true); },
            speak: (utt) => {
                spokenUtterances.push(utt);
                if (typeof utt.onend === 'function') utt.onend();
            },
            addEventListener: (type, fn) => {
                voiceListeners[type] = voiceListeners[type] || [];
                voiceListeners[type].push(fn);
            },
            removeEventListener: (type, fn) => {
                if (!voiceListeners[type]) return;
                voiceListeners[type] = voiceListeners[type].filter((cb) => cb !== fn);
            },
            dispatchVoicesChanged: () => {
                for (const cb of [...(voiceListeners.voiceschanged || [])]) cb();
            },
        },
    },
};
context.window.fetch = fakeFetch;
context.window.localStorage = fakeStorage;
context.window.sessionStorage = fakeStorage;

vm.createContext(context);
const src = fs.readFileSync('frontend/app.js', 'utf8');
vm.runInContext(src, context);

(async () => {
    // Deterministic offline fallback matches locked neural voice profile (default en-GB-RyanNeural -> Ryan/Daniel/Google UK English Male)
    assert.equal(
        context.selectPreferredWebSpeechVoice([
            { name: 'Google US English', lang: 'en-US' },
            { name: 'Google UK English Female', lang: 'en-GB' },
            { name: 'Google UK English Male', lang: 'en-GB' },
        ]).name,
        'Google UK English Male'
    );
    assert.equal(
        context.selectPreferredWebSpeechVoice([
            { name: 'Samantha', lang: 'en-US' },
            { name: 'Daniel (Enhanced)', lang: 'en-GB' },
            { name: 'Alex', lang: 'en-US' },
        ]).name,
        'Daniel (Enhanced)'
    );
    assert.equal(
        context.selectPreferredWebSpeechVoice([
            { name: 'Andrew', lang: 'en-US' },
            { name: 'Ryan', lang: 'en-GB' },
        ]).name,
        'Ryan'
    );
    assert.equal(
        context.selectPreferredWebSpeechVoice([
            { name: 'AU Voice', lang: 'en-AU' },
            { name: 'US Voice', lang: 'en-US' },
            { name: 'UK System', lang: 'en_GB' },
        ]).name,
        'UK System'
    );

    const voiceCfg = vm.runInContext('VOICE_CONFIG', context);
    assert.equal(voiceCfg.neuralVoice, 'en-GB-RyanNeural');
    assert.equal(voiceCfg.neuralRate, '+0%');
    assert.equal(voiceCfg.audioPlaybackRate, 1.0);
    assert.equal(voiceCfg.ttsTimeoutMs, 8000);
    assert.equal(voiceCfg.ttsRetryCount, 1);
    assert.equal(voiceCfg.rate, 1.0);
    assert.equal(context.clampSpeechRate(0.5), 0.85);
    assert.equal(context.clampSpeechRate(1.0), 1.0);
    assert.equal(context.clampSpeechRate(1.15), 1.15);
    assert.equal(context.clampSpeechRate(2.0), 1.25);
    assert.equal(context.clampSpeechRate(NaN), 1.0);

    // Speech formatting strips markdown, URLs, and JSON blocks while preserving plain prose
    const formattedSpeech = context.formatTextForSpeech(
        '# Summary\\n**Hello** `code` from [Docs](https://docs.example.com) and https://raw.example.com/file\\n```json\\n{"status": "ok"}\\n```'
    );
    assert.ok(!formattedSpeech.includes('#'));
    assert.ok(!formattedSpeech.includes('**'));
    assert.ok(!formattedSpeech.includes('`'));
    assert.ok(!formattedSpeech.includes('https://'));
    assert.ok(!formattedSpeech.includes('{"status"'));
    assert.ok(formattedSpeech.includes('Hello code from Docs'));

    // 1. AltRight while speaking prevents default and calls stopSpeaking()
    const play1 = context.speakText('Testing Right Option stop shortcut.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(elements['agent-status'].textContent, 'SPEAKING');
    assert.equal(ttsFetchBodies[0].voice, 'en-GB-RyanNeural');
    assert.equal(ttsFetchBodies[0].rate, 1.0);
    const audio1 = createdAudios[0];
    assert.equal(audio1.playbackRate, 1.0);
    let prevented = false;
    context.document.dispatchEvent({
        type: 'keydown',
        code: 'AltRight',
        key: 'Alt',
        preventDefault() { prevented = true; },
    });
    await play1;
    assert.equal(prevented, true);
    assert.equal(audio1.paused, true);
    assert.equal(elements['agent-status'].textContent, 'IDLE');
    assert.ok(synthCancelled.length >= 1);

    // 2. Escape, AudioVolumeDown, MediaStop shortcuts stop active speech
    for (const evt of [
        { type: 'keydown', code: 'Escape', key: 'Escape', preventDefault() {} },
        { type: 'keydown', code: 'AudioVolumeDown', key: 'AudioVolumeDown', preventDefault() {} },
        { type: 'keydown', code: 'MediaStop', key: 'MediaStop', preventDefault() {} },
    ]) {
        const playLoop = context.speakText('Testing shortcut stop.');
        await new Promise((r) => setTimeout(r, 20));
        assert.equal(elements['agent-status'].textContent, 'SPEAKING');
        context.document.dispatchEvent(evt);
        await playLoop;
        assert.equal(elements['agent-status'].textContent, 'IDLE');
    }

    // 3. volumechange (Volume Down) while speaking stops audio and restores volume=1.0
    const play2 = context.speakText('Testing volume down stop handler.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(elements['agent-status'].textContent, 'SPEAKING');
    const audioLast = createdAudios[createdAudios.length - 1];
    audioLast.volume = 0.75;
    audioLast.dispatchEvent({ type: 'volumechange' });
    await play2;
    assert.equal(audioLast.paused, true);
    assert.equal(audioLast.volume, 1.0);
    assert.equal(elements['agent-status'].textContent, 'IDLE');

    // 4. AltRight when IDLE does not preventDefault
    let idlePrevented = false;
    context.document.dispatchEvent({
        type: 'keydown',
        code: 'AltRight',
        key: 'Alt',
        preventDefault() { idlePrevented = true; },
    });
    assert.equal(idlePrevented, false);

    // 4b. When ttsRetryCount is configured, transient /api/tts failure retries without dropping to Web Speech
    voiceCfg.ttsRetryCount = 1;
    const audiosBeforeRetry = createdAudios.length;
    const attemptsBeforeRetry = ttsAttemptCount;
    failTtsCount = 1;
    const play4b = context.speakText('Transient blip recovers on retry.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(ttsAttemptCount - attemptsBeforeRetry, 2);
    assert.equal(createdAudios.length, audiosBeforeRetry + 1);
    assert.equal(spokenUtterances.length, 0);
    createdAudios[createdAudios.length - 1].onended();
    await play4b;
    voiceCfg.ttsRetryCount = 0;

    // 5. Offline /api/tts failure falls back deterministically to Daniel / Google UK English Male,
    // and recovers to neural TTS on the very next turn once /api/tts comes back online
    failTtsEndpoint = true;
    synthVoices = [
        { name: 'Samantha', lang: 'en-US', voiceURI: 'samantha-uri' },
        { name: 'Daniel', lang: 'en-GB', voiceURI: 'daniel-uri' },
        { name: 'Google UK English Female', lang: 'en_GB', voiceURI: 'g-uk-female' },
    ];
    context.loadVoices(true);
    const attemptsBeforeFallback = ttsAttemptCount;
    await context.speakText('Testing fallback voice and rate.');
    assert.equal(ttsAttemptCount - attemptsBeforeFallback, 1);
    assert.equal(spokenUtterances.length, 1);
    assert.equal(spokenUtterances[0].rate, 1.0);
    assert.equal(spokenUtterances[0].voice.name, 'Daniel');

    // Recovery back to neural TTS when backend is reachable again
    failTtsEndpoint = false;
    const audiosBeforeRecover = createdAudios.length;
    const playRecover = context.speakText('Neural TTS resumes automatically.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(createdAudios.length, audiosBeforeRecover + 1);
    createdAudios[createdAudios.length - 1].onended();
    await playRecover;

    // Clamps any slow rate like 0.5x up to 0.85x in offline fallback, then restores 1.0x
    failTtsEndpoint = true;
    voiceCfg.rate = 0.5;
    await context.speakText('Testing slow rate clamp.');
    assert.equal(spokenUtterances.length, 2);
    assert.equal(spokenUtterances[1].rate, 0.85);
    context.setSpeechSpeed(1.0);

    // 5b. Speed selector persists selection to localStorage and updates /api/tts rate cleanly
    failTtsEndpoint = false;
    const speedSelectEl = elements['voice-speed-select'];
    assert.ok(speedSelectEl);
    speedSelectEl.value = '1.15';
    speedSelectEl.listeners.change[0]({ target: { value: '1.15' } });
    assert.equal(voiceCfg.rate, 1.15);
    assert.equal(fakeStorage.getItem('pixie_voice_speed'), '1.15');
    const playFast = context.speakText('Testing 1.15x speed.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(ttsFetchBodies[ttsFetchBodies.length - 1].rate, 1.15);
    createdAudios[createdAudios.length - 1].onended();
    await playFast;
    context.setSpeechSpeed(1.0);
    assert.equal(voiceCfg.rate, 1.0);

    // 5c. FIFO speech queue plays sequentially without overlapping and clearSpeechQueue cancels pending items
    const audiosBeforeQueue = createdAudios.length;
    const q1 = context.enqueueSpeech('First queued item.');
    const q2 = context.enqueueSpeech('Second queued item.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(createdAudios.length, audiosBeforeQueue + 1);
    assert.equal(elements['agent-status'].textContent, 'SPEAKING');
    createdAudios[createdAudios.length - 1].onended();
    await q1;
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(createdAudios.length, audiosBeforeQueue + 2);
    createdAudios[createdAudios.length - 1].onended();
    await q2;
    assert.equal(elements['agent-status'].textContent, 'IDLE');

    // 5d. Barge-in interruption (orb tap, mic press, typing in #user-input) halts playback & clears queue
    const audiosBeforeOrbTap = createdAudios.length;
    const b1 = context.enqueueSpeech('Interrupted by orb tap.');
    const b2 = context.enqueueSpeech('Should never play after orb tap.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(createdAudios.length, audiosBeforeOrbTap + 1);
    elements['plasma-orb-container'].listeners.click[0]();
    await Promise.all([b1, b2]);
    assert.equal(createdAudios.length, audiosBeforeOrbTap + 1);
    assert.equal(elements['agent-status'].textContent, 'INTERRUPTED');

    const bMic1 = context.enqueueSpeech('Interrupted by mic tap.');
    const bMic2 = context.enqueueSpeech('Queued item cleared by mic tap.');
    await new Promise((r) => setTimeout(r, 20));
    elements['mic-btn'].listeners.click[0]();
    await Promise.all([bMic1, bMic2]);
    assert.equal(elements['agent-status'].textContent, 'LISTENING');

    const bType = context.enqueueSpeech('Interrupted by typing.');
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(elements['agent-status'].textContent, 'SPEAKING');
    elements['user-input'].listeners.keydown[0]({ key: 'H' });
    await bType;
    assert.equal(elements['agent-status'].textContent, 'INTERRUPTED');

    // clearSpeechQueue prevents pending queued items from leaking into later turns
    const audiosBeforeClear = createdAudios.length;
    const c1 = context.enqueueSpeech('Active clip before clear.');
    const c2 = context.enqueueSpeech('Queued clip dropped on clear.');
    await new Promise((r) => setTimeout(r, 20));
    context.stopSpeaking('IDLE');
    await Promise.all([c1, c2]);
    assert.equal(createdAudios.length, audiosBeforeClear + 1);
    assert.equal(elements['agent-status'].textContent, 'IDLE');

    // 6. Voice toggle button mutes/unmutes TTS cleanly
    const voiceToggleEl = elements['voice-toggle-btn'];
    assert.ok(voiceToggleEl);
    assert.equal(voiceToggleEl.getAttribute('aria-pressed'), 'true');
    voiceToggleEl.listeners.click[0]();
    assert.equal(voiceCfg.enabled, false);
    assert.equal(voiceToggleEl.getAttribute('aria-pressed'), 'false');
    await context.speakText('Should stay muted.');
    assert.equal(spokenUtterances.length, 2);
    voiceToggleEl.listeners.click[0]();
    assert.equal(voiceCfg.enabled, true);
    assert.equal(voiceToggleEl.getAttribute('aria-pressed'), 'true');
    console.log('TTS_RUNTIME_ALL_OK');
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node runtime test failed: {proc.stderr}\n{proc.stdout}"
    )
    assert "TTS_RUNTIME_ALL_OK" in proc.stdout


def test_gmail_authenticator_cloud_token_env_and_readonly_refresh(tmp_path):
    token_file = tmp_path / ".gmail_token.json"
    env_token_data = {
        "token": "expired_cloud_token",
        "refresh_token": "cloud_refresh_token",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cloud_client_id",
        "client_secret": "cloud_client_secret",
        "scopes": GMAIL_SCOPES,
    }

    with (
        patch.dict(
            os.environ, {"GMAIL_TOKEN_JSON": json.dumps(env_token_data)}, clear=True
        ),
        patch("backend.integrations.gmail.auth.Credentials") as mock_creds_cls,
        patch("backend.integrations.gmail.auth.Request") as mock_request_cls,
    ):
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = "cloud_refresh_token"
        mock_creds.to_json.return_value = '{"token": "refreshed_cloud_token"}'
        mock_creds_cls.from_authorized_user_info.return_value = mock_creds

        auth = GmailAuthenticator(token_path=str(token_file))

        # Simulate a read-only container filesystem during credential persistence
        with patch.object(auth, "_save_credentials", wraps=auth._save_credentials):
            real_open = open

            def _readonly_open(file, mode="r", *args, **kwargs):
                if "w" in mode and str(token_file) in str(file):
                    raise PermissionError("Read-only file system")
                return real_open(file, mode, *args, **kwargs)

            with patch("builtins.open", side_effect=_readonly_open):
                creds = auth.get_credentials()

        assert creds is mock_creds
        mock_creds_cls.from_authorized_user_info.assert_called_once_with(
            env_token_data, GMAIL_SCOPES
        )
        mock_creds.refresh.assert_called_once_with(mock_request_cls.return_value)


def test_gmail_authenticator_invalid_env_json_returns_none(tmp_path):
    token_file = tmp_path / ".gmail_token.json"
    with patch.dict(os.environ, {"GMAIL_TOKEN_JSON": "{not valid json"}, clear=True):
        auth = GmailAuthenticator(token_path=str(token_file))
        assert auth._load_credentials() is None
