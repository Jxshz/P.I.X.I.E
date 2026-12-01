import subprocess
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import backend.main as main_module
from backend.devices.relay import device_relay
from backend.tools.daily_briefing import DailyBriefingTool
from backend.tools.execution import ActionExecutionError, ExecutionContext

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def test_daily_briefing_endpoint_and_tool_graceful_partial_fallback(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    # Seed one queued device item
    queued = device_relay.transfer_queue.enqueue(
        "s24",
        "push_link",
        {"url": "https://example.com"},
        summary="Open notes on S24",
    )

    with (
        patch(
            "backend.tools.daily_briefing.ListEventsTool.execute",
            return_value=[{"title": "Standup", "start_date": "2026-12-01T09:30:00+05:30"}],
        ),
        patch(
            "backend.tools.daily_briefing.ListRemindersTool.execute",
            side_effect=ActionExecutionError("reminders_integration_error", "No macOS host"),
        ),
        patch(
            "backend.tools.daily_briefing.SearchEmailsTool.execute",
            return_value={
                "messages": [{"id": "m1", "subject": "Flight itinerary", "from": "air@example.com"}]
            },
        ),
    ):
        res = client.get("/api/briefing")

    assert res.status_code == 200
    body = res.json()
    assert body["calendar"]["status"] == "available"
    assert body["calendar"]["count"] == 1
    assert body["reminders"]["status"] == "unavailable"
    assert body["reminders"]["count"] == 0
    assert body["emails"]["status"] == "available"
    assert body["emails"]["count"] == 1
    assert body["tasks"]["status"] == "available"
    assert body["tasks"]["queued_count"] == 1
    assert any(it["id"] == queued["id"] for it in body["tasks"]["items"])
    assert "calendar event" in body["spoken_summary"]
    assert "unread email" in body["spoken_summary"]
    assert "queued device transfer" in body["spoken_summary"]

    # Tool registration contract on AgentCore
    ag = main_module.session_manager.get_or_create_session("default")
    tool = ag.tool_registry._tools.get("daily_briefing")
    assert isinstance(tool, DailyBriefingTool)

    # All-sources-unavailable fallback still produces a clean spoken summary
    with (
        patch(
            "backend.tools.daily_briefing.ListEventsTool.execute",
            side_effect=FileNotFoundError("osascript missing"),
        ),
        patch(
            "backend.tools.daily_briefing.ListRemindersTool.execute",
            side_effect=FileNotFoundError("osascript missing"),
        ),
        patch(
            "backend.tools.daily_briefing.SearchEmailsTool.execute",
            side_effect=ActionExecutionError("gmail_not_configured", "Missing token"),
        ),
    ):
        tool_out = tool.execute(
            ExecutionContext(tool_call_id="briefing_fallback_test", is_confirmed=False),
            include_emails=True,
        )
    assert tool_out["calendar"]["status"] == "unavailable"
    assert tool_out["reminders"]["status"] == "unavailable"
    assert tool_out["emails"]["status"] == "unavailable"
    assert tool_out["spoken_summary"].startswith("Good ")


def test_memory_management_rest_crud_lifecycle(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    # Create
    create_res = client.post(
        "/api/memory",
        json={"category": "user_preference", "key": "coffee", "value": "Black, no sugar"},
    )
    assert create_res.status_code == 201
    created = create_res.json()["memory"]
    mem_id = created["id"]
    assert created["category"] == "user_preference"
    assert created["key"] == "coffee"
    assert created["value"] == "Black, no sugar"

    # List & search
    list_res = client.get("/api/memory", params={"query": "Black"})
    assert list_res.status_code == 200
    list_body = list_res.json()
    assert list_body["count"] == 1
    assert list_body["memories"][0]["id"] == mem_id

    # Update value and category
    patch_res = client.patch(
        f"/api/memory/{mem_id}",
        json={"value": "Oat flat white", "category": "user_fact"},
    )
    assert patch_res.status_code == 200
    updated = patch_res.json()["memory"]
    assert updated["value"] == "Oat flat white"
    assert updated["category"] == "user_fact"

    # Reject empty value
    bad_patch = client.patch(f"/api/memory/{mem_id}", json={"value": "   "})
    assert bad_patch.status_code == 400

    # Soft-forget (hard=false) keeps inactive row accessible when active_only=false
    forget_res = client.delete(f"/api/memory/{mem_id}")
    assert forget_res.status_code == 200
    assert forget_res.json()["status"] == "forgotten"
    assert client.get("/api/memory").json()["count"] == 0
    inactive_list = client.get("/api/memory", params={"active_only": "false"}).json()
    assert any(m["id"] == mem_id and m["is_active"] is False for m in inactive_list["memories"])

    # Hard delete removes row permanently
    hard_res = client.delete(f"/api/memory/{mem_id}", params={"hard": "true"})
    assert hard_res.status_code == 200
    assert hard_res.json()["status"] == "deleted"
    assert client.get(f"/api/memory/{mem_id}").status_code in (404, 405)
    assert client.delete(f"/api/memory/{mem_id}").status_code == 404


def test_cross_device_active_session_continuity_endpoints(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    s1 = client.post("/sessions", json={"title": "Mobile S24 Thread"}).json()
    s2 = client.post("/sessions", json={"title": "Mac Research Thread"}).json()

    # POST /sessions updated global active pointer to newest created session (s2)
    active1 = client.get("/api/sessions/active")
    assert active1.status_code == 200
    assert active1.json()["session_id"] == s2["id"]

    # Switch globally to s1 (simulating selection on S24)
    put_res = client.put("/api/sessions/active", json={"session_id": s1["id"]})
    assert put_res.status_code == 200
    assert put_res.json()["session_id"] == s1["id"]

    # Another device querying GET /api/sessions/active receives s1
    active2 = client.get("/api/sessions/active").json()
    assert active2["session_id"] == s1["id"]
    assert active2["session"]["title"] == "Mobile S24 Thread"

    # Deleting active session advances global active pointer to remaining session (s2)
    del_res = client.delete(f"/sessions/{s1['id']}")
    assert del_res.status_code == 200
    active3 = client.get("/api/sessions/active").json()
    assert active3["session_id"] == s2["id"]

    # Selecting non-existent session returns 404 cleanly
    assert (
        client.put("/api/sessions/active", json={"session_id": "missing-id"}).status_code
        == 404
    )


def test_frontend_phase5_briefing_memory_and_session_continuity():
    node_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeElement(tag = 'div', id = '') {
    let _innerHTML = '';
    const classes = new Set();
    const el = {
        tagName: tag.toUpperCase(),
        id,
        className: '',
        value: '',
        textContent: '',
        attrs: {},
        dataset: {},
        style: { setProperty(k, v) { this[k] = v; } },
        listeners: {},
        children: [],
        parentNode: null,
        scrollTop: 0,
        scrollHeight: 0,
        clientHeight: 0,
        classList: {
            add(...names) { names.forEach((n) => classes.add(n)); },
            remove(...names) { names.forEach((n) => classes.delete(n)); },
            toggle(name, force) {
                if (force === undefined) {
                    if (classes.has(name)) classes.delete(name);
                    else classes.add(name);
                } else if (force) classes.add(name);
                else classes.delete(name);
            },
            contains(name) { return classes.has(name); },
        },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return this.attrs[k] ?? null; },
        removeAttribute(k) { delete this.attrs[k]; },
        addEventListener(type, fn) {
            this.listeners[type] = this.listeners[type] || [];
            this.listeners[type].push(fn);
        },
        appendChild(child) {
            child.parentNode = this;
            this.children.push(child);
            return child;
        },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        focus() {},
        get innerHTML() { return _innerHTML; },
        set innerHTML(v) {
            _innerHTML = String(v);
            if (_innerHTML === '') this.children = [];
        },
    };
    return el;
}

const elements = {};
function getEl(id) {
    if (!elements[id]) elements[id] = makeElement('div', id);
    return elements[id];
}

[
    'chat-box', 'user-input', 'send-btn', 'mic-btn', 'usage-toggle-btn',
    'usage-dashboard', 'close-usage-btn', 'drawer-tab-telemetry', 'drawer-tab-tasks',
    'drawer-tab-memory', 'drawer-telemetry-panel', 'drawer-tasks-panel',
    'drawer-memory-panel', 'daily-briefing-btn', 'memory-search-input',
    'memory-category-select', 'memory-add-key', 'memory-add-value',
    'memory-add-btn', 'memory-list', 'memory-panel-count', 'agent-status', 'agent-status-pill'
].forEach(getEl);
elements['drawer-tasks-panel'].classList.add('hidden');
elements['drawer-memory-panel'].classList.add('hidden');
elements['usage-dashboard'].classList.add('hidden');
elements['memory-category-select'].value = 'all';

const storageMap = new Map([['pixie_active_session_id', 'local-stale-session'], ['pixie_voice_enabled', 'false']]);
const fakeStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
};

let serverActiveId = 's24-active-session';
let deletedCalls = [];
const docListeners = {};

const fakeFetch = async (url, options = {}) => {
    const u = String(url);
    if (u.endsWith('/api/sessions/active')) {
        if (options.method === 'PUT') {
            serverActiveId = JSON.parse(options.body).session_id;
            return { ok: true, status: 200, headers: new Headers(), json: async () => ({ status: 'ok', session_id: serverActiveId }) };
        }
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({ session_id: serverActiveId, message_count: 2 }),
        };
    }
    if (u.includes('/sessions/') && u.endsWith('/messages')) {
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => [
                { role: 'user', content: 'Hello from S24' },
                { role: 'assistant', content: 'Synced on Mac.' },
            ],
        };
    }
    if (u.includes('/sessions?')) {
        return { ok: true, status: 200, headers: new Headers(), json: async () => [{ id: serverActiveId, title: 'S24 Session' }] };
    }
    if (u.endsWith('/api/briefing')) {
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({
                generated_at: '2026-12-01T08:00:00',
                spoken_summary: 'Good morning, Sir. You have 1 calendar event.',
                calendar: { status: 'available', count: 1, events: [{ title: 'Design Sync', start_date: '2026-12-01T10:00:00' }] },
                reminders: { status: 'unavailable', count: 0, reminders: [] },
                emails: { status: 'available', count: 0, messages: [] },
                tasks: { status: 'available', queued_count: 0, items: [] },
            }),
        };
    }
    if (u.includes('/api/memory?') || u.endsWith('/api/memory')) {
        if (options.method === 'POST') {
            return { ok: true, status: 201, headers: new Headers(), json: async () => ({ status: 'ok', memory: { id: 'm2', category: 'user_fact', key: 'city', value: 'Chennai' } }) };
        }
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({
                memories: [{ id: 'm1', category: 'user_preference', key: 'drink', value: 'Black coffee' }],
                count: 1,
            }),
        };
    }
    if (u.includes('/api/memory/m1')) {
        deletedCalls.push(u);
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ status: 'forgotten' }) };
    }
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ sessions: [], id: 's1', status: 'ok' }) };
};

