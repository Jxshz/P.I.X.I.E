import json
import os
import sqlite3
import stat
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from google.auth.exceptions import RefreshError

import backend.main as main_module
from backend.agent.core import sanitize_assistant_response
from backend.integrations.gmail.scopes import GMAIL_SCOPES
from backend.security.kill_switch import is_killed, reset_kill_switch
from backend.storage import db_adapter
from backend.tools.registry import ToolRegistry
from scripts import refresh_gmail_token

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def test_css_scrollback_and_mobile_chronological_layout():
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    assert 'id="chat-box"' in html
    assert 'data-greeting="true"' in html
    assert 'class="message system-msg hidden" data-greeting="true"' in html
    assert "Good morning, Sir." not in html
    assert "CHAT_REQUEST_TIMEOUT_MS = 90000" in app_js
    assert "viewport-fit=cover" in html
    assert "interactive-widget=resizes-content" in html
    assert "maximum-scale=1.0" in html
    assert 'id="voice-toggle-btn"' in html
    assert "status-pill" in html
    assert "top-bar" in html
    assert "column-reverse" not in css
    assert "overflow-wrap: anywhere;" not in css

    for required in (
        "flex: 1 1 auto;",
        "min-height: 0;",
        "overflow-y: auto;",
        "-webkit-overflow-scrolling: touch;",
        "flex-direction: column;",
        "align-self: flex-start;",
        "align-self: flex-end;",
        "background-color: #141414;",
        "border: 1px solid #262626;",
        "border-radius: 14px 14px 4px 14px;",
        "max-width: 82%;",
        "max-width: 88%;",
        "font-size: 15px;",
        "line-height: 1.55;",
        "overflow-wrap: break-word;",
        "word-break: normal;",
        "hyphens: none;",
        "min-width: 44px;",
        "min-height: 44px;",
        "calc(12px + env(safe-area-inset-bottom))",
        "var(--app-height, 100dvh)",
    ):
        assert required in css, f"Missing CSS rule: {required}"

    assert "@media (max-width: 768px)" in css
    assert "@media (max-width: 600px)" in css
    mobile_section = css.split("@media (max-width: 768px)", 1)[1].split("/* 12.", 1)[0]
    assert "flex-direction: column;" in mobile_section
    assert "align-self: flex-start;" in mobile_section
    assert "align-self: flex-end;" in mobile_section
    assert "calc(12px + env(safe-area-inset-bottom))" in mobile_section
    assert "flex-wrap: nowrap;" in mobile_section
    assert "gap: 8px;" in mobile_section
    assert "padding: 4px 8px;" in mobile_section
    assert "font-size: 11px;" in mobile_section
    assert "width: 34px;" in mobile_section
    assert "height: 34px;" in mobile_section
    assert "visualViewport" in app_js


def test_ui_chat_greeting_dedup_audio_unlock_fallback_and_send_persistence():
    node_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function matchesSelector(el, sel) {
    if (!el || !sel) return false;
    if (sel.startsWith('#')) return el.id === sel.slice(1);
    if (sel.startsWith('.')) return el.classList.contains(sel.slice(1));
    if (sel === '[data-greeting="true"]') return el.getAttribute('data-greeting') === 'true';
    return false;
}

