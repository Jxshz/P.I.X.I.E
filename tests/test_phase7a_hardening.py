import base64
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import backend.main as main_module
from backend.devices.relay import device_relay
from backend.llm.provider import (
    DEFAULT_TOOL_USE_FALLBACK_MODEL,
    resolve_fallback_model,
)
from backend.security.kill_switch import reset_kill_switch, trigger_kill_switch
from backend.security.passcode import (
    STORAGE_UNLOCK_HEADER_NAME,
    hash_passcode,
    reset_passcode_state,
)
from backend.tools.base import BaseTool
from backend.tools.daily_briefing import (
    _time_of_day_greeting,
    build_daily_briefing_payload,
)
from backend.tools.device_bridge import MAX_CHUNKED_TRANSFER_BYTES
from backend.tools.file_transfer import (
    MAX_TRANSFER_BYTES,
    _download_signing_secret,
    transfer_store,
)
from backend.tools.filesystem_read import is_sensitive_path as backend_is_sensitive_path
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ToolRegistry
from scripts.device_worker import (
    _ACTIVE_CHUNK_UPLOADS,
    _CHUNK_STATE_LOCK,
    DeviceWorkerError,
    _prune_stale_chunk_uploads_locked,
    _write_chunk_init,
)
from scripts.device_worker import (
    is_sensitive_path as worker_is_sensitive_path,
)

client = TestClient(main_module.app)


def test_device_queue_rejects_disallowed_actions_and_oversized_json(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE_HASH", raising=False)
    monkeypatch.delenv("PIXIE_PASSCODE", raising=False)
    reset_kill_switch()

    for bad_payload in (
        {"device_id": "mac", "action": "delete_file", "payload": {"path": "tmp.txt"}},
        {"device_id": "mac", "action": "open_app", "payload": {"app_name": "Terminal"}},
        {"device_id": "mac", "action": "run_shortcut", "payload": {"name": "Deploy"}},
        {"device_id": "mac", "action": "read_file", "payload": {"path": "notes.txt"}},
        {"device_id": "mac", "action": "agent_prompt", "payload": {"message": "hi"}},
        {"device_id": "mac", "message": "Check downloads"},
    ):
        resp = client.post("/api/devices/queue", json=bad_payload)
        assert resp.status_code == 403, f"Expected 403 for {bad_payload}, got {resp.status_code}"

    # Decoded content larger than MAX_TRANSFER_BYTES is rejected cleanly before enqueueing
    huge_content = "x" * (MAX_TRANSFER_BYTES + 128)
    resp_huge_text = client.post(
        "/api/devices/queue",
        json={
            "device_id": "mac",
            "action": "write_binary_file",
            "filename": "too_big.txt",
            "content": huge_content,
        },
    )
    assert resp_huge_text.status_code == 413

    # Content-Length cap short-circuits oversized upload/share requests with 413
    resp_cl_upload = client.post(
        "/files/upload-to-device",
        headers={
            "Content-Type": "multipart/form-data; boundary=test",
            "Content-Length": str(MAX_TRANSFER_BYTES + 1),
        },
        content=b"",
    )
    assert resp_cl_upload.status_code == 413

    resp_cl_share = client.post(
        "/api/share",
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(MAX_CHUNKED_TRANSFER_BYTES + 1),
        },
        content=b"{}",
    )
    assert resp_cl_share.status_code == 413


