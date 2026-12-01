import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.core import AgentCore
from backend.agent.session_manager import SessionManager
from backend.agent.token_governor import TokenGovernor
from backend.security.kill_switch import reset_kill_switch, trigger_kill_switch
from backend.storage.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def isolated_client(tmp_path):
    db_file = str(tmp_path / "p0_sessions.db")
    store = SessionStore(db_file)
    mgr = SessionManager(session_store=store)
    reset_kill_switch()
    with patch("backend.main.session_manager", mgr):
        with TestClient(main_module.app) as client:
            yield client, mgr, store
    reset_kill_switch()
    mgr.close()


def test_usage_and_status_endpoints_return_governor_telemetry(isolated_client):
    client, mgr, store = isolated_client

    # Initial OPTIMAL state
    usage_res = client.get("/api/usage")
    assert usage_res.status_code == 200
    u = usage_res.json()
    for key in (
        "tokens_used_today",
        "daily_token_limit",
        "remaining_tokens",
        "active_model",
        "fallback_model",
        "requests_today",
        "governor_status",
        "storage_footprint",
        "storage_bytes",
    ):
        assert key in u, f"Missing key in /api/usage: {key}"
    assert u["governor_status"] == "OPTIMAL"
    assert u["remaining_tokens"] == u["daily_token_limit"] - u["tokens_used_today"]

    # /api/status mirrors the live telemetry
    status_res = client.get("/api/status")
    assert status_res.status_code == 200
    s = status_res.json()
    assert s["governor_status"] == "OPTIMAL"
    assert s["active_model"] == u["active_model"]
    assert s["fallback_model"] == u["fallback_model"]

    # Simulate THROTTLED via governor mark_throttled()
    mgr.governor.mark_throttled()
    throttled_res = client.get("/api/usage").json()
    assert throttled_res["governor_status"] == "THROTTLED"

    # Simulate HALTED via kill switch
    trigger_kill_switch()
    halted_res = client.get("/api/usage").json()
    assert halted_res["governor_status"] == "HALTED"
    reset_kill_switch()

    # Simulate HALTED via exhausted daily token budget
    gov = TokenGovernor()
    gov.tpd_limit = 100
    gov.max_completion_tokens = 10
    ok, _msg, res = gov.preflight([{"role": "user", "content": "hi"}])
    assert ok and res is not None
    gov.record_usage(res, actual_usage={"total_tokens": 100})
    assert gov.get_status()["governor_status"] == "HALTED"


def test_session_store_prune_empty_sessions_and_vacuum(tmp_path):
    db_file = str(tmp_path / "compact.db")
    store = SessionStore(db_file)
    try:
        stale_empty = store.create_session("Stale Empty")
        fresh_empty = store.create_session("Fresh Empty")
        populated = store.create_session("Populated")
        store.add_message(populated["id"], "user", "Keep this session")

        # Make stale_empty older than 5 minutes
        conn = store._get_connection()
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?",
            (time.time() - 600.0, stale_empty["id"]),
        )
        conn.commit()

        # list_sessions automatically prunes stale empty sessions while keeping fresh/populated ones
        sessions = store.list_sessions()
        ids = {s["id"] for s in sessions}
        assert stale_empty["id"] not in ids
        assert fresh_empty["id"] in ids
        assert populated["id"] in ids

        # compact_storage prunes remaining empty sessions when min_age_seconds=0 and vacuums
        report = store.compact_storage(min_age_seconds=0.0)
        assert report["pruned_sessions"] == 1
        assert report["vacuumed"] is True
        assert store.get_session(fresh_empty["id"]) is None
        assert store.get_session(populated["id"]) is not None
    finally:
        store.close()