function makeElement(tag = 'div', id = '') {
    let _innerHTML = '';
    const classes = new Set();
    const el = {
        tagName: tag.toUpperCase(),
        id,
        value: '',
        textContent: '',
        style: { setProperty(k, v) { this[k] = v; } },
        attrs: {},
        dataset: {},
        listeners: {},
        children: [],
        parentNode: null,
        scrollTop: 0,
        scrollHeight: 120,
        disabled: false,
        placeholder: '',
        classList: {
            add(...names) { names.forEach((n) => classes.add(n)); },
            remove(...names) { names.forEach((n) => classes.delete(n)); },
            toggle(name) {
                if (classes.has(name)) classes.delete(name);
                else classes.add(name);
            },
            contains(name) { return classes.has(name); },
        },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
        removeAttribute(k) { delete this.attrs[k]; },
        appendChild(child) {
            if (!child) return child;
            if (child.parentNode && Array.isArray(child.parentNode.children)) {
                child.parentNode.children = child.parentNode.children.filter((c) => c !== child);
            }
            child.parentNode = this;
            this.children.push(child);
            this.scrollHeight = this.children.length * 60;
            return child;
        },
        prepend(child) {
            if (!child) return child;
            if (child.parentNode && Array.isArray(child.parentNode.children)) {
                child.parentNode.children = child.parentNode.children.filter((c) => c !== child);
            }
            child.parentNode = this;
            this.children.unshift(child);
            this.scrollHeight = this.children.length * 60;
            return child;
        },
        insertBefore(child, refNode) {
            if (!refNode) return this.appendChild(child);
            if (child.parentNode && Array.isArray(child.parentNode.children)) {
                child.parentNode.children = child.parentNode.children.filter((c) => c !== child);
            }
            const idx = this.children.indexOf(refNode);
            child.parentNode = this;
            if (idx === -1) this.children.push(child);
            else this.children.splice(idx, 0, child);
            return child;
        },
        remove() {
            if (this.parentNode) {
                this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
                this.parentNode = null;
            }
        },
        get firstChild() { return this.children[0] || null; },
        get firstElementChild() { return this.children[0] || null; },
        querySelector(sel) {
            for (const c of this.children) {
                if (matchesSelector(c, sel)) return c;
                const nested = c.querySelector(sel);
                if (nested) return nested;
            }
            return null;
        },
        querySelectorAll(sel) {
            const out = [];
            for (const c of this.children) {
                if (matchesSelector(c, sel)) out.push(c);
                out.push(...c.querySelectorAll(sel));
            }
            return out;
        },
        addEventListener(type, fn) {
            this.listeners[type] = this.listeners[type] || [];
            this.listeners[type].push(fn);
        },
        closest(sel) {
            return matchesSelector(this, sel) ? this : null;
        },
        focus() {},
        set innerHTML(v) {
            _innerHTML = String(v);
            this.children.forEach((c) => { c.parentNode = null; });
            this.children = [];
        },
        get innerHTML() { return _innerHTML; },
    };
    return el;
}

const elements = {};
function registerEl(id, tag = 'div') {
    if (!elements[id]) elements[id] = makeElement(tag, id);
    return elements[id];
}
const chatBoxEl = registerEl('chat-box', 'main');
const greetingRow = makeElement('div');
greetingRow.classList.add('message', 'system-msg');
greetingRow.setAttribute('data-greeting', 'true');
const greetingContent = registerEl('initial-greeting', 'div');
greetingContent.classList.add('message-content');
greetingRow.appendChild(greetingContent);
chatBoxEl.appendChild(greetingRow);

const docListeners = {};
const vvListeners = {};
const storageMap = new Map();
const fakeStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
};

const spokenUtterances = [];
class FakeUtterance {
    constructor(text) {
        this.text = text;
        this.lang = 'en-US';
        this.rate = 1.0;
        this.pitch = 1.0;
        this.volume = 1.0;
        this.onend = null;
        this.onerror = null;
    }
}

let rejectPlayWithNotAllowed = false;
let stallTtsRequest = false;
let ttsStallAttempts = 0;
let failNextChatRequest = false;
class FakeAudio {
    constructor(src) {
        this.src = src;
        this.volume = 1.0;
        this.muted = false;
        this.playbackRate = 1.0;
        this.defaultPlaybackRate = 1.0;
    }
    addEventListener() {}
    removeEventListener() {}
    pause() {}
    play() {
        if (rejectPlayWithNotAllowed) {
            const err = new Error('play() failed');
            err.name = 'NotAllowedError';
            return Promise.reject(err);
        }
        return Promise.resolve();
    }
}

let audioCtxPrimed = 0;
class FakeAudioContext {
    constructor() {
        this.state = 'suspended';
        this.destination = {};
    }
    resume() {
        this.state = 'running';
        return Promise.resolve();
    }
    createBuffer() { return {}; }
    createBufferSource() {
        return {
            connect() {},
            start() { audioCtxPrimed += 1; },
        };
    }
}

let resolveSessionsFetch = null;
let mockHistoryMessages = [];
const fakeFetch = (url, options = {}) => {
    const u = String(url);
    if (u.endsWith('/tts')) {
        if (stallTtsRequest) {
            ttsStallAttempts += 1;
            return new Promise((resolve, reject) => {
                if (options.signal) {
                    options.signal.addEventListener('abort', () => {
                        const err = new Error('Aborted');
                        err.name = 'AbortError';
                        reject(err);
                    });
                }
            });
        }
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            blob: async () => new Blob(['mp3'], { type: 'audio/mpeg' }),
        });
    }
    if (u.includes('/sessions?') && (!options.method || options.method === 'GET')) {
        return new Promise((resolve) => {
            resolveSessionsFetch = () => resolve({
                ok: true,
                status: 200,
                headers: new Headers(),
                json: async () => [{ id: 'sess-1', title: 'New Chat' }],
            });
        });
    }
    if (u.endsWith('/sessions/sess-1')) {
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({ id: 'sess-1', title: 'New Chat' }),
        });
    }
    if (u.endsWith('/sessions/sess-1/messages')) {
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => mockHistoryMessages,
        });
    }
    if (u.endsWith('/chat')) {
        if (failNextChatRequest) {
            failNextChatRequest = false;
            const err = new Error('Aborted');
            err.name = 'AbortError';
            err.isTimeout = true;
            return Promise.reject(err);
        }
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({
                session_id: 'sess-1',
                session_title: 'Remember this message!',
                title: 'Remember this message!',
                response: 'Hello right back!',
                spoken_response: 'Hello right back!'
            }),
        });
    }
    return Promise.resolve({
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => ({ status: 'ok', sessions: [] }),
    });
};

