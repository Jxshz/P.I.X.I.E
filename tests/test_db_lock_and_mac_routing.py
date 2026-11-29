import json
import sqlite3
import threading
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module
from backend.agent.capability_router import CapabilityRouter
from backend.agent.core import _summarize_storage_target
from backend.agent.personality import SYSTEM_PROMPT
from backend.devices.relay import (
    device_relay,
    normalize_device_id,
    normalize_storage_device_id,
)
from backend.storage import db_adapter
from backend.tools.execution import ExecutionContext
from backend.tools.filesystem_read import (
    ListDirectoryTool,
    ReadFileTool,
    SearchFilesTool,
)
from backend.tools.registry import ToolRegistry
from scripts import device_worker

client = TestClient(main_module.app)


def _start_worker(device_id: str, worker_root):
    stop_event = threading.Event()
    ready_event = threading.Event()

    def _runner():
        with client.websocket_connect(f"/ws/device/{device_id}") as ws:
            ready_event.set()
            while not stop_event.is_set():
                try:
                    msg = ws.receive_json()
                except Exception:
                    break
                reply = device_worker.handle_relay_message(msg, root=worker_root)
                if reply is not None:
                    ws.send_json(reply)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    assert ready_event.wait(timeout=5.0)
    return stop_event, thread


def test_db_lock_is_rlock_and_connect_sets_pragmas_under_lock(tmp_path, monkeypatch):
    # Re-entrant RLock check: same thread acquires twice without deadlock
    assert type(db_adapter._DB_LOCK) is type(threading.RLock())
    with db_adapter._DB_LOCK:
        with db_adapter._DB_LOCK:
            pass

    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    local_conn = db_adapter.connect_sqlite(str(tmp_path / "pragmas.db"))
    try:
        assert local_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert local_conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert local_conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        local_conn.close()


def test_libsql_shared_singleton_nonblocking_sync_and_retry(tmp_path, monkeypatch):
    db_adapter.reset_sync_state()
    backing = sqlite3.connect(":memory:", check_same_thread=False)
    recorded_sql: list[str] = []
    connect_lock_states: list[bool] = []
    sync_lock_states: list[bool] = []
    connect_attempts = {"n": 0}
    sync_attempts = {"n": 0}
    checkpoint_attempts = {"n": 0}
    sleeps: list[float] = []

    def _is_db_lock_held_by_other_thread() -> bool:
        holder: list[bool] = []

        def _probe():
            acquired = db_adapter._DB_LOCK.acquire(blocking=False)
            if acquired:
                db_adapter._DB_LOCK.release()
            holder.append(not acquired)

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=1.0)
        return holder[0]

    class FakeLibSQLConn:
        def execute(self, sql, params=()):
            recorded_sql.append(sql)
            if sql.strip().upper().startswith("PRAGMA WAL_CHECKPOINT"):
                checkpoint_attempts["n"] += 1
                if checkpoint_attempts["n"] < 3:
                    raise sqlite3.OperationalError("database is locked")
            return backing.execute(sql, params) if params else backing.execute(sql)

        def commit(self):
            backing.commit()

        def rollback(self):
            backing.rollback()

        def sync(self):
            # Slow network sync MUST NOT hold _DB_LOCK
            sync_lock_states.append(_is_db_lock_held_by_other_thread())
            sync_attempts["n"] += 1
            if sync_attempts["n"] < 5:
                raise ValueError("database is locked")

        def close(self):
            backing.close()

    def _fake_connect(*args, **kwargs):
        connect_lock_states.append(_is_db_lock_held_by_other_thread())
        connect_attempts["n"] += 1
        if connect_attempts["n"] < 5:
            raise ValueError("database is locked")
        return FakeLibSQLConn()

    def _fake_sleep(sec: float) -> None:
        # Must NOT hold _DB_LOCK while backing off
        assert _is_db_lock_held_by_other_thread() is False
        sleeps.append(sec)

    fake_libsql = MagicMock()
    fake_libsql.connect.side_effect = _fake_connect
    monkeypatch.setattr(db_adapter, "libsql", fake_libsql)
    monkeypatch.setattr(db_adapter.time, "sleep", _fake_sleep)
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://pixie-lock.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "turso-token")

    db_file = str(tmp_path / "locked.db")
    conn1 = db_adapter.connect_sqlite(db_file)
    conn2 = db_adapter.connect_sqlite(db_file)
    try:
        # Process-wide singleton reused: libsql.connect called only once (5 retry attempts for that 1 open)
        assert conn1 is conn2
        assert fake_libsql.connect.call_count == 5
        assert connect_attempts["n"] == 5
        assert sync_attempts["n"] == 5
        assert sleeps[:4] == [0.25, 0.5, 0.75, 1.0]
        assert sleeps[4:8] == [0.25, 0.5, 0.75, 1.0]
        assert "PRAGMA busy_timeout = 5000" in recorded_sql
        assert "PRAGMA foreign_keys = ON" in recorded_sql
        assert all(connect_lock_states)
        assert sync_lock_states and all(not held for held in sync_lock_states)

        # WAL checkpoint retries cleanly on locked errors
        sleeps.clear()
        conn1.execute("PRAGMA wal_checkpoint(PASSIVE)")
        assert checkpoint_attempts["n"] == 3
        assert sleeps == [0.25, 0.5]
    finally:
        conn2.close()
        conn1.close()
        db_adapter.reset_sync_state()


