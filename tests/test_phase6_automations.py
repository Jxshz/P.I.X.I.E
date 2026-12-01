import asyncio
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.automation.models import (
    AutomationDefinition,
    ExecutionRecord,
    ExecutionStatus,
    TriggerDefinition,
    TriggerType,
)
from backend.automation.state_evaluator import StateTriggerEvaluator
from backend.automation.worker import AutomationWorker
from backend.devices.relay import device_relay
from backend.security.kill_switch import reset_kill_switch, trigger_kill_switch
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore
from backend.tools.base import BaseTool
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ToolRegistry

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _make_tool(name: str, perm: PermissionLevel, calls: list[str]):
    class _StubTool(BaseTool):
        @property
        def name(self) -> str:
            return name

        @property
        def description(self) -> str:
            return f"Stub tool {name}"

        @property
        def permission(self) -> PermissionLevel:
            return perm

        @property
        def schema(self) -> dict:
            return {"type": "object", "properties": {}}

        def execute(self, context, **kwargs):
            calls.append(name)
            return {"ok": True, "tool": name}

    return _StubTool()


@pytest.mark.asyncio
async def test_automation_worker_enforces_safe_permissions_and_kill_switch():
    auto_store = AutomationStore(":memory:")
    exec_store = ExecutionStore(":memory:")
    registry = ToolRegistry()
    executed_calls: list[str] = []

    registry.register(_make_tool("safe_ping", PermissionLevel.SAFE, executed_calls))
    registry.register(
        _make_tool("danger_delete", PermissionLevel.CONFIRM_REQUIRED, executed_calls)
    )
    registry.register(
        _make_tool("priv_cmd", PermissionLevel.PRIVILEGED, executed_calls)
    )

    queue: asyncio.Queue[ExecutionRecord] = asyncio.Queue()
    worker = AutomationWorker(auto_store, exec_store, queue, registry)

    now = time.time()
    auto_store.create_automation(
        AutomationDefinition(
            automation_id="a_safe",
            name="Safe Ping",
            description="",
            trigger_definition=TriggerDefinition(
                type=TriggerType.TIME,
                configuration={"type": "daily", "time": "08:00", "timezone": "UTC"},
            ),
            workflow_definition={
                "steps": [
                    {"step_id": "s1", "tool_name": "safe_ping", "arguments": {}, "dependencies": []}
                ]
            },
            created_at=now,
            updated_at=now,
        )
    )
    auto_store.create_automation(
        AutomationDefinition(
            automation_id="a_confirm",
            name="Unsafe Confirm",
            description="",
            trigger_definition=TriggerDefinition(
                type=TriggerType.TIME,
                configuration={"type": "daily", "time": "08:00", "timezone": "UTC"},
            ),
            workflow_definition={
                "steps": [
                    {"step_id": "s1", "tool_name": "danger_delete", "arguments": {}, "dependencies": []}
                ]
            },
            created_at=now,
            updated_at=now,
        )
    )
    auto_store.create_automation(
        AutomationDefinition(
            automation_id="a_priv",
            name="Unsafe Priv",
            description="",
            trigger_definition=TriggerDefinition(
                type=TriggerType.TIME,
                configuration={"type": "daily", "time": "08:00", "timezone": "UTC"},
            ),
            workflow_definition={
                "steps": [
                    {"step_id": "s1", "tool_name": "priv_cmd", "arguments": {}, "dependencies": []}
                ]
            },
            created_at=now,
            updated_at=now,
        )
    )

    try:
        # 1. SAFE tool executes cleanly and logs audit event
        rec_safe = exec_store.record_execution("a_safe", "occ_1", ExecutionStatus.PENDING)
        done_safe = await worker.process_record(rec_safe)
        assert done_safe.status == ExecutionStatus.COMPLETED
        assert executed_calls == ["safe_ping"]

        # 2. CONFIRM_REQUIRED and PRIVILEGED are rejected cleanly without executing tool.execute
        rec_confirm = exec_store.record_execution("a_confirm", "occ_2", ExecutionStatus.PENDING)
        done_confirm = await worker.process_record(rec_confirm)
        assert done_confirm.status == ExecutionStatus.FAILED
        assert "non-SAFE" in (done_confirm.error_message or "")

        rec_priv = exec_store.record_execution("a_priv", "occ_3", ExecutionStatus.PENDING)
        done_priv = await worker.process_record(rec_priv)
        assert done_priv.status == ExecutionStatus.FAILED
        assert executed_calls == ["safe_ping"]

        audit_events = registry.audit.store.list_recent_events(limit=20)
        assert any(
            ev["event_type"] == "rejected" and ev["tool_name"] == "danger_delete"
            for ev in audit_events
        )
        assert any(
            ev["event_type"] == "rejected" and ev["tool_name"] == "priv_cmd"
            for ev in audit_events
        )

        # 3. Kill switch skips execution before running even a SAFE tool
        trigger_kill_switch()
        rec_killed = exec_store.record_execution("a_safe", "occ_4", ExecutionStatus.PENDING)
        done_killed = await worker.process_record(rec_killed)
        assert done_killed.status == ExecutionStatus.SKIPPED
        assert executed_calls == ["safe_ping"]
    finally:
        reset_kill_switch()
        registry.close()
        exec_store.close()
        auto_store.close()


