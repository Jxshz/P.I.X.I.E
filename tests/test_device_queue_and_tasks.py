import base64
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

import backend.main as main_module
from backend.devices.relay import DeviceTransferQueue, device_relay
from scripts.device_worker import execute_device_action

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def test_device_transfer_queue_persists_to_sqlite_and_tracks_presence(tmp_path):
    db_file = str(tmp_path / "queue.db")
    q1 = DeviceTransferQueue(db_path=db_file)
    q1.record_last_seen("s23u", 1700000123.5)

    item = q1.enqueue(
        "Galaxy S23 Ultra",
        "write_binary_file",
        {
            "filename": "notes.txt",
            "destination_dir": "Downloads",
            "content_base64": base64.b64encode(b"offline-payload").decode("ascii"),
        },
        kind="file_transfer",
        summary="Transfer notes.txt -> s23u:Downloads",
    )
    assert item["device_id"] == "s23u"
    assert item["status"] == "QUEUED"
    assert "content_base64" not in item["payload"]

    # Re-open SQLite DB in a fresh instance to verify durability
    q2 = DeviceTransferQueue(db_path=db_file)
    loaded = q2.get_item(item["id"], include_payload=True)
    assert loaded is not None
    assert loaded["status"] == "QUEUED"
    assert loaded["device_id"] == "s23u"
    assert q2.get_last_seen("s23u") == 1700000123.5

    q2.update_status(item["id"], "FAILED", error_message="Simulated error")
    assert q2.get_item(item["id"])["status"] == "FAILED"
    retried = q2.retry_item(item["id"])
    assert retried is not None and retried["status"] == "QUEUED"
    cancelled = q2.cancel_item(item["id"])
    assert cancelled is not None and cancelled["status"] == "CANCELLED"