const docEl = makeElement('html');
const context = {
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => fn(),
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
        documentElement: docEl,
        body: makeElement('body'),
        getElementById: (id) => registerEl(id),
        querySelector: () => makeElement('div'),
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
        AudioContext: FakeAudioContext,
        visualViewport: {
            height: 540,
            addEventListener(type, fn) {
                vvListeners[type] = vvListeners[type] || [];
                vvListeners[type].push(fn);
            },
        },
        addEventListener: () => {},
        removeEventListener: () => {},
        speechSynthesis: {
            speaking: false,
            getVoices: () => [],
            cancel: () => {},
            speak: (utt) => {
                spokenUtterances.push(utt.text);
                if (typeof utt.onend === 'function') utt.onend();
            },
            addEventListener: () => {},
            removeEventListener: () => {},
        },
    },
};
context.window.fetch = fakeFetch;
context.window.localStorage = fakeStorage;
context.window.sessionStorage = fakeStorage;

vm.createContext(context);
vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);

(async () => {
    const voiceCfg = vm.runInContext('VOICE_CONFIG', context);
    assert.equal(voiceCfg.ttsTimeoutMs, 4000);
    assert.equal(voiceCfg.voiceWaitTimeoutMs, 300);

    // Verify waitForVoices caps at 300ms when voiceschanged never fires
    const t0 = Date.now();
    await context.waitForVoices(2000);
    const elapsedMs = Date.now() - t0;
    assert.ok(elapsedMs < 600, `waitForVoices took too long: ${elapsedMs}ms`);

    // 1. User sends a message while initial bootstrap fetch is still in flight -> must NOT disappear!
    const userInputEl = registerEl('user-input', 'input');
    userInputEl.value = 'Remember this message!';
    const sendPromise = context.sendMessage(false);
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(
        chatBoxEl.children.some((c) => c.classList.contains('user-msg') && c.children[0].textContent === 'Remember this message!'),
        'User message should appear immediately before /chat'
    );
    assert.ok(resolveSessionsFetch, 'Expected initial /sessions request');
    resolveSessionsFetch();
    await sendPromise;

    const renderedTexts = chatBoxEl.children.map((c) => c.children[0]?.textContent || '');
    assert.ok(renderedTexts.includes('Remember this message!'), `User message vanished: ${JSON.stringify(renderedTexts)}`);
    assert.ok(renderedTexts.includes('Hello right back!'), `Assistant reply missing: ${JSON.stringify(renderedTexts)}`);
    assert.ok(
        renderedTexts.indexOf('Remember this message!') < renderedTexts.indexOf('Hello right back!'),
        `Chronological order broken: ${JSON.stringify(renderedTexts)}`
    );

    // Greeting must NEVER sit below existing user/assistant messages or be re-added over non-empty chat
    context.renderSingleGreeting('Good afternoon, Sir.', { speak: false });
    const afterGreetingTry = chatBoxEl.children.map((c) => c.children[0]?.textContent || '');
    assert.ok(
        !afterGreetingTry.includes('Good afternoon, Sir.') ||
        afterGreetingTry.indexOf('Good afternoon, Sir.') < afterGreetingTry.indexOf('Remember this message!'),
        `Greeting rendered after user message: ${JSON.stringify(afterGreetingTry)}`
    );

    // 2. Greeting deduplication, NO TTS on static greeting, audio unlock on click, and NotAllowedError fallback on actual replies
    rejectPlayWithNotAllowed = true;
    chatBoxEl.innerHTML = '';
    const g1 = makeElement('div');
    g1.classList.add('message', 'system-msg', 'hidden');
    g1.setAttribute('data-greeting', 'true');
    const c1 = registerEl('initial-greeting', 'div');
    g1.appendChild(c1);
    chatBoxEl.appendChild(g1);
    vm.runInContext('userSentMessageInSession = false; greetingSpoken = false; audioUnlocked = false; pendingGreetingText = null;', context);

    const beforeGreetingSpokenCount = spokenUtterances.length;
    context.renderSingleGreeting('Good afternoon, Sir.');
    context.renderSingleGreeting('Good afternoon, Sir.');
    assert.equal(chatBoxEl.children.length, 1, 'Greeting rendered twice instead of once');
    assert.equal(g1.classList.contains('hidden'), false, 'Greeting row should be unhidden after session load');

    context.document.dispatchEvent({ type: 'pointerdown', target: chatBoxEl });
    await new Promise((r) => setTimeout(r, 150));
    assert.equal(audioCtxPrimed, 1);
    // Static initial greeting must NEVER trigger TTS playback!
    assert.equal(spokenUtterances.length, beforeGreetingSpokenCount);

    // Actual assistant replies DO speak cleanly and fall back on NotAllowedError
    context.handleAssistantResponsePayload({
        session_id: 'sess-1',
        session_title: 'Updated Sidebar Title',
        response: 'Here is your actual reply.',
        spoken_response: 'Here is your actual reply.',
    });
    await new Promise((r) => setTimeout(r, 350));
    assert.ok(spokenUtterances.includes('Here is your actual reply.'));

    // 2b. Verify 90s timeout & retryable error UI instead of legacy static error
    assert.equal(vm.runInContext('CHAT_REQUEST_TIMEOUT_MS', context), 90000);
    failNextChatRequest = true;
    userInputEl.value = 'Retryable query';
    await context.sendMessage(false);
    const errRow = chatBoxEl.children.find((c) => c.classList.contains('retryable-error-msg'));
    assert.ok(errRow, 'Expected retryable error bubble on timeout/network failure');
    assert.ok(!errRow.children[0].children[0].textContent.includes('Cannot connect to P.I.X.I.E. core backend.'));
    const retryBtn = errRow.querySelector('.retry-request-btn');
    assert.ok(retryBtn && retryBtn.listeners.click && retryBtn.listeners.click.length > 0);
    await retryBtn.listeners.click[0]();
    assert.ok(!chatBoxEl.children.some((c) => c.classList.contains('retryable-error-msg')));
    assert.ok(chatBoxEl.children.some((c) => c.children[0]?.textContent === 'Hello right back!'));

    // 3. No raw tool JSON bubbles rendered in /chat responses or session history reload
    chatBoxEl.innerHTML = '';
    context.handleAssistantResponsePayload({
        response: '{"tool_result":{"status":"ok"}}',
        tool_result: '{"raw":"leak"}',
        tool_output: 'secret-tool-output',
    });
    assert.equal(chatBoxEl.children.length, 0, 'Intermediate tool_result JSON should not render in chat');

    context.handleAssistantResponsePayload({
        response: '{"status":"error","error":"gmail_reauth_required","message":"invalid_grant: expired"}',
    });
    assert.equal(chatBoxEl.children.length, 1);
    const renderedGmailMsg = chatBoxEl.children[0].children[0].textContent;
    assert.ok(!renderedGmailMsg.startsWith('{'), `Raw JSON rendered: ${renderedGmailMsg}`);
    assert.ok(renderedGmailMsg.includes('refresh_gmail_token.py'));

    // Session history filters out role="tool", empty assistant tool-call stubs, and stray greetings
    mockHistoryMessages = [
        { role: 'user', content: 'Check my emails' },
        { role: 'assistant', content: '' },
        { role: 'tool', content: '{"status":"error","error":"gmail_api_error","message":"raw"}' },
        { role: 'assistant', content: 'Your Gmail token needs re-authentication.' },
    ];
    await context.loadSessionHistory('sess-1');
    const historyTexts = chatBoxEl.children.map((c) => c.children[0]?.textContent || '');
    assert.deepEqual(historyTexts, ['Check my emails', 'Your Gmail token needs re-authentication.']);

    // 4. visualViewport resize updates --app-height and keeps chat scrolled cleanly
    for (const cb of vvListeners.resize || []) cb();
    assert.equal(docEl.style['--app-height'], '540px');

    // 5. /api/tts AbortController timeout retries once and triggers fallback instead of hanging/silent exit
    rejectPlayWithNotAllowed = false;
    stallTtsRequest = true;
    ttsStallAttempts = 0;
    voiceCfg.ttsTimeoutMs = 40;
    await context.speakText('Fallback after timeout.');
    await new Promise((r) => setTimeout(r, 350));
    assert.equal(ttsStallAttempts, 2);
    assert.ok(spokenUtterances.includes('Fallback after timeout.'));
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
        f"Node UI flow test failed: {proc.stderr}\n{proc.stdout}"
    )


def test_debounced_turso_sync_and_ultra_fast_health_check(tmp_path, monkeypatch):
    sync_calls = {"count": 0}
    backing = sqlite3.connect(":memory:", check_same_thread=False)

    class SlowMockLibSQLConn:
        def execute(self, sql, params=()):
            return backing.execute(sql, params) if params else backing.execute(sql)

        def commit(self):
            backing.commit()

        def rollback(self):
            backing.rollback()

        def sync(self):
            time.sleep(0.25)
            sync_calls["count"] += 1

        def close(self):
            backing.close()

    fake_libsql = MagicMock()
    fake_libsql.connect.return_value = SlowMockLibSQLConn()

    db_adapter.reset_sync_state()
    monkeypatch.setattr(db_adapter, "libsql", fake_libsql)
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://pixie-fast.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "turso-fast-token")

    db_file = str(tmp_path / "fast_sessions.db")

    conn1 = db_adapter.connect_sqlite(db_file)
    conn2 = db_adapter.connect_sqlite(db_file)
    assert sync_calls["count"] == 1

    t_start = time.perf_counter()
    conn1.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
    for i in range(5):
        conn1.execute("INSERT INTO t (id) VALUES (?)", (i,))
        conn1.commit()
    elapsed_commits = time.perf_counter() - t_start
    assert elapsed_commits < 0.05
    assert sync_calls["count"] == 1

    with db_adapter._SYNC_LOCK:
        db_adapter._LAST_SYNC_AT[conn1._sync_key] -= 20.0

    t_bg = time.perf_counter()
    for i in range(10, 14):
        conn1.execute("INSERT INTO t (id) VALUES (?)", (i,))
        conn1.commit()
    assert (time.perf_counter() - t_bg) < 0.05

    deadline = time.monotonic() + 2.0
    while sync_calls["count"] < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sync_calls["count"] == 2

    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json() == {"status": "ok"}
    assert health_res.headers.get("cache-control") == "no-store"
    assert sync_calls["count"] == 2

    conn2.close()
    conn1.close()
    db_adapter.reset_sync_state()


def test_gmail_invalid_grant_returns_reauth_required_without_kill_switch():
    reset_kill_switch()
    try:
        from backend.tools.gmail_read import ReadEmailsTool

        registry = ToolRegistry()
        registry.register(ReadEmailsTool())

        # Case 1: RefreshError during GmailClient credential refresh
        with patch("backend.tools.gmail_read.GmailClient") as mock_client_cls:
            mock_client_cls.side_effect = RefreshError(
                "invalid_grant: Token has been expired or revoked."
            )
            res = json.loads(registry.execute_tool("read_emails", "{}"))
            assert res["status"] == "error"
            assert res["error"] == "gmail_reauth_required"
            assert "refresh_gmail_token.py" in res["message"]
            assert is_killed() is False

        # Case 2: Backend assistant sanitization converts raw error JSON cleanly
        sanitized = sanitize_assistant_response(json.dumps(res))
        assert not sanitized.startswith("{")
        assert "refresh_gmail_token.py" in sanitized
        assert is_killed() is False
    finally:
        reset_kill_switch()


def test_refresh_gmail_token_script_generates_single_line_json(tmp_path, monkeypatch):
    token_file = tmp_path / ".gmail_token.json"
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GMAIL_CLIENT_ID=script_cid\nGMAIL_CLIENT_SECRET=script_csecret\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("GMAIL_CLIENT_ID", raising=False)
    monkeypatch.delenv("GMAIL_CLIENT_SECRET", raising=False)

    mock_creds = MagicMock()
    mock_creds.to_json.return_value = json.dumps(
        {
            "token": "fresh_tok",
            "refresh_token": "fresh_ref",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "script_cid",
            "client_secret": "script_csecret",
            "scopes": GMAIL_SCOPES,
        },
        indent=2,
    )

    with patch("scripts.refresh_gmail_token.InstalledAppFlow") as mock_flow_cls:
        mock_flow = MagicMock()
        mock_flow.run_local_server.return_value = mock_creds
        mock_flow_cls.from_client_config.return_value = mock_flow

        single_line = refresh_gmail_token.refresh_gmail_token(
            token_path=token_file, env_path=env_file
        )

    assert "\n" not in single_line
    parsed = json.loads(single_line)
    assert parsed["token"] == "fresh_tok"
    assert parsed["refresh_token"] == "fresh_ref"
    assert token_file.exists()
    if hasattr(os, "stat"):
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
