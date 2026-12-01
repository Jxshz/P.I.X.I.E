import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from backend import main as main_module
from backend.agent.core import AgentCore
from backend.tools.calendar_planning import ProposeCalendarActionPlanTool
from backend.tools.execution import ExecutionContext

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def test_dashboard_loading_placeholders_in_html():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    usage_section = html.split('id="usage-dashboard"', 1)[1].split("</section>", 1)[0]
    assert 'data-telemetry-state="LOADING"' in html
    assert "is-loading" in usage_section or 'class="usage-dashboard hidden is-loading"' in html
    assert ">UNKNOWN<" not in usage_section
    assert ">0 / 0<" not in usage_section
    assert ">0 B<" not in usage_section
    assert 'id="usage-last-updated"' in usage_section


def test_calendar_preview_tool_and_confirmation_metadata(monkeypatch):
    monkeypatch.setattr(
        "backend.tools.calendar_planning._call_groq_json",
        lambda prompt, content: {
            "plan_id": "plan-cal-1",
            "intent_summary": "Book team sync",
            "rationale": "Free afternoon window",
            "status": "valid",
            "ambiguity_warning": None,
            "steps": [
                {
                    "step_id": "step1",
                    "tool_name": "create_event",
                    "arguments": {
                        "title": "Architecture Review",
                        "start_iso": "2026-12-05T14:30:00+05:30",
                        "end_iso": "2026-12-05T15:30:00+05:30",
                        "location": "Studio B",
                    },
                }
            ],
        },
    )
    planner = ProposeCalendarActionPlanTool()
    result = planner.execute(
        ExecutionContext(tool_call_id="tc-plan", is_confirmed=False),
        intent="Schedule Architecture Review at 2:30 PM",
        events_json="[]",
        reminders_json="[]",
    )
    preview = result.get("calendar_preview")
    assert isinstance(preview, dict)
    assert preview["title"] == "Architecture Review"
    assert preview["date"] == "Sat, Dec 05, 2026"
    assert preview["start_time"] == "2:30 PM"
    assert preview["duration"] == "1h"
    assert preview["location"] == "Studio B"
    assert preview["status"] == "VALID"

    # Confirmation action formatting for create_event attaches calendar_preview
    agent = AgentCore(enable_memory=False)
    try:
        pending, _ = agent._queue_pending_confirmation(
            tool_call_id="tc-cal-confirm",
            tool_name="create_event",
            arguments_json=json.dumps(
                {
                    "title": "Design Sync",
                    "start_iso": "2026-12-06T10:00:00+05:30",
                    "end_iso": "2026-12-06T10:45:00+05:30",
                    "location": "Zoom",
                }
            ),
        )
        _, _, action_required = agent._format_confirmation_action(pending)
        assert action_required["tool_name"] == "create_event"
        assert action_required["calendar_preview"]["title"] == "Design Sync"
        assert action_required["calendar_preview"]["duration"] == "45 min"
        assert action_required["calendar_preview"]["location"] == "Zoom"
        assert action_required["calendar_preview"]["status"] == "PENDING_CONFIRMATION"
    finally:
        agent.close()