def test_offline_queue_auto_flushes_and_verifies_destination_on_worker_reconnect(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("PIXIE_RELAY_HEARTBEAT_SECONDS", "0.5")
    worker_root = tmp_path / "mac_worker_root"
    worker_root.mkdir()

    # 1. Queue a binary upload via POST /api/devices/queue while Mac is offline
    queue_res = client.post(
        "/api/devices/queue",
        files={"file": ("report.txt", b"hello offline mac", "text/plain")},
        data={"target_device": "mac", "destination_dir": "Downloads"},
    )
    assert queue_res.status_code == 201
    queued_body = queue_res.json()
    assert queued_body["status"] == "QUEUED"
    queued_id = queued_body["item"]["id"]

    status_before = client.get("/api/devices/status")
    assert status_before.status_code == 200
    status_data = status_before.json()
    assert "mac" not in status_data["connected_devices"]
    assert status_data["queued_counts"].get("mac") == 1

    # 2. Simulate Mac device worker connecting via /ws/device/mac; register() triggers auto-flush
    seen_actions: list[str] = []
    with client.websocket_connect("/ws/device/mac") as ws:
        deadline = time.time() + 4.0
        while time.time() < deadline:
            msg = ws.receive_json()
            if msg.get("type") == "ping":
                ws.send_json({"type": "pong", "ts": time.time()})
                continue
            if msg.get("type") == "request":
                action = msg["action"]
                seen_actions.append(action)
                try:
                    result = execute_device_action(
                        action,
                        msg.get("payload") or {},
                        root=worker_root,
                        device_id="mac",
                    )
                    ws.send_json(
                        {
                            "type": "response",
                            "request_id": msg["request_id"],
                            "ok": True,
                            "data": result,
                        }
                    )
                except Exception as exc:
                    ws.send_json(
                        {
                            "type": "response",
                            "request_id": msg["request_id"],
                            "ok": False,
                            "error": getattr(exc, "code", "device_error"),
                            "message": str(exc),
                        }
                    )
                if "get_file_metadata" in seen_actions:
                    # Wait briefly for server loop to mark item DELIVERED
                    time.sleep(0.05)
                    item_now = device_relay.transfer_queue.get_item(queued_id)
                    if item_now and item_now["status"] == "DELIVERED":
                        break

    # Verify both transfer AND destination verification ran, and file exists on worker disk
    assert seen_actions == ["write_binary_file", "get_file_metadata"]
    dest_file = worker_root / "Downloads" / "report.txt"
    assert dest_file.is_file()
    assert dest_file.read_bytes() == b"hello offline mac"

    delivered = device_relay.transfer_queue.get_item(queued_id)
    assert delivered is not None
    assert delivered["status"] == "DELIVERED"
    assert delivered["result"]["verified"] is True

    # Status after disconnect still preserves mac last_seen and empty queue
    status_after = client.get("/api/devices/status").json()
    assert isinstance(status_after["last_seen"].get("mac"), float)
    assert status_after["queued_counts"].get("mac", 0) == 0


def test_offline_queue_marks_failed_if_destination_verification_fails(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("PIXIE_RELAY_HEARTBEAT_SECONDS", "0.5")

    res = client.post(
        "/api/devices/queue",
        json={
            "device_id": "s24",
            "action": "write_binary_file",
            "payload": {
                "filename": "ghost.txt",
                "destination_dir": "Downloads",
                "content_base64": base64.b64encode(b"data").decode("ascii"),
            },
        },
    )
    assert res.status_code == 201
    queued_id = res.json()["item"]["id"]

    with client.websocket_connect("/ws/device/s24") as ws:
        deadline = time.time() + 4.0
        while time.time() < deadline:
            msg = ws.receive_json()
            if msg.get("type") == "ping":
                ws.send_json({"type": "pong", "ts": time.time()})
                continue
            if msg.get("type") == "request":
                if msg["action"] == "write_binary_file":
                    ws.send_json(
                        {
                            "type": "response",
                            "request_id": msg["request_id"],
                            "ok": True,
                            "data": {"relative_path": "Downloads/ghost.txt"},
                        }
                    )
                elif msg["action"] == "get_file_metadata":
                    ws.send_json(
                        {
                            "type": "response",
                            "request_id": msg["request_id"],
                            "ok": False,
                            "error": "not_found",
                            "message": "File missing on destination.",
                        }
                    )
                    time.sleep(0.05)
                    break

    failed_item = device_relay.transfer_queue.get_item(queued_id)
    assert failed_item is not None
    assert failed_item["status"] == "FAILED"
    assert "missing" in (failed_item["error_message"] or "").lower()


def test_tasks_endpoint_aggregates_queue_confirmations_and_supports_retry_cancel(
    monkeypatch,
):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    # Queue one valid write_binary_file item for offline device
    q_resp = client.post(
        "/api/devices/queue",
        json={
            "device_id": "mac",
            "action": "write_binary_file",
            "payload": {
                "filename": "task_check.txt",
                "destination_dir": "Downloads",
                "content_base64": base64.b64encode(b"check downloads").decode("ascii"),
            },
            "summary": "Check downloads on mac",
        },
    )
    assert q_resp.status_code == 201
    q_id = q_resp.json()["item"]["id"]

    # Create a pending confirmation in the default session agent
    ag = main_module.session_manager.get_or_create_session("default")
    from backend.agent.core import PendingConfirmation

    ag.pending_confirmations["conf-task-1"] = PendingConfirmation(
        confirmation_id="conf-task-1",
        tool_call_id="call-task-1",
        tool_name="delete_file",
        arguments_json='{"path": "tmp.txt"}',
        created_at=time.time(),
        expires_at=time.time() + 300.0,
        session_id="default",
    )

    # Mark an extra queue item as FAILED to verify Retry
    failed_q = device_relay.transfer_queue.enqueue(
        "s23u", "push_link", {"url": "https://example.com"}, summary="Push link to S23U"
    )
    device_relay.transfer_queue.update_status(
        failed_q["id"], "FAILED", error_message="Temporary error"
    )

    tasks_res = client.get("/api/tasks")
    assert tasks_res.status_code == 200
    body = tasks_res.json()
    assert body["counts"]["QUEUED_DEVICE"] >= 1
    assert body["counts"]["WAITING_APPROVAL"] >= 1
    assert body["counts"]["FAILED"] >= 1

    by_id = {t["id"]: t for t in body["tasks"]}
    assert by_id[q_id]["status"] == "QUEUED_DEVICE"
    assert by_id[q_id]["can_cancel"] is True
    assert by_id["conf-task-1"]["status"] == "WAITING_APPROVAL"
    assert by_id[failed_q["id"]]["status"] == "FAILED"
    assert by_id[failed_q["id"]]["can_retry"] is True

    # Retry failed queue item via /api/tasks/{id}/retry
    retry_res = client.post(f"/api/tasks/{failed_q['id']}/retry")
    assert retry_res.status_code == 200
    assert retry_res.json()["task"]["status"] == "QUEUED"

    # Cancel queued item via /api/tasks/{id}/cancel
    cancel_res = client.post(f"/api/tasks/{q_id}/cancel")
    assert cancel_res.status_code == 200
    assert cancel_res.json()["task"]["status"] == "CANCELLED"

    # Cancel pending confirmation via /api/tasks/{id}/cancel
    cancel_conf = client.post("/api/tasks/conf-task-1/cancel")
    assert cancel_conf.status_code == 200
    assert "conf-task-1" not in ag.pending_confirmations


def test_frontend_offline_queue_recovery_and_task_centre_ui():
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
        remove() {
            if (this.parentNode && Array.isArray(this.parentNode.children)) {
                this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
            }
            this.parentNode = null;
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

// Pre-populate required drawer/tab elements
[
    'chat-box', 'user-input', 'send-btn', 'mic-btn', 'usage-toggle-btn',
    'usage-dashboard', 'close-usage-btn', 'drawer-tab-telemetry', 'drawer-tab-tasks',
    'drawer-telemetry-panel', 'drawer-tasks-panel', 'tasks-tab-badge',
    'task-centre-devices', 'task-centre-list', 'task-centre-summary', 'refresh-tasks-btn',
    'agent-status', 'agent-status-pill'
].forEach(getEl);
elements['drawer-tasks-panel'].classList.add('hidden');
elements['usage-dashboard'].classList.add('hidden');

const storageMap = new Map();
const fakeStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
};

let statusPollCount = 0;
const retryCalls = [];
const fakeFetch = async (url, options = {}) => {
    const u = String(url);
    if (u.endsWith('/api/devices/queue')) {
        const body = JSON.parse(options.body);
        assert.equal(body.device_id, 'mac');
        return {
            ok: true,
            status: 201,
            headers: new Headers(),
            json: async () => ({
                status: 'QUEUED',
                item: { id: 'dq_test_1', device_id: 'mac', status: 'QUEUED' },
            }),
        };
    }
    if (u.endsWith('/api/devices/status')) {
        statusPollCount += 1;
        const itemStatus = statusPollCount >= 2 ? 'DELIVERED' : 'QUEUED';
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({
                connected_devices: itemStatus === 'DELIVERED' ? ['mac'] : [],
                last_seen: { mac: Math.floor(Date.now() / 1000) - 120 },
                queued_counts: { mac: itemStatus === 'DELIVERED' ? 0 : 1 },
                devices: [
                    { device_id: 'mac', online: itemStatus === 'DELIVERED', last_seen: Math.floor(Date.now() / 1000) - 120, queued_count: itemStatus === 'DELIVERED' ? 0 : 1 },
                    { device_id: 's24', online: true, last_seen: Math.floor(Date.now() / 1000), queued_count: 0 },
                ],
                queue: [{ id: 'dq_test_1', device_id: 'mac', status: itemStatus }],
            }),
        };
    }
    if (u.endsWith('/api/tasks')) {
        return {
            ok: true,
            status: 200,
            headers: new Headers(),
            json: async () => ({
                counts: { RUNNING: 0, WAITING_APPROVAL: 0, QUEUED_DEVICE: 1, COMPLETED: 1, FAILED: 1 },
                tasks: [
                    { id: 'dq_test_1', source: 'device_queue', status: 'QUEUED_DEVICE', title: 'Transfer notes.txt -> mac', detail: 'mac · write_binary_file', can_retry: false, can_cancel: true },
                    { id: 'dq_fail_1', source: 'device_queue', status: 'FAILED', title: 'Sync clipboard -> s23u', detail: 'Timed out', can_retry: true, can_cancel: true },
                ],
            }),
        };
    }
    if (u.includes('/api/tasks/') && u.endsWith('/retry')) {
        retryCalls.push(u);
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ status: 'ok' }) };
    }
    return { ok: true, status: 200, headers: new Headers(), json: async () => ({ sessions: [], id: 's1', status: 'ok' }) };
};

