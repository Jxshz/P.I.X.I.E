import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.devices.relay import DeviceOfflineError, DeviceRelayError, device_relay
from backend.llm.provider import LLMProvider, ProviderAPIStatusError
from backend.security.kill_switch import reset_kill_switch
from backend.security.passcode import (
    STORAGE_UNLOCK_HEADER_NAME,
    PasscodeGate,
    _get_signing_secret,
    hash_passcode,
    reset_passcode_state,
)
from backend.storage.audit_store import AuditStore
from backend.storage.usage_store import UsageStore
from backend.tools.calendar_mac import ListEventsTool
from backend.tools.daily_briefing import build_daily_briefing_payload
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.file_transfer import transfer_store
from backend.tools.reminders_mac import ListRemindersTool
from scripts import device_worker

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _mock_completion(content: str | None = None, tool_calls: list | None = None):
    msg = MagicMock()
    msg.content = content
    msg.tool_calls = tool_calls
    choice = MagicMock()
    choice.message = msg
    usage = MagicMock()
    usage.prompt_tokens = 20
    usage.completion_tokens = 10
    usage.total_tokens = 30
    comp = MagicMock()
    comp.choices = [choice]
    comp.usage = usage
    return comp


def _mock_tool_call(call_id: str, name: str, args: dict):
    tc = MagicMock()
    tc.id = call_id
    tc.type = "function"
    tc.function = MagicMock()
    tc.function.name = name
    tc.function.arguments = json.dumps(args)
    return tc


class _FakeEdgeCommunicate:
    def __init__(self, text: str, voice: str, rate: str):
        self.text = text
        self.voice = voice
        self.rate = rate

    async def stream(self):
        yield {"type": "audio", "data": b"ID3FAKE_MP3_BYTES"}


# ---------------------------------------------------------------------------
# Phase 7 Acceptance Checklist: ORB (Items 1 - 5)
# ---------------------------------------------------------------------------


def test_acceptance_01_orb_header_untouched():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert '<header class="app-header top-bar"' in html
    assert '<h1 class="brand-title" data-tauri-drag-region>P.I.X.I.E.</h1>' in html
    assert 'id="kill-switch-btn"' in html
    assert '<span id="kill-switch-label">ACTIVE</span>' in html


def test_acceptance_02_orb_canvas_and_state_machine():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert 'id="plasma-orb-container"' in html
    assert 'id="plasma-orb-canvas"' in html
    assert "function initPlasmaOrb()" in js
    assert "function updatePlasmaOrbState(state)" in js
    for state_name in ("IDLE", "LISTENING", "THINKING", "SPEAKING", "ERROR"):
        assert state_name in js


def test_acceptance_03_orb_dock_and_return_lifecycle():
    js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "function moveLiveOrbToAssistantTurn(turn)" in js
    assert "function returnLiveOrbToCenter()" in js
    assert "function showHeroStage(" in js


def test_acceptance_04_orb_monochrome_palette():
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert "--bg: #000000;" in css
    assert "--text: #ffffff;" in css
    assert "var(--danger)" not in css
    assert "#ef4444" not in css