def test_rolling_memory_keeps_full_db_and_compacts_groq_payload(tmp_path):
    db_file = str(tmp_path / "rolling.db")
    store = SessionStore(db_file)
    try:
        sid = "rolling-sess"
        store.create_session("Rolling Chat", session_id=sid)

        # Turn 1 includes explicit user facts/preferences that must survive eviction
        store.add_message(
            sid,
            "user",
            "My name is Joshva and I prefer concise replies without emojis.",
        )
        store.add_message(sid, "assistant", "Understood, Sir. I will stay concise.")

        # Add 15 more turns (total 16 turns > MAX_VERBATIM_TURNS=12)
        for i in range(1, 16):
            store.add_message(sid, "user", f"Turn {i}: explain topic number {i}.")
            store.add_message(
                sid, "assistant", f"Answer {i}: details for topic {i}."
            )

        agent = AgentCore(session_store=store, session_id=sid, enable_memory=False)
        agent._trim_context()

        # Full 32 messages remain untouched in SQLite
        assert len(store.get_messages(sid)) == 32

        # Working history keeps at most 12 verbatim user turns
        user_turns_in_ram = sum(
            1 for m in agent.conversation_history if m.get("role") == "user"
        )
        assert user_turns_in_ram == 12

        # Groq payload injects rolling summary & extracted user facts while saving tokens
        llm_msgs = agent._get_llm_messages()
        combined_system = "\n".join(
            m["content"] for m in llm_msgs if m.get("role") == "system"
        )
        assert "[Rolling Conversation Memory]" in combined_system
        assert "Joshva" in combined_system
        assert "concise replies" in combined_system
        assert "Earlier Turns Summary:" in combined_system

        # Reconstructing AgentCore from SQLite restores rolling memory cleanly
        agent_reloaded = AgentCore(
            session_store=store, session_id=sid, enable_memory=False
        )
        assert "Joshva" in "; ".join(agent_reloaded._extracted_facts)
    finally:
        store.close()


