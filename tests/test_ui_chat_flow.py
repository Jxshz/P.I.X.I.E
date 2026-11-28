import sqlite3
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

import backend.main as main_module
from backend.storage import db_adapter

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def test_css_scrollback_and_mobile_chronological_layout():
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")

    assert 'id="chat-box"' in html
    assert 'data-greeting="true"' in html
    assert "column-reverse" not in css

    for required in (
        "flex: 1 1 auto;",
        "min-height: 0;",
        "overflow-y: auto;",
        "-webkit-overflow-scrolling: touch;",
        "flex-direction: column;",
        "align-self: flex-start;",
        "align-self: flex-end;",
    ):
        assert required in css

    assert "@media (max-width: 600px)" in css
    mobile_section = css.split("@media (max-width: 600px)", 1)[1].split("/* 12.", 1)[0]
    assert "flex-direction: column;" in mobile_section
    assert "align-self: flex-start;" in mobile_section
    assert "align-self: flex-end;" in mobile_section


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
        style: {},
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
        remove() {
            if (this.parentNode) {
                this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
                this.parentNode = null;
            }
        },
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
const fakeFetch = (url, options = {}) => {
    const u = String(url);
    if (u.endsWith('/tts')) {
        if (stallTtsRequest) {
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
            json: async () => [],
        });
    }
    if (u.endsWith('/chat')) {
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({ response: 'Hello right back!', spoken_response: 'Hello right back!' }),
        });
    }
    return Promise.resolve({
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => ({ status: 'ok', sessions: [] }),
    });
};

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
        body: makeElement('body'),
        getElementById: (id) => registerEl(id),
        querySelector: (sel) => makeElement('div'),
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
    // Now initial /sessions resolves mid-send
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

    // 2. Greeting deduplication & NotAllowedError -> immediate Web Speech fallback
    rejectPlayWithNotAllowed = true;
    chatBoxEl.innerHTML = '';
    const g1 = makeElement('div');
    g1.classList.add('message', 'system-msg');
    g1.setAttribute('data-greeting', 'true');
    const c1 = registerEl('initial-greeting', 'div');
    g1.appendChild(c1);
    chatBoxEl.appendChild(g1);
    vm.runInContext('userSentMessageInSession = false; greetingSpoken = false; audioUnlocked = false; pendingGreetingText = null;', context);

    context.renderSingleGreeting('Good afternoon, Sir.', { speak: true });
    context.renderSingleGreeting('Good afternoon, Sir.', { speak: true });
    assert.equal(chatBoxEl.children.length, 1, 'Greeting rendered twice instead of once');

    // First gesture unlocks AudioContext and speaks queued greeting (NotAllowedError falls back to Web Speech)
    context.document.dispatchEvent({ type: 'pointerdown', target: chatBoxEl });
    await new Promise((r) => setTimeout(r, 350));
    assert.equal(audioCtxPrimed, 1);
    assert.ok(spokenUtterances.includes('Good afternoon, Sir.'));

    // Second gesture must NOT re-trigger unlock or re-speak greeting
    const countAfterFirst = spokenUtterances.length;
    context.document.dispatchEvent({ type: 'touchstart', target: chatBoxEl });
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(spokenUtterances.length, countAfterFirst);

    // 3. /api/tts AbortController timeout triggers fallback instead of hanging/silent exit
    rejectPlayWithNotAllowed = false;
    stallTtsRequest = true;
    voiceCfg.ttsTimeoutMs = 40;
    await context.speakText('Fallback after timeout.');
    await new Promise((r) => setTimeout(r, 350));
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

    # Startup sync runs once; second connection to same DB skips redundant startup sync
    conn1 = db_adapter.connect_sqlite(db_file)
    conn2 = db_adapter.connect_sqlite(db_file)
    assert sync_calls["count"] == 1

    # Commits within the 10s debounce window return <5ms without calling sync()
    t_start = time.perf_counter()
    conn1.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
    for i in range(5):
        conn1.execute("INSERT INTO t (id) VALUES (?)", (i,))
        conn1.commit()
    elapsed_commits = time.perf_counter() - t_start
    assert elapsed_commits < 0.05
    assert sync_calls["count"] == 1

    # After 10s debounce window expires, commit returns immediately while 1 background sync runs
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

    # GET /health never invokes DB sync or blocks
    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json() == {"status": "ok"}
    assert health_res.headers.get("cache-control") == "no-store"
    assert sync_calls["count"] == 2

    conn2.close()
    conn1.close()
    db_adapter.reset_sync_state()
