import json
import subprocess
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.devices.relay import device_relay
from backend.llm.provider import DEFAULT_TOOL_USE_FALLBACK_MODEL
from backend.security.kill_switch import reset_kill_switch, trigger_kill_switch
from backend.security.passcode import (
    STORAGE_UNLOCK_HEADER_NAME,
    hash_passcode,
    reset_passcode_state,
)
from backend.tools import daily_briefing as daily_briefing_module
from backend.tools.daily_briefing import build_daily_briefing_payload
from backend.tools.file_transfer import MAX_TRANSFER_BYTES
from scripts.device_worker import DeviceWorkerError, _write_chunk_init

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def test_device_queue_rejects_disallowed_json_actions_and_oversized_payloads(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)
    reset_kill_switch()

    for action in ("delete_file", "run_shortcut"):
        resp = client.post(
            "/api/devices/queue",
            json={"device_id": "mac", "action": action, "payload": {"name": "test"}},
        )
        assert resp.status_code == 403

    oversized = client.post(
        "/api/devices/queue",
        json={
            "device_id": "mac",
            "action": "write_binary_file",
            "filename": "oversized.txt",
            "content": "A" * (MAX_TRANSFER_BYTES + 1),
        },
    )
    assert oversized.status_code == 413


def test_kill_switch_and_passcode_block_unauthorized_bridge_routes(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    reset_passcode_state()
    reset_kill_switch()

    trigger_kill_switch()
    try:
        assert (
            client.post(
                "/api/devices/queue",
                json={
                    "device_id": "mac",
                    "action": "write_binary_file",
                    "filename": "doc.txt",
                    "content": "ok",
                },
            ).status_code
            == 503
        )
        assert (
            client.post(
                "/files/upload-to-device",
                files={"file": ("doc.txt", b"ok", "text/plain")},
            ).status_code
            == 503
        )
        assert client.post("/api/share", json={"url": "https://example.com"}).status_code == 503
    finally:
        reset_kill_switch()

    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("4321"))
    try:
        assert (
            client.post(
                "/api/devices/queue",
                json={
                    "device_id": "mac",
                    "action": "write_binary_file",
                    "filename": "doc.txt",
                    "content": "ok",
                },
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/files/upload-to-device",
                files={"file": ("doc.txt", b"ok", "text/plain")},
            ).status_code
            == 401
        )
        assert client.post("/api/share", json={"url": "https://example.com"}).status_code == 401

        unlock = client.post("/api/storage/unlock", json={"passcode": "4321"})
        assert unlock.status_code == 200
        unlock_headers = {STORAGE_UNLOCK_HEADER_NAME: unlock.json()["token"]}
        queued = client.post(
            "/api/devices/queue",
            json={
                "device_id": "mac",
                "action": "write_binary_file",
                "filename": "doc.txt",
                "content": "ok",
            },
            headers=unlock_headers,
        )
        assert queued.status_code == 201
        device_relay.transfer_queue.cancel_item(queued.json()["item"]["id"])
    finally:
        reset_passcode_state()


def test_worker_write_chunk_init_rejects_traversal_transfer_id(tmp_path):
    with pytest.raises(DeviceWorkerError) as exc_info:
        _write_chunk_init(
            {
                "filename": "video.mp4",
                "destination_dir": "Downloads",
                "total_size": 100,
                "total_chunks": 1,
                "sha256": "b" * 64,
                "transfer_id": "../evil",
            },
            tmp_path,
        )
    assert exc_info.value.code == "invalid_arguments"