def test_acceptance_05_orb_kill_switch_status_sync(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    reset_kill_switch()
    try:
        r_active = client.get("/api/status")
        assert r_active.status_code == 200
        assert r_active.json()["system_status"] == "ACTIVE"

        r_halt = client.post("/api/kill-switch", json={"action": "halt"})
        assert r_halt.status_code == 200
        assert client.get("/api/status").json()["system_status"] == "HALTED"

        r_resume = client.post("/api/kill-switch", json={"action": "resume"})
        assert r_resume.status_code == 200
        assert client.get("/api/status").json()["system_status"] == "ACTIVE"
    finally:
        reset_kill_switch()


# ---------------------------------------------------------------------------
# Phase 7 Acceptance Checklist: VOICE (Items 6 - 10)
# ---------------------------------------------------------------------------


def test_acceptance_06_voice_endpoint_spoken_response(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    sid = client.post("/sessions", json={"title": "Voice Check"}).json()["id"]
    ag = main_module.session_manager.get_session(sid)
    ag.client.chat.completions.create = AsyncMock(
        return_value=_mock_completion(content="**Status**: All systems are *nominal*.")
    )
    res = client.post("/voice", json={"message": "Status check", "session_id": sid})
    assert res.status_code == 200
    body = res.json()
    assert "Status" in body["response"]
    assert "*" not in body["spoken_response"]


def test_acceptance_07_voice_tts_catalog_and_persistence(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    voices_res = client.get("/api/tts/voices")
    assert voices_res.status_code == 200
    voices_body = voices_res.json()
    assert len(voices_body["voices"]) >= 4
    chosen = voices_body["voices"][1]["id"]

    set_res = client.post("/api/tts/voices", json={"voice": chosen})
    assert set_res.status_code == 200
    assert set_res.json()["active_voice"] == chosen
    assert client.get("/api/tts/voices").json()["active_voice"] == chosen


def test_acceptance_08_voice_tts_streaming_synthesis(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    fake_mod = SimpleNamespace(Communicate=_FakeEdgeCommunicate)
    monkeypatch.setattr(main_module, "edge_tts", fake_mod)
    res = client.post(
        "/api/tts",
        json={"text": "Good evening, Sir.", "voice": "en-GB-RyanNeural", "rate": 1.1},
    )
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("audio/mpeg")
    assert res.headers["x-pixie-tts-voice"] == "en-GB-RyanNeural"
    assert res.content == b"ID3FAKE_MP3_BYTES"


def test_acceptance_09_voice_tts_rejects_empty_text(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    res = client.post("/api/tts", json={"text": "https://example.com   "})
    assert res.status_code == 400


def test_acceptance_10_voice_and_chat_sliding_window_rate_limit(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("PIXIE_ENDPOINT_RATE_LIMIT_MAX", "2")
    monkeypatch.setenv("PIXIE_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS", "60")
    main_module.reset_endpoint_rate_limiter()

    fake_mod = SimpleNamespace(Communicate=_FakeEdgeCommunicate)
    monkeypatch.setattr(main_module, "edge_tts", fake_mod)

    sid = client.post("/sessions", json={"title": "Rate Limit Check"}).json()["id"]
    ag = main_module.session_manager.get_session(sid)
    ag.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(content="Turn 1"),
            _mock_completion(content="Turn 2"),
            _mock_completion(content="Should not run"),
        ]
    )

    preflight_calls = []
    orig_preflight = ag.governor.preflight

    def tracked_preflight(*args, **kwargs):
        preflight_calls.append(1)
        return orig_preflight(*args, **kwargs)

    monkeypatch.setattr(ag.governor, "preflight", tracked_preflight)

    r1 = client.post(
        "/chat",
        json={"message": "Hello 1", "session_id": sid},
        headers={"X-Forwarded-For": "198.51.100.10"},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/voice",
        json={"message": "Hello 2", "session_id": sid},
        headers={"X-Forwarded-For": "198.51.100.10"},
    )
    assert r2.status_code == 200
    r3 = client.post(
        "/api/tts",
        json={"text": "Hello 3"},
        headers={"X-Forwarded-For": "198.51.100.10"},
    )
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1
    assert len(preflight_calls) == 2

    # Separate client IP is isolated cleanly
    r_other = client.post(
        "/confirm",
        json={"confirmation_id": "missing-id", "approved": False, "session_id": sid},
        headers={"X-Forwarded-For": "198.51.100.11"},
    )
    assert r_other.status_code == 200


# ---------------------------------------------------------------------------
# Phase 7 Acceptance Checklist: DEVICE (Items 11 - 15)
# ---------------------------------------------------------------------------


def test_acceptance_11_device_worker_calendar_and_reminders_actions(tmp_path, monkeypatch):
    monkeypatch.setattr(device_worker.platform, "system", lambda: "Darwin")

    events_out = [{"id": "e1", "title": "Standup", "start": "2026-12-13T09:00:00+05:30"}]
    rems_out = [{"id": "r1", "title": "Ship Phase 7", "priority": "HIGH"}]

    with patch("scripts.device_worker.subprocess.run") as mock_run:
        mock_run.side_effect = [
            SimpleNamespace(returncode=0, stdout=json.dumps(events_out), stderr=""),
            SimpleNamespace(returncode=0, stdout=json.dumps(rems_out), stderr=""),
        ]
        ev_res = device_worker.execute_device_action(
            "list_events", {"days_ahead": 3}, root=tmp_path, device_id="mac"
        )
        rem_res = device_worker.execute_device_action(
            "list_reminders", {}, root=tmp_path, device_id="mac"
        )
    assert ev_res == events_out
    assert rem_res == rems_out
    assert mock_run.call_count == 2

    with pytest.raises(device_worker.DeviceWorkerError) as exc_dev:
        device_worker.execute_device_action(
            "list_events", {"days_ahead": 1}, root=tmp_path, device_id="s24"
        )
    assert exc_dev.value.code == "unsupported_platform"

    with pytest.raises(device_worker.DeviceWorkerError) as exc_days:
        device_worker.execute_device_action(
            "list_events", {"days_ahead": 999}, root=tmp_path, device_id="mac"
        )
    assert exc_days.value.code == "invalid_arguments"


def test_acceptance_12_device_non_macos_calendar_reminders_relay_and_fallback(monkeypatch):
    ctx = ExecutionContext(tool_call_id="tc_cal_relay", is_confirmed=False)
    monkeypatch.setattr("backend.tools.calendar_mac.platform.system", lambda: "Linux")
    monkeypatch.setattr("backend.tools.reminders_mac.platform.system", lambda: "Linux")

    fake_events = [{"id": "ev1", "title": "Remote Mac Event", "start": "2026-12-13T10:00:00+05:30"}]
    fake_rems = [{"id": "rem1", "title": "Remote Mac Reminder", "priority": "HIGH"}]

    def fake_relay(device_id, action, payload, timeout_seconds=30.0):
        assert device_id == "mac"
        if action == "list_events":
            assert payload == {"days_ahead": 2}
            return fake_events
        if action == "list_reminders":
            return fake_rems
        raise AssertionError(f"Unexpected action: {action}")

    # 1. Connected Mac on non-macOS host -> relays cleanly
    with (
        patch.object(device_relay, "get_connection", return_value=object()),
        patch.object(device_relay, "send_request_sync", side_effect=fake_relay),
    ):
        assert ListEventsTool().execute(ctx, days_ahead=2) == fake_events
        assert ListRemindersTool().execute(ctx) == fake_rems

    # 2. Offline Mac on non-macOS host -> graceful fallback (daily_briefing stays 200 / unavailable)
    with (
        patch.object(device_relay, "get_connection", return_value=None),
        patch("backend.tools.calendar_mac.subprocess.run", side_effect=FileNotFoundError("no osascript")),
        patch("backend.tools.reminders_mac.subprocess.run", side_effect=FileNotFoundError("no osascript")),
    ):
        with pytest.raises(ActionExecutionError):
            ListEventsTool().execute(ctx, days_ahead=1)
        with pytest.raises(ActionExecutionError):
            ListRemindersTool().execute(ctx)
        briefing = build_daily_briefing_payload(context=ctx, include_emails=False)
        assert briefing["calendar"]["status"] == "unavailable"
        assert briefing["reminders"]["status"] == "unavailable"

    # 3. Unsupported worker / mid-call disconnect falls back gracefully
    with (
        patch.object(device_relay, "get_connection", return_value=object()),
        patch.object(
            device_relay,
            "send_request_sync",
            side_effect=DeviceRelayError("unsupported_action", "Old worker"),
        ),
        patch("backend.tools.calendar_mac.subprocess.run", side_effect=FileNotFoundError("no osascript")),
        patch("backend.tools.reminders_mac.subprocess.run", side_effect=FileNotFoundError("no osascript")),
    ):
        with pytest.raises(ActionExecutionError):
            ListEventsTool().execute(ctx, days_ahead=1)
        with pytest.raises(ActionExecutionError):
            ListRemindersTool().execute(ctx)

    # Suppress unused import warning while checking DeviceOfflineError compatibility
    assert issubclass(DeviceOfflineError, DeviceRelayError)


def test_acceptance_13_device_transfer_download_token_validation(monkeypatch, tmp_path):
    transfer_store.clear()
    monkeypatch.setenv("PIXIE_TRANSFER_DIR", str(tmp_path / "transfers"))
    monkeypatch.setenv("PIXIE_API_TOKEN", "api-secret-p7")
    monkeypatch.setenv("PIXIE_UNLOCK_SECRET", "unlock-secret-p7")

    rec = transfer_store.store_bytes("report.txt", b"phase7-bytes", "text/plain")
    valid_token = transfer_store.issue_download_token(rec.transfer_id)
    other_token = transfer_store.issue_download_token("other-transfer-id")

    try:
        # Unauthenticated fails 401
        assert client.get(f"/files/transfer/{rec.transfer_id}").status_code == 401
        # Tampered or mismatched transfer token fails 401
        assert (
            client.get(
                f"/files/transfer/{rec.transfer_id}?token=9999999999.bad"
            ).status_code
            == 401
        )
        assert (
            client.get(
                f"/files/transfer/{rec.transfer_id}?token={other_token}"
            ).status_code
            == 401
        )
        # Valid signed token succeeds
        ok_tok = client.get(
            f"/files/transfer/{rec.transfer_id}?token={valid_token}"
        )
        assert ok_tok.status_code == 200
        assert ok_tok.content == b"phase7-bytes"

        # Invalid query token rejected even in local dev mode (PIXIE_API_TOKEN unset)
        monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
        assert (
            client.get(
                f"/files/transfer/{rec.transfer_id}?token=12345.invalid"
            ).status_code
            == 401
        )
    finally:
        transfer_store.clear()


def test_acceptance_14_device_unlock_xff_normalization_and_secret_fallback(monkeypatch):
    # 1. Signing secret hierarchy: PIXIE_UNLOCK_SECRET -> PIXIE_API_TOKEN -> RENDER_SERVICE_ID -> ephemeral
    monkeypatch.delenv("PIXIE_UNLOCK_SECRET", raising=False)
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("RENDER_SERVICE_ID", raising=False)
    ephemeral_secret = _get_signing_secret()

    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-render-123")
    render_secret_a = _get_signing_secret()
    render_secret_b = _get_signing_secret()
    assert render_secret_a == render_secret_b
    assert render_secret_a != ephemeral_secret

    monkeypatch.setenv("PIXIE_API_TOKEN", "api-tok-xyz")
    api_secret = _get_signing_secret()
    assert api_secret != render_secret_a

    monkeypatch.setenv("PIXIE_UNLOCK_SECRET", "explicit-unlock-sec")
    explicit_secret = _get_signing_secret()
    assert explicit_secret == b"explicit-unlock-sec"

    # Tokens survive a restart (new PasscodeGate instance) when RENDER_SERVICE_ID is set
    monkeypatch.delenv("PIXIE_UNLOCK_SECRET", raising=False)
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("PIXIE_PASSCODE_HASH", hash_passcode("5544"))
    gate1 = PasscodeGate()
    tok, _ = gate1.issue_token()
    gate2 = PasscodeGate()
    assert gate2.verify_token(tok) is True

    # 2. /api/storage/unlock uses rightmost valid X-Forwarded-For IP (spoof-resistant)
    reset_passcode_state()
    for i in range(5):
        r_bad = client.post(
            "/api/storage/unlock",
            json={"passcode": "0000"},
            headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.99"},
        )
        assert r_bad.status_code == 401

    # Even with a different spoofed leftmost IP, the same rightmost proxy IP 203.0.113.99 is rate-limited
    r_blocked = client.post(
        "/api/storage/unlock",
        json={"passcode": "5544"},
        headers={"X-Forwarded-For": "192.0.2.77, 203.0.113.99"},
    )
    assert r_blocked.status_code == 429

    # Different rightmost IP succeeds cleanly
    r_other_ip = client.post(
        "/api/storage/unlock",
        json={"passcode": "5544"},
        headers={"X-Forwarded-For": "192.0.2.77, 203.0.113.100"},
    )
    assert r_other_ip.status_code == 200
    assert STORAGE_UNLOCK_HEADER_NAME in r_other_ip.headers


def test_acceptance_15_device_queue_and_status_snapshot(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    queued = client.post(
        "/api/devices/queue",
        json={
            "device_id": "s24",
            "action": "write_binary_file",
            "filename": "note.txt",
            "content": "queued content",
        },
    )
    assert queued.status_code == 201
    item_id = queued.json()["item"]["id"]

    status_res = client.get("/api/devices/status")
    assert status_res.status_code == 200
    body = status_res.json()
    assert any(it["id"] == item_id for it in body["queue"])
    client.post(f"/api/devices/queue/{item_id}/cancel")


# ---------------------------------------------------------------------------
# Phase 7 Acceptance Checklist: AGENT (Items 16 - 20)
# ---------------------------------------------------------------------------


def test_acceptance_16_agent_chat_governor_preflight_and_rollback(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    sid = client.post("/sessions", json={"title": "Agent Core Check"}).json()["id"]
    ag = main_module.session_manager.get_session(sid)
    ag.client.chat.completions.create = AsyncMock(
        return_value=_mock_completion(content="Acknowledged, Sir.")
    )

    ok_res = client.post("/chat", json={"message": "Report status", "session_id": sid})
    assert ok_res.status_code == 200
    assert ok_res.json()["response"] == "Acknowledged, Sir."

    # Force TokenGovernor preflight block -> returns 429 and rolls back user turn cleanly
    history_len_before = len(ag.conversation_history)
    with patch.object(
        ag.governor, "preflight", return_value=(False, "Rate limit test", None)
    ):
        blocked_res = client.post(
            "/chat", json={"message": "Should rollback", "session_id": sid}
        )
    assert blocked_res.status_code == 429
    assert len(ag.conversation_history) == history_len_before


def test_acceptance_17_agent_confirmation_gate_and_confirm_endpoint(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    sid = client.post("/sessions", json={"title": "Confirm Gate Check"}).json()["id"]
    ag = main_module.session_manager.get_session(sid)
    ag.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc_del_1", "delete_file", {"path": "tmp_acceptance.txt"}
                    )
                ]
            ),
            _mock_completion(content="Cancelled cleanly."),
        ]
    )

    r1 = client.post("/chat", json={"message": "Delete temp file", "session_id": sid})
    assert r1.status_code == 200
    action_req = r1.json()["action_required"]
    assert action_req["tool_name"] == "delete_file"

    r2 = client.post(
        "/confirm",
        json={
            "confirmation_id": action_req["confirmation_id"],
            "approved": False,
            "session_id": sid,
        },
    )
    assert r2.status_code == 200
    assert "cancel" in r2.json()["response"].lower()


def test_acceptance_18_agent_upstream_api_errors_telemetry(monkeypatch, tmp_path):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")

    usage_store = UsageStore(db_path=str(tmp_path / "usage_err.db"))
    try:
        provider = LLMProvider(
            usage_store=usage_store,
            model="llama-3.3-70b-versatile",
            max_retries=0,
            retry_base_delay=0.0,
        )
        # 1. 429 error must NOT increment api_errors
        fake_429 = ProviderAPIStatusError(429, "Too many requests", provider="groq")
        fake_500 = ProviderAPIStatusError(500, "Upstream 500", provider="groq")
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(side_effect=[fake_429, fake_500])
                )
            )
        )
        with pytest.raises(ProviderAPIStatusError):
            asyncio.run(
                provider.achat_completion(
                    messages=[{"role": "user", "content": "hi"}],
                    client=fake_client,
                )
            )

        routing = provider.get_routing_status()
        assert routing["api_errors"] == 1
        assert usage_store.get_api_error_count() == 1
        day = usage_store.get_daily_history(days=1)["days"][0]
        assert day["api_errors"] == 1
        assert day["rate_limit_blocks"] == 0
    finally:
        usage_store.close()

    # Verify /api/status and /api/usage include api_errors cleanly
    main_module.session_manager.usage_store.record_api_error("gemma-4-31b-it")
    status_payload = client.get("/api/status").json()
    usage_payload = client.get("/api/usage").json()
    assert status_payload["api_errors"] >= 1
    assert usage_payload["api_errors"] >= 1
    assert "tokens_used_today" in status_payload
    assert "governor_status" in status_payload