def test_session_create_empty_body_auto_rename_and_fast_delete(tmp_path):
    from unittest.mock import AsyncMock, patch

    from backend.agent.session_manager import SessionManager
    from backend.storage.session_store import SessionStore

    store = SessionStore(str(tmp_path / "api_sessions.db"))
    mgr = SessionManager(session_store=store)
    try:
        with patch("backend.main.session_manager", mgr):
            with TestClient(main_module.app) as api_client:
                # 1. Empty JSON {}, no body, raw empty bytes with application/json, and partial fields all succeed (201)
                r_no_body = api_client.post("/sessions")
                assert r_no_body.status_code == 201
                assert r_no_body.json()["title"] == "New Chat"

                r_empty_json = api_client.post("/sessions", json={})
                assert r_empty_json.status_code == 201
                assert r_empty_json.json()["title"] == "New Chat"

                r_empty_bytes = api_client.post(
                    "/sessions",
                    content=b"",
                    headers={"Content-Type": "application/json"},
                )
                assert r_empty_bytes.status_code == 201

                r_device = api_client.post("/sessions", json={"device_id": "mac"})
                assert r_device.status_code == 201
                sid = r_device.json()["id"]

                # 2. First user message auto-renames session title & returns it in /chat response
                agent = mgr.get_session(sid)
                agent.governor.tpm_limit = 1000000
                comp1 = MagicMock()
                comp1.choices = [
                    MagicMock(
                        message=MagicMock(content="Checked your Mac!", tool_calls=None)
                    )
                ]
                comp1.usage = None
                comp2 = MagicMock()
                comp2.choices = [
                    MagicMock(
                        message=MagicMock(content="Follow-up ok.", tool_calls=None)
                    )
                ]
                comp2.usage = None
                agent.client.chat.completions.create = AsyncMock(
                    side_effect=[comp1, comp2]
                )

                chat1 = api_client.post(
                    "/chat",
                    json={
                        "message": "Check Downloads folder on my MacBook Air",
                        "session_id": sid,
                    },
                )
                assert chat1.status_code == 200
                body1 = chat1.json()
                expected_title = "Check Downloads folder on my MacBook Air"
                assert body1["session_id"] == sid
                assert body1["session_title"] == expected_title
                assert body1["title"] == expected_title
                assert store.get_session(sid)["title"] == expected_title

                # Second turn preserves the auto-generated title
                chat2 = api_client.post(
                    "/chat",
                    json={"message": "Thanks!", "session_id": sid},
                )
                assert chat2.status_code == 200
                assert chat2.json()["session_title"] == expected_title

                # 3. DELETE /sessions/{id} removes session & messages and returns 200 OK
                del_res = api_client.delete(f"/sessions/{sid}")
                assert del_res.status_code == 200
                assert del_res.json()["status"] == "deleted"
                assert store.get_session(sid) is None
                assert store.get_messages(sid) == []
    finally:
        mgr.close()