def test_frontend_layout_orb_dock_guard_usage_popover_and_optimistic_sessions():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    # 1. Greeting placed directly BELOW orb and status pill
    hero_section = html.split('id="hero-stage"', 1)[1].split("</section>", 1)[0]
    assert hero_section.index('id="plasma-orb-canvas"') < hero_section.index(
        'id="agent-status-pill"'
    )
    assert hero_section.index('id="agent-status-pill"') < hero_section.index(
        'id="hero-greeting"'
    )

    # 2. CSS checks for scrollable mid-height history drawer, overflow protection, greeting & usage popover
    assert "max-height: 58vh;" in css
    assert "top: 64px;" in css
    assert "right: 16px;" in css
    assert "border-radius: 12px;" in css
    assert "max-height: calc(58vh - 110px);" in css
    assert "1.1s cubic-bezier(0.22, 1, 0.36, 1)" in css
    assert ".usage-progress-track" in css
    assert ".governor-status-badge" in css

    # 3. JS checks for dock guard, offscreen cache, usage endpoint, and greeting delay
    assert "isOrbDockedLeft" in js
    assert "ensureOrbOffscreenBuffers" in js
    assert "/api/usage" in js
    assert "1200" in js

    # 4. Runtime Node tests: orb dock guard, optimistic sessions, and usage popover
    node_script = """
    const assert = require('node:assert/strict');
    const fs = require('node:fs');
    const vm = require('node:vm');

    function makeElement(tag = 'div', id = '') {
        let _innerHTML = '';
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
            classList: {
                add(...names) { names.forEach(n => classes.add(n)); },
                remove(...names) { names.forEach(n => classes.delete(n)); },
                contains(n) { return classes.has(n); },
                toggle(n, force) {
                    if (force === true) { classes.add(n); return true; }
                    if (force === false) { classes.delete(n); return false; }
                    if (classes.has(n)) { classes.delete(n); return false; }
                    classes.add(n); return true;
                },
            },
            setAttribute(k, v) { this.attrs[k] = String(v); },
            getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
            removeAttribute(k) { delete this.attrs[k]; },
            appendChild(child) {
                if (!child) return child;
                if (child.parentNode && Array.isArray(child.parentNode.children)) {
                    child.parentNode.children = child.parentNode.children.filter(c => c !== child);
                }
                child.parentNode = this;
                this.children.push(child);
                return child;
            },
            prepend(child) {
                if (!child) return child;
                if (child.parentNode && Array.isArray(child.parentNode.children)) {
                    child.parentNode.children = child.parentNode.children.filter(c => c !== child);
                }
                child.parentNode = this;
                this.children.unshift(child);
                return child;
            },
            remove() {
                if (this.parentNode && Array.isArray(this.parentNode.children)) {
                    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
                    this.parentNode = null;
                }
            },
            getContext() { return null; },
            querySelector() { return null; },
            querySelectorAll() { return []; },
            addEventListener(type, fn) {
                this.listeners[type] = this.listeners[type] || [];
                this.listeners[type].push(fn);
            },
            focus() {},
            getBoundingClientRect() { return { left: 0, top: 0, width: 220, height: 220 }; },
            set innerHTML(v) {
                _innerHTML = String(v);
                this.children.forEach(c => { c.parentNode = null; });
                this.children = [];
            },
            get innerHTML() { return _innerHTML; },
        };
    }

    const els = {};
    function reg(id, tag = 'div') {
        if (!els[id]) els[id] = makeElement(tag, id);
        return els[id];
    }

    reg('chat-box', 'main');
    reg('hero-stage', 'section');
    reg('hero-greeting', 'div');
    reg('initial-greeting', 'div');
    reg('agent-status', 'span');
    reg('agent-status-pill', 'div');
    reg('plasma-orb-container', 'div');
    reg('plasma-orb-canvas', 'canvas');
    reg('user-input', 'input');
    reg('send-btn', 'button');
    reg('mic-btn', 'button');
    reg('usage-toggle-btn', 'button');
    reg('usage-dashboard', 'section');
    reg('session-sidebar', 'aside');
    reg('session-list', 'div');

    // Seed hero-stage initial children
    els['hero-stage'].appendChild(els['plasma-orb-container']);
    els['hero-stage'].appendChild(els['agent-status-pill']);
    els['hero-stage'].appendChild(els['hero-greeting']);
    els['usage-dashboard'].classList.add('hidden');
    els['session-sidebar'].classList.add('hidden');

    let resizeCalls = 0;
    let createFetchCount = 0;
    let deleteFetchCount = 0;
    let resolvePendingPost = null;
    let resolvePendingDelete = null;

    const fakeFetch = (url, options = {}) => {
        const u = String(url);
        const method = (options.method || 'GET').toUpperCase();
        if (u.endsWith('/api/usage')) {
            return Promise.resolve({
                ok: true,
                status: 200,
                headers: new Headers(),
                json: async () => ({
                    tokens_used_today: 4200,
                    daily_token_limit: 200000,
                    remaining_tokens: 195800,
                    active_model: 'llama-3.3-70b-versatile',
                    fallback_model: 'llama-3.3-70b-versatile',
                    requests_today: 7,
                    governor_status: 'OPTIMAL',
                    storage_footprint: '128.0 KB',
                    sessions_count: 2,
                    tokens_day: 4200,
                    tpd_limit: 200000,
                    requests_day: 7,
                    rpd_limit: 1000,
                    requests_minute: 1,
                    rpm_limit: 30,
                    tokens_minute: 400,
                    tpm_limit: 8000,
                    rpm_remaining: 29,
                    tpm_remaining: 7600,
                    rpd_remaining: 993,
                    tpd_remaining: 195800,
                    days: [],
                }),
            });
        }
        if (u.endsWith('/sessions') && method === 'POST') {
            createFetchCount += 1;
            const body = JSON.parse(options.body || '{}');
            return new Promise((resolve) => {
                resolvePendingPost = () => resolve({
                    ok: true,
                    status: 201,
                    headers: new Headers(),
                    json: async () => ({
                        id: body.session_id || 'srv-new',
                        title: body.title || 'New Chat',
                        created_at: 1,
                        updated_at: 1,
                    }),
                });
            });
        }
        if (u.includes('/sessions/') && method === 'DELETE') {
            deleteFetchCount += 1;
            return new Promise((resolve) => {
                resolvePendingDelete = () => resolve({
                    ok: true,
                    status: 200,
                    headers: new Headers(),
                    json: async () => ({ status: 'deleted' }),
                });
            });
        }
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ([]),
        });
    };

    const storageMap = new Map();
    const fakeStorage = {
        getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
        setItem(k, v) { storageMap.set(k, String(v)); },
        removeItem(k) { storageMap.delete(k); },
    };

    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: (fn) => fn(),
        Headers,
        AbortController,
        fetch: fakeFetch,
        localStorage: fakeStorage,
        sessionStorage: fakeStorage,
        navigator: { userAgent: 'Mozilla/5.0' },
        document: {
            readyState: 'loading',
            body: makeElement('body'),
            getElementById: (id) => reg(id),
            querySelector: () => makeElement('div'),
            querySelectorAll: () => [],
            createElement: (tag) => makeElement(tag),
            addEventListener: () => {},
            removeEventListener: () => {},
        },
        window: {
            location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
            localStorage: fakeStorage,
            sessionStorage: fakeStorage,
            addEventListener: () => {},
            removeEventListener: () => {},
        },
    };

    vm.createContext(context);
    vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);

    // Wrap resizePlasmaCanvas inside the VM global scope to count buffer resets while typing
    vm.runInContext(`
        const __origResize = resizePlasmaCanvas;
        globalThis.__resizeCalls = 0;
        resizePlasmaCanvas = () => {
            globalThis.__resizeCalls += 1;
            return __origResize();
        };
    `, context);

    // A. Typing multiple characters triggers dock ONLY once (on 1st character)
    assert.equal(vm.runInContext('isOrbDockedLeft', context), false);
    const inputEl = els['user-input'];
    const onInput = inputEl.listeners.input[0];

    inputEl.value = 'h';
    onInput();
    assert.equal(vm.runInContext('isOrbDockedLeft', context), true);
    const resizeAfterFirstChar = vm.runInContext('globalThis.__resizeCalls', context);
    assert.equal(resizeAfterFirstChar, 1);

    // Subsequent keystrokes must NEVER re-trigger DOM moves or canvas resets
    const orbParentBefore = els['plasma-orb-container'].parentNode;
    for (const val of ['he', 'hel', 'hell', 'hello world']) {
        inputEl.value = val;
        onInput();
    }
    assert.equal(vm.runInContext('globalThis.__resizeCalls', context), resizeAfterFirstChar);
    assert.equal(els['plasma-orb-container'].parentNode, orbParentBefore);

    // B. Optimistic + New Chat updates state in 0ms while POST is still pending
    vm.runInContext('userSentMessageInSession = true; currentSessionId = "old-1"; sessionsCache = [{ id: "old-1", title: "Old Chat" }];', context);
    context.handleCreateNewSession();
    const newSid = vm.runInContext('currentSessionId', context);
    assert.notEqual(newSid, 'old-1');
    assert.equal(els['session-list'].children.length, 2);
    assert.equal(createFetchCount, 1);
    if (resolvePendingPost) resolvePendingPost();

    // C. Optimistic delete updates UI in 0ms while DELETE is still pending
    context.handleDeleteSession('old-1');
    assert.equal(els['session-list'].children.length, 1);
    assert.equal(deleteFetchCount, 1);
    if (resolvePendingDelete) resolvePendingDelete();

    // D. Usage popover opens without hiding chat-box and populates live telemetry
    (async () => {
        els['chat-box'].classList.remove('hidden');
        els['usage-toggle-btn'].listeners.click[0]();
        assert.equal(els['usage-dashboard'].classList.contains('hidden'), false);
        assert.equal(els['chat-box'].classList.contains('hidden'), false);
        await new Promise(r => setTimeout(r, 20));
        assert.equal(els['governor-status-badge'].textContent, 'OPTIMAL');
        assert.equal(els['tok-today'].textContent, '4,200 / 200,000');
        assert.equal(els['active-model'].textContent, 'LLAMA-3.3-70B-VERSATILE');
        assert.equal(els['storage-footprint'].textContent, '128.0 KB (2 chats)');
        assert.equal(els['usage-progress-fill'].style.width, '2.1%');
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
        f"Node test failed:\n{proc.stderr}\n{proc.stdout}"
    )