const context = {
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    URL,
    Blob,
    Headers,
    AbortController,
    fetch: fakeFetch,
    localStorage: fakeStorage,
    sessionStorage: fakeStorage,
    navigator: { userAgent: 'Mozilla/5.0' },
    document: {
        readyState: 'complete',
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
    // 1. Offline card renders last_seen + Retry Now + Queue Until Online, and polls QUEUED -> DELIVERED
    const msg = context.appendDeviceOfflineCard(
        { device_id: 'mac', connected_devices: ['s24'], last_seen: Math.floor(Date.now() / 1000) - 180 },
        'List files on Mac Downloads'
    );
    const card = msg.children[0];
    const metaEl = card.children[2];
    const statusEl = card.children[3];
    const buttonsEl = card.children[4];
    assert.ok(metaEl.textContent.includes('Last seen: 3m ago'));
    assert.equal(buttonsEl.children.length, 2);
    assert.equal(buttonsEl.children[0].textContent, 'Retry Now');
    assert.equal(buttonsEl.children[1].textContent, 'Queue Until Online');

    await buttonsEl.children[1].listeners.click[0]();
    assert.ok(statusEl.textContent.includes('QUEUED'));
    // Wait for 2s poll tick to observe DELIVERED transition
    await new Promise((r) => setTimeout(r, 2150));
    assert.ok(statusEl.textContent.includes('QUEUED → DELIVERED'));

    // 2. Task Centre tab toggles panel cleanly and renders devices + tasks with Retry/Cancel
    context.setDrawerTab('tasks');
    assert.equal(elements['drawer-telemetry-panel'].classList.contains('hidden'), true);
    assert.equal(elements['drawer-tasks-panel'].classList.contains('hidden'), false);
    await context.updateTaskCentre();

    assert.equal(elements['tasks-tab-badge'].textContent, '1');
    assert.equal(elements['task-centre-summary'].textContent, '1 ACTIVE');
    assert.equal(elements['task-centre-devices'].children.length, 2);
    assert.equal(elements['task-centre-list'].children.length, 2);

    // Second card is FAILED with Retry button -> clicking calls /api/tasks/dq_fail_1/retry
    const failedCard = elements['task-centre-list'].children[1];
    const actionsRow = failedCard.children[failedCard.children.length - 1];
    assert.equal(actionsRow.children[0].textContent, 'Retry');
    await actionsRow.children[0].listeners.click[0]();
    assert.equal(retryCalls.length, 1);
    assert.ok(retryCalls[0].endsWith('/api/tasks/dq_fail_1/retry'));
    console.log('PHASE34_UI_OK');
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
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "PHASE34_UI_OK" in proc.stdout
