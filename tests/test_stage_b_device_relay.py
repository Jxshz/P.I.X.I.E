import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import backend.main as main_module
from backend.devices.relay import device_relay, normalize_device_id
from backend.storage import db_adapter
from backend.storage.memory_store import MemoryStore
from backend.storage.session_store import SessionStore
from backend.storage.usage_store import UsageStore
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.filesystem_read import (
    GetFileMetadataTool,
    ListDirectoryTool,
    ReadFileTool,
    SearchFilesTool,
)
from backend.tools.filesystem_write import (
    CreateDirectoryTool,
    DeleteFileTool,
    MoveFileTool,
    WriteFileTool,
)
from scripts import device_worker

ROOT = Path(__file__).resolve().parent.parent
client = TestClient(main_module.app)


def _mock_completion(content=None, tool_calls=None):
    comp = MagicMock()
    choice = MagicMock()
    msg = MagicMock()
    msg.content = content
    msg.tool_calls = tool_calls
    choice.message = msg
    comp.choices = [choice]
    comp.usage = None
    return comp


def _mock_tool_call(tc_id: str, name: str, arguments: dict):
    tc = MagicMock()
    tc.id = tc_id
    tc.function = MagicMock()
    tc.function.name = name
    tc.function.arguments = json.dumps(arguments)
    return tc


def _start_worker_socket_thread(
    device_id: str, worker_root: Path, headers: dict[str, str] | None = None
):
    stop_event = threading.Event()
    ready_event = threading.Event()
    errors: list[Exception] = []

    def _runner():
        try:
            with client.websocket_connect(
                f"/ws/device/{device_id}", headers=headers or {}
            ) as ws:
                ready_event.set()
                while not stop_event.is_set():
                    try:
                        msg = ws.receive_json()
                    except Exception:
                        break
                    reply = device_worker.handle_relay_message(msg, root=worker_root)
                    if reply is not None:
                        ws.send_json(reply)
        except Exception as exc:
            errors.append(exc)
            ready_event.set()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    assert ready_event.wait(timeout=5.0)
    return stop_event, thread, errors