const context = {
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    URL,
    URLSearchParams,
    Blob,
    Headers,
    AbortController,
    fetch: fakeFetch,
    localStorage: fakeStorage,
    sessionStorage: fakeStorage,
    navigator: { userAgent: 'Mozilla/5.0' },
    document: {
        readyState: 'complete',
        visibilityState: 'visible',
        body: makeElement('body', 'body'),
        documentElement: { style: { setProperty() {} } },
        getElementById: getEl,
        querySelector: (sel) => getEl(sel),
        querySelectorAll: () => [],
        createElement: (tag) => makeElement(tag),
        addEventListener(type, fn) {
            docListeners[type] = docListeners[type] || [];
            docListeners[type].push(fn);
        },
        removeEventListener() {},
    },
    window: {
        location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
        isSecureContext: false,
        innerHeight: 800,
        addEventListener() {},
        removeEventListener() {},
    },
};
context.window.fetch = fakeFetch;
context.window.localStorage = fakeStorage;
context.window.sessionStorage = fakeStorage;

vm.createContext(context);
vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);

(async () => {
    // 1. initializeSession prefers global server active session over stale localStorage
    const restoredSid = await context.initializeSession();
    assert.equal(restoredSid, 's24-active-session');
    assert.equal(fakeStorage.getItem('pixie_active_session_id'), 's24-active-session');

    // 2. When another device switches active session, visibility resume syncs it cleanly
    serverActiveId = 'mac-new-session';
    const synced = await context.syncActiveSessionOnResume();
    assert.equal(synced, true);
    assert.equal(fakeStorage.getItem('pixie_active_session_id'), 'mac-new-session');

    // 3. Daily Briefing renders monochrome card cleanly in #chat-box
    const chatBefore = elements['chat-box'].children.length;
    await context.runDailyBriefing();
    assert.equal(elements['chat-box'].children.length, chatBefore + 1);
    const briefingCard = elements['chat-box'].children[elements['chat-box'].children.length - 1].children[0];
    assert.ok(briefingCard.classList.contains('daily-briefing-card'));

    // 4. Memory tab renders stored facts & triggers Forget endpoint
    context.setDrawerTab('memory');
    assert.equal(elements['drawer-memory-panel'].classList.contains('hidden'), false);
    assert.equal(elements['drawer-telemetry-panel'].classList.contains('hidden'), true);
    await context.updateMemoryPanel();
    assert.equal(elements['memory-panel-count'].textContent, '1 FACT');
    assert.equal(elements['memory-list'].children.length, 1);
    const memActions = elements['memory-list'].children[0].children[3];
    await memActions.children[1].listeners.click[0](); // Forget button
    assert.ok(deletedCalls.some((u) => u.includes('/api/memory/m1?hard=false')));
    console.log('PHASE5_UI_OK');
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
    assert proc.returncode == 0, f"Node Phase 5 UI test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "PHASE5_UI_OK" in proc.stdout