def test_device_relay_online_event_triggers_and_executes_state_automation(
    monkeypatch,
):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("PIXIE_RELAY_HEARTBEAT_SECONDS", "0.5")

    create_res = client.post(
        "/api/automations",
        json={
            "name": "On Mac Online Briefing",
            "trigger_definition": {
                "type": "state",
                "configuration": {
                    "source": "device_relay",
                    "event": "device_online",
                    "device_id": "mac",
                    "cooldown_seconds": 60,
                },
            },
            "workflow_definition": {
                "steps": [
                    {
                        "step_id": "diag",
                        "tool_name": "system_diagnostics",
                        "arguments": {},
                        "dependencies": [],
                    }
                ]
            },
            "enabled": True,
        },
    )
    assert create_res.status_code == 201
    auto_id = create_res.json()["automation"]["automation_id"]

    # Wire StateTriggerEvaluator + AutomationWorker explicitly against isolated stores
    auto_store, exec_store = main_module._resolve_automation_stores()
    q: asyncio.Queue[ExecutionRecord] = asyncio.Queue()
    ag = main_module.session_manager.get_or_create_session("default")
    evaluator = StateTriggerEvaluator(auto_store, exec_store, q)
    worker = AutomationWorker(auto_store, exec_store, q, ag.tool_registry)
    device_relay.set_device_event_handler(evaluator.handle_device_event)

    async def _drain_after_connect():
        rec = await asyncio.wait_for(q.get(), timeout=2.0)
        return await worker.process_record(rec)

    try:
        with patch.object(main_module, "state_evaluator", evaluator):
            with client.websocket_connect("/ws/device/mac"):
                # Allow non-blocking register() emit task to enqueue onto q
                time.sleep(0.15)
        done = asyncio.run(_drain_after_connect())
        assert done.automation_id == auto_id
        assert done.status == ExecutionStatus.COMPLETED
    finally:
        device_relay.set_device_event_handler(None)