def test_db_adapter_local_sqlite_fallback_and_turso_embedded_replica(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    assert db_adapter.is_turso_enabled() is False

    local_db = tmp_path / "local.db"
    conn = db_adapter.connect_sqlite(str(local_db))
    assert isinstance(conn, sqlite3.Connection)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    conn.close()

    # In-memory DB always stays local even if Turso env vars are set
    fake_libsql = MagicMock()
    monkeypatch.setattr(db_adapter, "libsql", fake_libsql)
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://pixie-test.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "turso-secret-token")
    assert db_adapter.is_turso_enabled() is True

    mem_conn = db_adapter.connect_sqlite(":memory:")
    assert isinstance(mem_conn, sqlite3.Connection)
    fake_libsql.connect.assert_not_called()
    mem_conn.close()

    # File-backed DB connects to embedded Turso replica with sync_interval=30 and wraps rows
    sync_calls = {"count": 0}
    backing = sqlite3.connect(":memory:", check_same_thread=False)

    class MockLibSQLConn:
        def execute(self, sql, params=()):
            return backing.execute(sql, params) if params else backing.execute(sql)

        def commit(self):
            backing.commit()

        def rollback(self):
            backing.rollback()

        def sync(self):
            sync_calls["count"] += 1

        def close(self):
            backing.close()

    fake_libsql.connect.return_value = MockLibSQLConn()
    turso_db = tmp_path / "replica.db"
    sess_store = SessionStore(str(turso_db))
    mem_store = MemoryStore(str(tmp_path / "mem_replica.db"))
    usage_store = UsageStore(str(tmp_path / "usage_replica.db"))

    assert fake_libsql.connect.called
    assert any(
        call.kwargs.get("sync_interval") == 30
        for call in fake_libsql.connect.call_args_list
    )
    assert sync_calls["count"] >= 3

    created = sess_store.create_session("Cloud Session")
    assert sess_store.get_session(created["id"])["title"] == "Cloud Session"
    sess_store.close()
    mem_store.close()
    usage_store.close()


def test_websocket_auth_rejection_and_status_connected_devices(monkeypatch):
    monkeypatch.setenv("PIXIE_API_TOKEN", "ws-secret-token")

    # Missing token rejected with close code 4401
    with pytest.raises(WebSocketDisconnect) as exc_missing:
        with client.websocket_connect("/ws/device/mac"):
            pass
    assert exc_missing.value.code == 4401

    # Wrong token rejected with close code 4401
    with pytest.raises(WebSocketDisconnect) as exc_bad:
        with client.websocket_connect(
            "/ws/device/s24?token=wrong-token",
            headers={"Authorization": "Bearer wrong-token"},
        ):
            pass
    assert exc_bad.value.code == 4401

    # Valid Bearer header and query token connect and appear normalized in GET /status
    with client.websocket_connect(
        "/ws/device/MacBook",
        headers={"Authorization": "Bearer ws-secret-token"},
    ) as ws_mac:
        with client.websocket_connect(
            "/ws/device/Galaxy%20S24?token=ws-secret-token"
        ) as ws_s24:
            ws_mac.send_json({"type": "ping"})
            pong = ws_mac.receive_json()
            assert pong["type"] == "pong"

            status = client.get(
                "/status",
                headers={"Authorization": "Bearer ws-secret-token"},
            ).json()
            assert status["connected_devices"] == ["mac", "s24"]
            assert "ws-secret-token" not in json.dumps(status)

            # Query ws_s24 ping as well
            ws_s24.send_json({"type": "heartbeat"})

    # After disconnect, connected_devices is empty again
    status_after = client.get(
        "/status",
        headers={"Authorization": "Bearer ws-secret-token"},
    ).json()
    assert status_after["connected_devices"] == []


def test_cross_device_offline_and_end_to_end_filesystem_routing(monkeypatch, tmp_path):
    ctx = ExecutionContext(tool_call_id="tc-relay", is_confirmed=True)
    read_tool = ReadFileTool()
    list_tool = ListDirectoryTool()
    meta_tool = GetFileMetadataTool()
    search_tool = SearchFilesTool()
    write_tool = WriteFileTool()
    mkdir_tool = CreateDirectoryTool()
    move_tool = MoveFileTool()
    delete_tool = DeleteFileTool()

    # All 8 filesystem tools expose target_device in schema and require storage passcode
    for tool in (
        read_tool,
        list_tool,
        meta_tool,
        search_tool,
        write_tool,
        mkdir_tool,
        move_tool,
        delete_tool,
    ):
        assert tool.requires_storage_passcode is True
        assert "target_device" in tool.schema["properties"]

    # Offline target returns clear actionable error
    with pytest.raises(ActionExecutionError) as exc_off:
        read_tool.execute(ctx, path="notes.txt", target_device="s24")
    assert exc_off.value.code == "device_offline"
    assert "s24" in exc_off.value.message
    assert "offline" in exc_off.value.message.lower()

    # Start live Galaxy S24 device worker over WebSocket
    s24_root = tmp_path / "s24_storage"
    s24_root.mkdir()
    (s24_root / "hello.txt").write_text("Hello from Galaxy S24", encoding="utf-8")
    (s24_root / ".env").write_text("SECRET=1", encoding="utf-8")

    # Local server root is completely separate from s24_root
    local_root = tmp_path / "server_local"
    local_root.mkdir()
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(local_root))

    stop_ev, thread, errors = _start_worker_socket_thread("s24", s24_root)
    try:
        # Read / List / Metadata / Search / Write / Mkdir / Move / Delete via relay
        assert (
            read_tool.execute(ctx, path="hello.txt", target_device="Galaxy S24")
            == "Hello from Galaxy S24"
        )
        listing = list_tool.execute(ctx, path="", target_device="s24")
        assert listing["total_count"] == 1
        assert listing["truncated"] is False
        assert [e["name"] for e in listing["entries"]] == ["hello.txt"]

        meta = meta_tool.execute(ctx, path="hello.txt", target_device="s24")
        assert meta["size"] == len("Hello from Galaxy S24")

        found = search_tool.execute(
            ctx, path="", query=r"hello\.txt", target_device="s24"
        )
        assert found["results"] == ["hello.txt"]

        mkdir_tool.execute(ctx, path="sub", target_device="s24")
        write_tool.execute(
            ctx, path="sub/note.txt", content="Remote write ok", target_device="s24"
        )
        assert (s24_root / "sub" / "note.txt").read_text(
            encoding="utf-8"
        ) == "Remote write ok"

        move_tool.execute(
            ctx, source="sub/note.txt", destination="sub/moved.txt", target_device="s24"
        )
        assert (s24_root / "sub" / "moved.txt").exists()

        delete_tool.execute(ctx, path="sub/moved.txt", target_device="s24")
        assert not (s24_root / "sub" / "moved.txt").exists()

        # Sensitive file blocklist enforced before and on worker
        for blocked in (".env", "../escape.txt", ".gmail_token.json", ".git/config"):
            with pytest.raises(ActionExecutionError) as exc_sec:
                read_tool.execute(ctx, path=blocked, target_device="s24")
            assert exc_sec.value.code == "permission_denied"
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)

    assert errors == []