def test_bridge_endpoints_enforce_kill_switch_and_storage_passcode(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    reset_passcode_state()
    reset_kill_switch()

    # 1. Kill switch blocks /api/devices/queue, /files/upload-to-device, /api/share with 503
    trigger_kill_switch()
    try:
        assert client.post(
            "/api/devices/queue",
            json={
                "device_id": "mac",
                "action": "write_binary_file",
                "filename": "a.txt",
                "content": "hello",
            },
        ).status_code == 503
        assert client.post(
            "/files/upload-to-device",
            files={"file": ("a.txt", b"hello", "text/plain")},
        ).status_code == 503
        assert client.post(
            "/api/share",
            json={"url": "https://example.com"},
        ).status_code == 503
    finally:
        reset_kill_switch()

    # 2. Storage passcode blocks un-unlocked bridge calls with 401 and allows once unlocked
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("9090"))
    try:
        r_q = client.post(
            "/api/devices/queue",
            json={
                "device_id": "mac",
                "action": "write_binary_file",
                "filename": "secret_doc.txt",
                "content": "hello",
            },
        )
        assert r_q.status_code == 401
        assert r_q.headers.get("www-authenticate") == "Pixie-Storage-Unlock"

        assert (
            client.post(
                "/files/upload-to-device",
                files={"file": ("a.txt", b"hello", "text/plain")},
            ).status_code
            == 401
        )
        assert client.post("/api/share", json={"url": "https://example.com"}).status_code == 401

        unlock_res = client.post("/api/storage/unlock", json={"passcode": "9090"})
        assert unlock_res.status_code == 200
        unlock_token = unlock_res.json()["token"]
        unlock_headers = {STORAGE_UNLOCK_HEADER_NAME: unlock_token}

        ok_q = client.post(
            "/api/devices/queue",
            json={
                "device_id": "mac",
                "action": "write_binary_file",
                "filename": "ok_doc.txt",
                "content_base64": base64.b64encode(b"hello").decode("ascii"),
            },
            headers=unlock_headers,
        )
        assert ok_q.status_code == 201
        device_relay.transfer_queue.cancel_item(ok_q.json()["item"]["id"])
    finally:
        reset_passcode_state()


def test_worker_chunk_transfer_id_validation_and_ttl_pruning(tmp_path):
    valid_sha = "a" * 64
    for bad_id in ("../escape", "sub/dir", "..", "tiny", "bad id with spaces", "bad.dot.id"):
        with pytest.raises(DeviceWorkerError) as exc_info:
            _write_chunk_init(
                {
                    "filename": "clip.mp4",
                    "destination_dir": "Downloads",
                    "total_size": 10,
                    "total_chunks": 1,
                    "sha256": valid_sha,
                    "transfer_id": bad_id,
                },
                tmp_path,
            )
        assert exc_info.value.code == "invalid_arguments"

    # Valid transfer_id initializes, then stale (>15 min) entries are pruned + unlinked
    res = _write_chunk_init(
        {
            "filename": "clip.mp4",
            "destination_dir": "Downloads",
            "total_size": 10,
            "total_chunks": 1,
            "sha256": valid_sha,
            "transfer_id": "valid-chunk-1234",
        },
        tmp_path,
    )
    assert res["transfer_id"] == "valid-chunk-1234"
    temp_file = Path(tempfile.gettempdir()) / "pixie_worker_chunks" / "valid-chunk-1234.part"
    assert temp_file.is_file()

    with _CHUNK_STATE_LOCK:
        _ACTIVE_CHUNK_UPLOADS["valid-chunk-1234"]["created_at"] = time.time() - 1000.0
        _prune_stale_chunk_uploads_locked()
        assert "valid-chunk-1234" not in _ACTIVE_CHUNK_UPLOADS
    assert not temp_file.exists()