def test_acceptance_19_agent_audit_store_connect_sqlite_and_api_audit(monkeypatch, tmp_path):
    called_paths = []
    from backend.storage import db_adapter

    orig_connect = db_adapter.connect_sqlite

    def spy_connect(db_path, **kwargs):
        called_paths.append(db_path)
        return orig_connect(db_path, **kwargs)

    with patch("backend.storage.audit_store.connect_sqlite", side_effect=spy_connect):
        store = AuditStore(db_path=str(tmp_path / "audit_parity.db"))
        store.log_event(
            event_type="security_test_event",
            tool_name="http:GET:/api/audit",
            execution_status="allowed",
        )
        recent = store.list_recent_events(limit=5)
        store.close()

    assert called_paths and called_paths[0].endswith("audit_parity.db")
    assert len(recent) == 1
    assert recent[0]["event_type"] == "security_test_event"

    # Protected GET /api/audit requires Bearer when PIXIE_API_TOKEN is set
    monkeypatch.setenv("PIXIE_API_TOKEN", "audit-api-secret")
    assert client.get("/api/audit").status_code == 401

    auth_headers = {"Authorization": "Bearer audit-api-secret"}
    res = client.get("/api/audit?limit=10", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert "events" in body and "count" in body
    assert "audit-api-secret" not in json.dumps(body)


def test_acceptance_20_agent_memory_and_automation_isolation(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    mem_res = client.post(
        "/api/memory",
        json={"category": "user_fact", "key": "editor", "value": "Neovim"},
    )
    assert mem_res.status_code == 201
    mem_id = mem_res.json()["memory"]["id"]
    assert client.patch(f"/api/memory/{mem_id}", json={"value": "Cursor"}).status_code == 200
    assert client.delete(f"/api/memory/{mem_id}").status_code == 200

    auto_res = client.post(
        "/api/automations",
        json={
            "name": "Briefing Check",
            "description": "Safe daily briefing",
            "trigger_definition": {
                "type": "time",
                "configuration": {"type": "daily", "time": "08:30", "timezone": "UTC"},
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
        },
    )
    assert auto_res.status_code == 201
    auto_id = auto_res.json()["automation"]["automation_id"]
    assert auto_res.json()["automation"]["authorization_metadata"]["pre_approved"] is True
    assert client.delete(f"/api/automations/{auto_id}").status_code == 200


# ---------------------------------------------------------------------------
# Phase 7 Acceptance Checklist: INTERFACE (Items 21 - 25)
# ---------------------------------------------------------------------------


def test_acceptance_21_interface_cors_never_pairs_wildcard_with_credentials(monkeypatch):
    monkeypatch.setenv("PIXIE_ALLOWED_ORIGINS", "*")
    origins = main_module._get_allowed_origins()
    assert "*" not in origins
    assert "http://localhost:8000" in origins
    assert "https://tauri.localhost" in origins

    monkeypatch.setenv("PIXIE_ALLOWED_ORIGINS", "*, https://app.pixie.example/")
    mixed = main_module._get_allowed_origins()
    assert "*" not in mixed
    assert "https://app.pixie.example" in mixed


def test_acceptance_22_interface_payload_max_length_bounds(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    assert client.post("/chat", json={"message": "x" * 16001}).status_code == 422
    assert (
        client.post(
            "/api/memory",
            json={"category": "user_fact", "key": "k" * 129, "value": "ok"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/memory",
            json={"category": "user_fact", "key": "ok", "value": "v" * 4097},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/memory",
            json={"category": "c" * 65, "key": "ok", "value": "ok"},
        ).status_code
        == 422
    )
    assert client.patch("/api/memory/mem-1", json={"value": "v" * 4097}).status_code == 422
    assert client.patch("/api/memory/mem-1", json={"category": "c" * 65}).status_code == 422
    assert (
        client.post(
            "/api/automations",
            json={
                "name": "n" * 121,
                "description": "ok",
                "trigger_definition": {},
                "workflow_definition": {},
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/automations",
            json={
                "name": "Valid Name",
                "description": "d" * 1001,
                "trigger_definition": {},
                "workflow_definition": {},
            },
        ).status_code
        == 422
    )


def test_acceptance_23_interface_health_public_and_api_fail_closed(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    monkeypatch.setenv("RENDER", "true")
    assert client.get("/health").status_code == 200
    assert client.get("/status").status_code == 401
    assert client.get("/api/audit").status_code == 401
    assert client.get("/api/usage").status_code == 401


def test_acceptance_24_interface_session_lifecycle_and_active_pointer(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    created = client.post("/sessions", json={"title": "Interface Continuity"})
    assert created.status_code == 201
    sid = created.json()["id"]

    put_active = client.put("/api/sessions/active", json={"session_id": sid})
    assert put_active.status_code == 200
    assert client.get("/api/sessions/active").json()["session_id"] == sid

    listed = client.get("/sessions").json()
    assert any(s["id"] == sid for s in listed)

    assert client.delete(f"/sessions/{sid}").status_code == 200


def test_acceptance_25_interface_briefing_and_frontend_syntax(monkeypatch):
    monkeypatch.delenv("PIXIE_API_TOKEN", raising=False)
    with (
        patch("backend.tools.daily_briefing._collect_calendar_section", return_value={"status": "unavailable", "count": 0, "events": [], "error": "offline"}),
        patch("backend.tools.daily_briefing._collect_reminders_section", return_value={"status": "unavailable", "count": 0, "reminders": [], "error": "offline"}),
        patch("backend.tools.daily_briefing._collect_emails_section", return_value={"status": "unavailable", "count": 0, "messages": [], "error": "unconfigured"}),
    ):
        res = client.get("/api/briefing")
    assert res.status_code == 200
    body = res.json()
    assert "spoken_summary" in body
    assert body["tasks"]["status"] == "available"

    proc = subprocess.run(
        ["node", "--check", "frontend/app.js"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