def test_relay_timeout_enforcement(tmp_path):
    old_timeout = device_relay.timeout_seconds
    device_relay.timeout_seconds = 0.25
    try:
        with client.websocket_connect("/ws/device/s23u"):
            # Worker intentionally never sends a response
            with pytest.raises(ActionExecutionError) as exc_to:
                ReadFileTool().execute(
                    ExecutionContext(tool_call_id="tc-to", is_confirmed=True),
                    path="doc.txt",
                    target_device="s23u",
                )
            assert exc_to.value.code == "timeout"
            assert "s23u" in exc_to.value.message
    finally:
        device_relay.timeout_seconds = old_timeout
        device_relay.reset()


def test_cross_device_file_request_requires_storage_passcode(monkeypatch, tmp_path):
    monkeypatch.setenv("PIXIE_PASSCODE", "relay-pin-55")
    s23u_root = tmp_path / "s23u_root"
    s23u_root.mkdir()
    (s23u_root / "field_notes.txt").write_text("S23 Ultra notes", encoding="utf-8")

    sid = client.post("/sessions", json={"title": "Cross-Device Passcode"}).json()["id"]
    target_agent = main_module.session_manager.get_session(sid)
    target_agent.governor.tpm_limit = 1000000
    target_agent.client.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_completion(
                tool_calls=[
                    _mock_tool_call(
                        "tc-s23u",
                        "read_file",
                        {"path": "field_notes.txt", "target_device": "s23u"},
                    )
                ]
            ),
            _mock_completion(content="S23 Ultra file says: S23 Ultra notes."),
        ]
    )

    stop_ev, thread, _ = _start_worker_socket_thread("s23u", s23u_root)
    try:
        # 1. Without X-Pixie-Storage-Unlock -> returns PASSCODE_REQUIRED mentioning s23u & path
        r1 = client.post(
            "/chat",
            json={
                "message": "Read field_notes.txt from my S23 Ultra",
                "session_id": sid,
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["action_required"] == "PASSCODE_REQUIRED"
        assert "s23u" in d1["target_summary"]
        assert "field_notes.txt" in d1["target_summary"]

        # 2. Unlocking resumes execution through S23 Ultra relay worker
        u1 = client.post(
            "/api/storage/unlock",
            json={
                "passcode": "relay-pin-55",
                "challenge_id": d1["challenge_id"],
                "session_id": sid,
            },
        )
        assert u1.status_code == 200
        u1_body = u1.json()
        assert u1_body["unlocked"] is True
        assert "S23 Ultra notes" in u1_body["response"]
        assert u1.headers.get("X-Pixie-Storage-Unlock")
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)


def test_device_worker_sandbox_and_installer_script(monkeypatch, tmp_path):
    assert normalize_device_id("Galaxy S23 Ultra") == "s23u"
    assert normalize_device_id("MacBook") == "mac"
    assert (
        device_worker.build_ws_url("https://pixie.example.com", "s24")
        == "wss://pixie.example.com/ws/device/s24"
    )
    assert (
        device_worker.build_ws_url("http://100.64.0.1:8000", "mac")
        == "ws://100.64.0.1:8000/ws/device/mac"
    )

    # Worker sandbox blocks sensitive files and traversal
    root = tmp_path / "worker_root"
    root.mkdir()
    for sens in (".env", ".gmail_token.json", "usage.db", ".git/HEAD", ".ssh/id_rsa"):
        with pytest.raises(device_worker.DeviceWorkerError) as exc:
            device_worker.resolve_and_validate_path(sens, root=root)
        assert exc.value.code == "permission_denied"

    # Keep device_worker free of heavy backend imports
    worker_src = (ROOT / "scripts" / "device_worker.py").read_text(encoding="utf-8")
    assert "import backend" not in worker_src
    assert "from backend" not in worker_src
    assert "/storage/emulated/0" in worker_src

    # Verify installer script permissions, syntax, and Termux output
    install_sh = ROOT / "scripts" / "install_device_worker.sh"
    assert install_sh.is_file()
    assert os.access(install_sh, os.X_OK)
    assert subprocess.run(["bash", "-n", str(install_sh)], check=False).returncode == 0
    termux_out = subprocess.run(
        ["bash", str(install_sh), "--termux"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert termux_out.returncode == 0
    assert "termux-setup-storage" in termux_out.stdout
    assert "PIXIE_CLOUD_URL" in termux_out.stdout