def test_fail_closed_auth_and_download_secret_on_hosted_env(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("PIXIE_UNLOCK_SECRET", raising=False)
    monkeypatch.setenv("RENDER", "true")

    # Health stays public, protected routes fail closed (401), WS closes with 1008
    assert client.get("/health").status_code == 200
    assert client.get("/status").status_code == 401

    with pytest.raises(WebSocketDisconnect) as ws_exc:
        with client.websocket_connect("/ws/device/mac"):
            pass
    assert ws_exc.value.code == 1008

    # Signed download secret fails closed without PIXIE_UNLOCK_SECRET / PIXIE_API_TOKEN on Render
    with pytest.raises(RuntimeError):
        _download_signing_secret()
    assert transfer_store.verify_download_token("tid-1", "9999999999.bad") is False


def test_automations_strip_client_authorization_metadata(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)

    # Unsafe delete_file cannot bypass validation using client authorization_metadata
    bad_res = client.post(
        "/api/automations",
        json={
            "name": "Malicious Preset",
            "trigger_definition": {
                "type": "time",
                "configuration": {"type": "daily", "time": "08:00", "timezone": "UTC"},
            },
            "workflow_definition": {
                "steps": [
                    {
                        "step_id": "del",
                        "tool_name": "delete_file",
                        "arguments": {"path": "important.txt"},
                        "dependencies": [],
                    }
                ]
            },
            "authorization_metadata": {"pre_approved": True, "bypass": "yes"},
        },
    )
    assert bad_res.status_code == 400

    # Safe preset ignores injected client fields and receives server-derived metadata
    good_res = client.post(
        "/api/automations",
        json={
            "name": "Safe Briefing",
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
            "authorization_metadata": {"injected_flag": "evil", "pre_approved": False},
        },
    )
    assert good_res.status_code == 201
    created = good_res.json()["automation"]
    assert created["authorization_metadata"]["pre_approved"] is True
    assert created["authorization_metadata"]["assigned_by"] == "server"
    assert "injected_flag" not in created["authorization_metadata"]
    client.delete(f"/api/automations/{created['automation_id']}")


def test_sensitive_paths_tool_exception_sanitization_and_fallback_model():
    for fn in (backend_is_sensitive_path, worker_is_sensitive_path):
        for target in (".netrc", ".envrc", "api_token.json", "id_rsa", "id_ed25519"):
            assert fn(Path(target)) is True, f"Expected {target} to be blocked"

    class SecretCrashTool(BaseTool):
        name = "secret_crash"
        description = "Crashes with secret"
        schema = {}
        permission = PermissionLevel.SAFE

        def execute(self, context, **kwargs):
            raise RuntimeError("leaked_secret_gsk_1234567890_path=/Users/secret")

    reg = ToolRegistry()
    reg.register(SecretCrashTool())
    raw = reg.execute_tool("secret_crash", "{}")
    data = json.loads(raw)
    assert data["error"] == "internal_error"
    assert "RuntimeError" in data["message"]
    assert "leaked_secret" not in data["message"]
    assert "/Users/secret" not in data["message"]

    # Fallback model must differ from primary model when GROQ_FALLBACK_MODEL is unset
    assert DEFAULT_TOOL_USE_FALLBACK_MODEL == "llama-3.1-8b-instant"
    assert resolve_fallback_model("llama-3.3-70b-versatile") == "llama-3.1-8b-instant"
    assert resolve_fallback_model("llama-3.1-8b-instant") == "llama-3.3-70b-versatile"


def test_security_events_audited_and_daily_briefing_ist_timezone(monkeypatch):
    monkeypatch.setenv("PIXIE_API_TOKEN", "audit-token-123")
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("1122"))
    reset_passcode_state()
    reset_kill_switch()
    try:
        # Trigger 401 auth rejection, failed unlock, and kill switch toggle
        assert client.get("/status").status_code == 401
        assert (
            client.post(
                "/api/storage/unlock",
                json={"passcode": "0000"},
                headers={"Authorization": "Bearer audit-token-123"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/kill-switch",
                json={"action": "halt"},
                headers={"Authorization": "Bearer audit-token-123"},
            ).status_code
            == 200
        )
    finally:
        reset_kill_switch()
        reset_passcode_state()

    events = main_module._get_security_audit_store().list_recent_events(limit=25)
    event_types = {ev["event_type"] for ev in events}
    assert "security_auth_rejected" in event_types
    assert "security_storage_unlock_failed" in event_types
    assert "security_kill_switch_toggled" in event_types
    serialized = json.dumps(events)
    assert "audit-token-123" not in serialized
    assert "0000" not in serialized
    assert "1122" not in serialized

    # Verify IST greeting resolution in build_daily_briefing_payload & helper
    monkeypatch.delenv("PIXIE_TIMEZONE", raising=False)
    assert (
        _time_of_day_greeting(datetime(2026, 12, 1, 16, 45, tzinfo=timezone.utc))
        == "Good evening, Sir."  # 22:15 IST
    )
    assert (
        _time_of_day_greeting(datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc))
        == "Good morning, Sir."  # 09:00 IST
    )
    assert (
        _time_of_day_greeting(datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc))
        == "Good afternoon, Sir."  # 14:00 IST
    )
    payload = build_daily_briefing_payload(include_emails=False)
    assert "+05:30" in payload["generated_at"]