def test_offline_device_metadata_collection_and_upload_503(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    agent = AgentCore(enable_memory=False)
    try:
        agent._collect_device_offline_from_tool_result(
            json.dumps(
                {
                    "status": "error",
                    "error": "device_offline",
                    "message": "Device 'mac' is currently offline. Start its device worker (scripts/device_worker.py) and retry.",
                }
            )
        )
        offline_meta = agent.pop_turn_device_offline()
        assert offline_meta is not None
        assert offline_meta["device_id"] == "mac"
        assert isinstance(offline_meta["connected_devices"], list)
        assert agent.pop_turn_device_offline() is None
    finally:
        agent.close()

    # /files/upload-to-device returns structured device_offline alongside 503 detail
    fake_device_relay = MagicMock()
    fake_device_relay.list_connected_devices.return_value = ["s24"]

    async def _raise_offline(*args, **kwargs):
        from backend.devices.relay import DeviceOfflineError

        raise DeviceOfflineError("mac")

    fake_device_relay.send_request = _raise_offline
    monkeypatch.setattr(main_module, "device_relay", fake_device_relay)

    resp = client.post(
        "/files/upload-to-device",
        files={"file": ("notes.txt", b"hello", "text/plain")},
        data={"target_device": "mac", "destination_dir": "Downloads"},
    )
    assert resp.status_code == 503
    body = resp.json()
    assert "Device 'mac' is currently offline" in body["detail"]
    assert body["device_offline"]["device_id"] == "mac"
    assert body["device_offline"]["connected_devices"] == ["s24"]


def test_frontend_batch2_dashboard_offline_calendar_and_mobile_scroll():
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
            focused: false,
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
            insertBefore(child, ref) {
                if (!child) return child;
                if (child.parentNode && Array.isArray(child.parentNode.children)) {
                    child.parentNode.children = child.parentNode.children.filter(c => c !== child);
                }
                child.parentNode = this;
                const idx = this.children.indexOf(ref);
                if (idx >= 0) this.children.splice(idx, 0, child);
                else this.children.push(child);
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
            querySelector(sel) {
                const cls = sel.startsWith('.') ? sel.slice(1) : null;
                const idMatch = sel.startsWith('#') ? sel.slice(1) : null;
                for (const c of this.children) {
                    if (cls && c.classList.contains(cls)) return c;
                    if (idMatch && c.id === idMatch) return c;
                    const found = c.querySelector ? c.querySelector(sel) : null;
                    if (found) return found;
                }
                return null;
            },
            querySelectorAll() { return []; },
            addEventListener(type, cb) {
                if (!this.listeners[type]) this.listeners[type] = [];
                this.listeners[type].push(cb);
            },
            removeEventListener() {},
            focus() { this.focused = true; },
            getContext() { return null; },
            getBoundingClientRect() { return { width: 220, height: 220, left: 0, top: 0 }; },
        };
        Object.defineProperty(el, 'innerHTML', {
            get() { return _innerHTML; },
            set(val) {
                _innerHTML = String(val);
                if (_innerHTML === '') el.children = [];
            },
        });
        return el;
    }

    const els = {};
    function reg(id, tag = 'div') {
        if (!els[id]) els[id] = makeElement(tag, id);
        return els[id];
    }
    [
        'chat-box', 'hero-stage', 'hero-brand-lockup', 'hero-greeting', 'initial-greeting',
        'agent-status', 'agent-status-pill', 'plasma-orb-container', 'plasma-orb-canvas',
        'user-input', 'send-btn', 'mic-btn', 'new-message-pill', 'usage-toggle-btn',
        'usage-dashboard', 'governor-status-badge', 'usage-last-updated', 'tokens-today',
        'usage-progress-fill', 'tokens-percent', 'tok-today', 'req-today', 'active-model',
        'fallback-model', 'storage-footprint', 'req-min', 'tok-min', 'rem-req-min',
        'rem-tok-min', 'rem-req-day', 'rem-tok-day', 'protection-blocks', 'history-list',
    ].forEach(id => reg(id));
    els['usage-dashboard'].classList.add('hidden', 'is-loading');
    els['new-message-pill'].classList.add('hidden');
    els['hero-stage'].appendChild(els['plasma-orb-container']);
    els['hero-stage'].appendChild(els['hero-brand-lockup']);
    els['hero-stage'].appendChild(els['agent-status-pill']);
    els['hero-stage'].appendChild(els['hero-greeting']);

    const docEl = makeElement('html');
    let usageShouldFail = false;
    let chatCalls = 0;
    const vvListeners = {};
    const fakeStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: fn => fn(),
        Headers,
        AbortController,
        fetch: async (url) => {
            const u = String(url);
            if (u.endsWith('/api/usage') || u.endsWith('/status')) {
                if (usageShouldFail) {
                    return { ok: false, status: 503, headers: new Headers(), json: async () => ({}) };
                }
                return {
                    ok: true,
                    status: 200,
                    headers: new Headers(),
                    json: async () => ({
                        tokens_used_today: 1200,
                        daily_token_limit: 100000,
                        remaining_tokens: 98800,
                        active_model: 'llama-3.3-70b-versatile',
                        fallback_model: 'llama-3.1-8b-instant',
                        requests_today: 5,
                        governor_status: 'OPTIMAL',
                        storage_footprint: '64.0 KB',
                        sessions_count: 1,
                        requests_minute: 1,
                        rpm_limit: 30,
                        tokens_minute: 200,
                        tpm_limit: 8000,
                        days: [],
                    }),
                };
            }
            if (u.endsWith('/chat')) {
                chatCalls += 1;
                return {
                    ok: true,
                    status: 200,
                    headers: new Headers(),
                    json: async () => ({
                        session_id: 'sess-1',
                        response: chatCalls === 1
                            ? "Device 'mac' is currently offline. Start its device worker and retry."
                            : 'Mac connected and file listed.',
                        device_offline: chatCalls === 1
                            ? { device_id: 'mac', connected_devices: ['s24'], message: "Device 'mac' is currently offline." }
                            : null,
                    }),
                };
            }
            if (u.includes('/sessions/')) {
                return { ok: true, status: 200, headers: new Headers(), json: async () => ({ id: 'sess-1', title: 'Chat' }) };
            }
            return { ok: true, status: 200, headers: new Headers(), json: async () => ([]) };
        },
        localStorage: fakeStorage,
        sessionStorage: fakeStorage,
        navigator: { userAgent: 'Mozilla/5.0' },
        document: {
            readyState: 'complete',
            documentElement: docEl,
            body: makeElement('body'),
            getElementById: id => reg(id),
            createElement: tag => makeElement(tag),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener: () => {},
            removeEventListener: () => {},
        },
        window: {
            innerHeight: 720,
            matchMedia: (q) => ({ matches: q === '(pointer: coarse)' }),
            visualViewport: {
                height: 610,
                addEventListener: (t, cb) => { (vvListeners[t] ||= []).push(cb); },
            },
            location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
            localStorage: fakeStorage,
            sessionStorage: fakeStorage,
            addEventListener: () => {},
            removeEventListener: () => {},
        },
    };

    vm.createContext(context);
    vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);
    vm.runInContext('VOICE_CONFIG.enabled = false; currentSessionId = "sess-1";', context);

    (async () => {
        // 1. Initial --app-height synced immediately and on visualViewport scroll
        assert.equal(docEl.style['--app-height'], '610px');
        context.window.visualViewport.height = 420;
        for (const cb of vvListeners.scroll || []) cb();
        assert.equal(docEl.style['--app-height'], '420px');

        // 2. Dashboard LOADING -> AVAILABLE -> UNAVAILABLE transitions
        usageShouldFail = true;
        els['usage-toggle-btn'].listeners.click[0]();
        assert.equal(els['usage-dashboard'].dataset.telemetryState, 'LOADING');
        await new Promise(r => setTimeout(r, 20));
        assert.equal(els['usage-dashboard'].dataset.telemetryState, 'UNAVAILABLE');
        assert.equal(els['governor-status-badge'].textContent, 'UNAVAILABLE');

        usageShouldFail = false;
        await context.fetchTokenTelemetry();
        assert.equal(els['usage-dashboard'].dataset.telemetryState, 'AVAILABLE');
        assert.equal(els['governor-status-badge'].textContent, 'OPTIMAL');
        assert.equal(els['active-model'].textContent, 'LLAMA-3.3-70B-VERSATILE');
        assert.ok(els['usage-last-updated'].textContent.startsWith('UPDATED '));

        // 3. Offline device recovery card + Retry Now + coarse-pointer focus guard
        els['user-input'].focused = false;
        els['user-input'].value = 'List files on my Mac';
        await context.sendMessage(false);
        assert.equal(els['user-input'].focused, false, 'Coarse-pointer mobile must not auto-focus composer after send');
        const offlineCard = els['chat-box'].querySelector('.device-offline-card');
        assert.ok(offlineCard, 'Expected .device-offline-card on device_offline response');
        const retryNowBtn = offlineCard.querySelector('.device-retry-btn');
        assert.ok(retryNowBtn, 'Expected Retry Now button');
        await retryNowBtn.listeners.click[0]();
        assert.equal(chatCalls, 2);
        assert.equal(els['chat-box'].querySelector('.device-offline-card'), null);

        // 4. Calendar preview card replaces raw <pre> JSON
        context.handleAssistantResponsePayload({
            response: 'Confirm event creation.',
            action_required: {
                confirmation_id: 'conf-cal-1',
                tool_name: 'create_event',
                arguments: { title: 'Team Sync', start_iso: '2026-12-08T11:00:00+05:30', end_iso: '2026-12-08T12:00:00+05:30', location: 'Room 1' },
                calendar_preview: {
                    title: 'Team Sync',
                    date: 'Tue, Dec 08, 2026',
                    start_time: '11:00 AM',
                    duration: '1h',
                    location: 'Room 1',
                    status: 'PENDING_CONFIRMATION',
                },
            },
        });
        const calTable = els['chat-box'].querySelector('.calendar-preview-table');
        assert.ok(calTable, 'Expected structured .calendar-preview-table');
        const confirmCard = els['chat-box'].querySelector('.confirmation-card');
        assert.equal(confirmCard.querySelector('pre'), null, 'Calendar confirmation should not render raw JSON pre');

        // 5. Scrolled-up chat shows #new-message-pill instead of forcing scrollTop
        els['chat-box'].scrollHeight = 1000;
        els['chat-box'].clientHeight = 400;
        els['chat-box'].scrollTop = 100;
        context.scrollChatToBottom(false);
        assert.equal(els['chat-box'].scrollTop, 100);
        assert.equal(els['new-message-pill'].classList.contains('hidden'), false);
        els['new-message-pill'].listeners.click[0]();
        assert.equal(els['chat-box'].scrollTop, 1000);
        assert.equal(els['new-message-pill'].classList.contains('hidden'), true);
    })().catch(err => {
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
    assert proc.returncode == 0, f"Batch 2 Node test failed:\n{proc.stderr}\n{proc.stdout}"