def test_db_lock_raises_after_five_failed_attempts(tmp_path, monkeypatch):
    sleeps: list[float] = []
    attempts = {"n": 0}

    def _always_locked(*args, **kwargs):
        attempts["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db_adapter.sqlite3, "connect", _always_locked)
    monkeypatch.setattr(db_adapter.time, "sleep", sleeps.append)
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        db_adapter.connect_sqlite(str(tmp_path / "exhausted.db"))

    assert attempts["n"] == 5
    assert sleeps == [0.25, 0.5, 0.75, 1.0]


def test_mac_device_id_normalization_and_no_hostname_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr("socket.gethostname", lambda: "srv-c987654xyz.local")

    for variant in (
        "mac",
        "MacBook",
        "macbook air",
        "MacBook Air",
        "my mac",
        "My Mac",
        "laptop",
        "",
        "   ",
        None,
        "srv-c987654xyz",
        "srv-abc123",
    ):
        assert normalize_storage_device_id(variant) == "mac"

    assert normalize_storage_device_id("Galaxy S24") == "s24"
    assert normalize_storage_device_id("s23u") == "s23u"
    assert normalize_device_id("my mac") == "mac"

    # Challenge target summary defaults to 'mac' and never leaks srv-...
    summary, device, path_summary = _summarize_storage_target(
        "search_files", json.dumps({"path": "Desktop", "query": "notes"})
    )
    assert device == "mac"
    assert path_summary == "Desktop"
    assert "srv-" not in summary
    assert summary.startswith("mac ")

    summary2, device2, _ = _summarize_storage_target(
        "read_file", json.dumps({"path": "a.txt", "device_id": "MacBook Air"})
    )
    assert device2 == "mac"
    assert "srv-" not in summary2

    # End-to-end tool routing via ToolRegistry for device_id & target_device variants
    mac_root = tmp_path / "mac_docs"
    mac_root.mkdir()
    (mac_root / "roadmap.txt").write_text("Mac Mini & Air sync OK", encoding="utf-8")

    registry = ToolRegistry()
    registry.require_confirmation = False
    registry.register(SearchFilesTool())
    registry.register(ListDirectoryTool())
    registry.register(ReadFileTool())

    stop_ev, thread = _start_worker("mac", mac_root)
    try:
        # 1. device_id variants ("macbook air", "my mac", "laptop", "", None, srv-...)
        for dev_key, dev_val in (
            ("device_id", "macbook air"),
            ("device_id", "my mac"),
            ("device_id", "laptop"),
            ("device_id", None),
            ("device_id", ""),
            ("target_device", "srv-render123"),
        ):
            res_search = json.loads(
                registry.execute_tool(
                    "search_files",
                    json.dumps({"path": "", "query": "roadmap", dev_key: dev_val}),
                )
            )
            assert res_search["status"] == "success"
            assert res_search["data"]["results"] == ["roadmap.txt"]

        # 2. Omitted target_device / device_id auto-routes to connected 'mac' worker
        res_list = json.loads(
            registry.execute_tool("list_directory", json.dumps({"path": ""}))
        )
        assert res_list["status"] == "success"
        assert res_list["data"]["total_count"] == 1
        assert res_list["data"]["truncated"] is False
        assert [entry["name"] for entry in res_list["data"]["entries"]] == [
            "roadmap.txt"
        ]

        # 3. Direct execute() with device_id="MacBook" also routes to 'mac'
        read_res = ReadFileTool().execute(
            ExecutionContext(tool_call_id="direct-1", is_confirmed=True),
            path="roadmap.txt",
            device_id="MacBook",
        )
        assert read_res == "Mac Mini & Air sync OK"
    finally:
        stop_ev.set()
        device_relay.reset()
        thread.join(timeout=2.0)


def test_system_prompt_device_rule_capability_router_and_health_get_head(monkeypatch):
    assert 'device_id="mac"' in SYSTEM_PROMPT
    assert "MacBook" in SYSTEM_PROMPT
    assert "laptop" in SYSTEM_PROMPT

    router = CapabilityRouter()
    caps = router.route(
        [{"role": "user", "content": "Search my MacBook Air for project notes"}]
    )
    assert "filesystem" in caps

    # Health route supports GET and HEAD (including when PIXIE_API_TOKEN is enforced)
    monkeypatch.setenv("PIXIE_API_TOKEN", "health-secret-token")
    get_res = client.get("/health")
    assert get_res.status_code == 200
    assert get_res.json() == {"status": "ok"}

    head_res = client.head("/health")
    assert head_res.status_code == 200