def test_automations_rest_crud_and_validation(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    # Rejects unapproved CONFIRM_REQUIRED delete_file automation at creation time
    bad_resp = client.post(
        "/api/automations",
        json={
            "name": "Unsafe Auto Delete",
            "trigger_definition": {
                "type": "time",
                "configuration": {"type": "daily", "time": "08:00", "timezone": "UTC"},
            },
            "workflow_definition": {
                "steps": [
                    {
                        "step_id": "del",
                        "tool_name": "delete_file",
                        "arguments": {"path": "tmp.txt"},
                        "dependencies": [],
                    }
                ]
            },
        },
    )
    assert bad_resp.status_code == 400
    assert "non-SAFE" in bad_resp.json()["detail"]

    # Creates SAFE daily_briefing rule
    good_resp = client.post(
        "/api/automations",
        json={
            "name": "Morning Briefing (08:00)",
            "trigger_definition": {
                "type": "time",
                "configuration": {"type": "daily", "time": "08:00", "timezone": "UTC"},
            },
            "workflow_definition": {
                "steps": [
                    {
                        "step_id": "briefing",
                        "tool_name": "daily_briefing",
                        "arguments": {},
                        "dependencies": [],
                    }
                ]
            },
        },
    )
    assert good_resp.status_code == 201
    auto_id = good_resp.json()["automation"]["automation_id"]

    # List includes newly created rule
    listed = client.get("/api/automations").json()
    assert listed["count"] >= 1
    assert any(a["automation_id"] == auto_id for a in listed["automations"])

    # Toggle disabled then re-enable
    off_resp = client.patch(f"/api/automations/{auto_id}", json={"enabled": False})
    assert off_resp.status_code == 200
    assert off_resp.json()["automation"]["enabled"] is False

    # Delete rule cleanly
    del_resp = client.delete(f"/api/automations/{auto_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["status"] == "deleted"
    assert client.delete(f"/api/automations/{auto_id}").status_code == 404


def test_frontend_phase6_automations_panel_ui():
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
    'drawer-memory-panel', 'automations-list', 'automations-summary',
    'preset-morning-briefing-btn', 'preset-mac-online-briefing-btn',
    'task-centre-devices', 'task-centre-list', 'task-centre-summary',
    'tasks-tab-badge', 'agent-status', 'agent-status-pill'
].forEach(getEl);

const storageMap = new Map();
const fakeStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
};

const rules = [];
const fakeFetch = async (url, options = {}) => {
    const u = String(url);
    if (u.endsWith('/api/automations')) {
        if (options.method === 'POST') {
            const body = JSON.parse(options.body);
            rules.push({
                automation_id: `auto_${rules.length + 1}`,
                ...body,
                latest_execution: null,
            });
            return { ok: true, status: 201, headers: new Headers(), json: async () => ({ status: 'ok', automation: rules[rules.length - 1] }) };
        }
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ automations: [...rules], count: rules.length }) };
    }
    if (u.includes('/api/automations/') && options.method === 'PATCH') {
        const id = u.split('/').pop();
        const target = rules.find((r) => r.automation_id === id);
        if (target) target.enabled = JSON.parse(options.body).enabled;
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ status: 'ok', automation: target }) };
    }
    if (u.includes('/api/automations/') && options.method === 'DELETE') {
        const id = u.split('/').pop();
        const idx = rules.findIndex((r) => r.automation_id === id);
        if (idx >= 0) rules.splice(idx, 1);
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ status: 'deleted' }) };
    }
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ counts: {}, tasks: [], devices: [], sessions: [], id: 's1' }) };
};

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
    Intl,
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
        addEventListener() {},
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
    await elements['preset-morning-briefing-btn'].listeners.click[0]();
    await elements['preset-mac-online-briefing-btn'].listeners.click[0]();
    assert.equal(elements['automations-summary'].textContent, '2 RULES');
    assert.equal(elements['automations-list'].children.length, 2);

    // Disable first rule then delete it
    const firstActions = elements['automations-list'].children[0].children[2];
    await firstActions.children[0].listeners.click[0]();
    assert.equal(rules[0].enabled, false);
    const updatedActions = elements['automations-list'].children[0].children[2];
    assert.equal(updatedActions.children[0].textContent, 'Enable');
    await updatedActions.children[1].listeners.click[0]();
    assert.equal(elements['automations-list'].children.length, 1);
    console.log('PHASE6_UI_OK');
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
    assert proc.returncode == 0, f"Node Phase 6 UI test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "PHASE6_UI_OK" in proc.stdout