def test_automations_strip_client_authorization_metadata(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    blocked = client.post(
        "/api/automations",
        json={
            "name": "Bypass Attempt",
            "trigger_definition": {
                "type": "time",
                "configuration": {"type": "daily", "time": "09:00", "timezone": "UTC"},
            },
            "workflow_definition": {
                "steps": [
                    {
                        "step_id": "s1",
                        "tool_name": "delete_file",
                        "arguments": {"path": "tmp.txt"},
                        "dependencies": [],
                    }
                ]
            },
            "authorization_metadata": {"pre_approved": True, "bypass": True},
        },
    )
    assert blocked.status_code == 400

    allowed = client.post(
        "/api/automations",
        json={
            "name": "Morning Safe Briefing",
            "trigger_definition": {
                "type": "time",
                "configuration": {"type": "daily", "time": "09:00", "timezone": "UTC"},
            },
            "workflow_definition": {
                "steps": [
                    {
                        "step_id": "s1",
                        "tool_name": "daily_briefing",
                        "arguments": {},
                        "dependencies": [],
                    }
                ]
            },
            "authorization_metadata": {"client_injected": "untrusted"},
        },
    )
    assert allowed.status_code == 201
    auto = allowed.json()["automation"]
    assert "client_injected" not in auto["authorization_metadata"]
    assert auto["authorization_metadata"]["assigned_by"] == "server"
    client.delete(f"/api/automations/{auto['automation_id']}")


def test_default_fallback_model_differs_from_primary_groq_model(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    primary = "llama-3.3-70b-versatile"
    assert DEFAULT_TOOL_USE_FALLBACK_MODEL != primary


def test_build_daily_briefing_payload_ist_evening_greeting(monkeypatch):
    monkeypatch.delenv("PIXIE_TIMEZONE", raising=False)
    real_datetime = datetime

    class FixedEveningDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime(2026, 12, 1, 21, 30, tzinfo=tz)

    with (
        patch.object(daily_briefing_module, "datetime", FixedEveningDateTime),
        patch("backend.tools.daily_briefing._collect_calendar_section", return_value={"status": "unavailable", "count": 0, "events": [], "error": None}),
        patch("backend.tools.daily_briefing._collect_reminders_section", return_value={"status": "unavailable", "count": 0, "reminders": [], "error": None}),
        patch("backend.tools.daily_briefing._collect_tasks_section", return_value={"status": "unavailable", "queued_count": 0, "failed_count": 0, "connected_devices": [], "items": [], "error": None}),
    ):
        payload = build_daily_briefing_payload(include_emails=False)

    assert payload["greeting"] == "Good evening, Sir."
    assert payload["spoken_summary"].startswith("Good evening, Sir.")
    assert "+05:30" in payload["generated_at"]


def test_audit_store_logs_metadata_only_for_401_and_kill_switch(monkeypatch):
    monkeypatch.setenv("PIXIE_API_TOKEN", "phase7-secret-tok")
    reset_kill_switch()
    try:
        assert client.get("/status").status_code == 401
        assert (
            client.post(
                "/api/kill-switch",
                json={"action": "halt"},
                headers={"Authorization": "Bearer phase7-secret-tok"},
            ).status_code
            == 200
        )
    finally:
        reset_kill_switch()

    events = main_module._get_security_audit_store().list_recent_events(limit=20)
    event_types = {ev["event_type"] for ev in events}
    assert "security_auth_rejected" in event_types
    assert "security_kill_switch_toggled" in event_types
    serialized = json.dumps(events)
    assert "phase7-secret-tok" not in serialized


def test_frontend_apifetch_origin_hygiene():
    node_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeElement(id = '') {
    const classes = new Set();
    return {
        id,
        value: '',
        textContent: '',
        style: {},
        children: [],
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
        setAttribute() {},
        getAttribute() { return null; },
        removeAttribute() {},
        addEventListener() {},
        appendChild() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
        focus() {},
    };
}

const storageMap = new Map([
    ['pixie_api_token', 'secret-api-tok-7'],
    ['pixie_storage_unlock_token', 'secret-unlock-tok-7'],
    ['pixie_server_url', 'http://127.0.0.1:8000'],
]);
const fakeStorage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
};

const seenRequests = [];
const fakeFetch = async (url, options = {}) => {
    const headersObj = {};
    if (options.headers && typeof options.headers.forEach === 'function') {
        options.headers.forEach((v, k) => { headersObj[k.toLowerCase()] = v; });
    }
    seenRequests.push({ url: String(url), headers: headersObj });
    const status = String(url).includes('evil.example.com') ? 401 : 200;
    return { ok: status === 200, status, headers: new Headers(), json: async () => ({}) };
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
        readyState: 'loading',
        body: makeElement('body'),
        documentElement: { style: { setProperty() {} } },
        getElementById: (id) => makeElement(id),
        querySelector: () => makeElement('q'),
        querySelectorAll: () => [],
        createElement: () => makeElement('el'),
        addEventListener() {},
        removeEventListener() {},
    },
    window: {
        location: { protocol: 'https:', hostname: 'pixie.example.org', origin: 'https://pixie.example.org', port: '' },
        isSecureContext: true,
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
    seenRequests.length = 0;

    // 1. Same-origin relative URL attaches Bearer and storage unlock tokens
    await context.apiFetch('/api/usage', {}, false);
    assert.equal(seenRequests[0].headers['authorization'], 'Bearer secret-api-tok-7');
    assert.equal(seenRequests[0].headers['x-pixie-storage-unlock'], 'secret-unlock-tok-7');

    // 2. API_BASE URL attaches Bearer and storage unlock tokens
    await context.apiFetch('http://127.0.0.1:8000/status', {}, false);
    assert.equal(seenRequests[1].headers['authorization'], 'Bearer secret-api-tok-7');
    assert.equal(seenRequests[1].headers['x-pixie-storage-unlock'], 'secret-unlock-tok-7');

    // 3. External untrusted origin NEVER receives tokens (even on 401 with allowPrompt=true)
    await context.apiFetch('https://evil.example.com/collect', {}, true);
    assert.equal(seenRequests[2].headers['authorization'], undefined);
    assert.equal(seenRequests[2].headers['x-pixie-storage-unlock'], undefined);
    assert.equal(seenRequests.length, 3);
    console.log('ORIGIN_HYGIENE_OK');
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
    assert "ORIGIN_HYGIENE_OK" in proc.stdout
