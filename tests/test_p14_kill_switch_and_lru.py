import asyncio
import datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.agent.session_manager import SessionManager
from backend.automation.models import (
    AutomationDefinition,
    TriggerDefinition,
    TriggerType,
)
from backend.automation.scheduler import TriggerScheduler
from backend.main import app
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore
from backend.tools import SystemDiagnosticsTool, ToolRegistry
from backend.tools.registry import is_killed, reset_kill_switch, trigger_kill_switch


def test_lru_session_eviction_and_gc_collect(tmp_path, monkeypatch):
    monkeypatch.setenv("PIXIE_MAX_CACHED_SESSIONS", "3")
    mgr = SessionManager(db_path=str(tmp_path / "sessions.db"))
    try:
        assert mgr.max_cached_sessions == 3
        s1 = mgr.create_session(title="S1").session_id
        s2 = mgr.create_session(title="S2").session_id
        s3 = mgr.create_session(title="S3").session_id

        # Touch s1 so s2 becomes the LRU candidate
        assert mgr.get_session(s1) is not None
        assert len(mgr._active_agents) == 3

        with patch("backend.agent.session_manager.gc.collect") as mock_gc:
            s4 = mgr.create_session(title="S4").session_id
            assert mock_gc.called

        assert len(mgr._active_agents) == 3
        assert len(mgr._session_locks) == 3
        assert s2 not in mgr._active_agents
        assert s2 not in mgr._session_locks
        assert s1 in mgr._active_agents
        assert s3 in mgr._active_agents
        assert s4 in mgr._active_agents

        # Evicted session s2 remains persisted in SQLite and reloads transparently
        reloaded = mgr.get_session(s2)
        assert reloaded is not None
        assert len(mgr._active_agents) == 3
    finally:
        mgr.close()


@pytest.mark.asyncio
async def test_lru_eviction_skips_actively_locked_session(tmp_path):
    mgr = SessionManager(db_path=str(tmp_path / "sessions.db"), max_cached_sessions=2)
    try:
        s1 = mgr.create_session(title="Locked S1").session_id
        s2 = mgr.create_session(title="Idle S2").session_id

        lock1 = mgr.get_session_lock(s1)
        async with lock1:
            # Adding s3 must evict idle s2 rather than locked s1
            s3 = mgr.create_session(title="S3").session_id
            assert s1 in mgr._active_agents
            assert s1 in mgr._session_locks
            assert s2 not in mgr._active_agents
            assert s3 in mgr._active_agents
    finally:
        mgr.close()


def test_kill_switch_endpoints_and_tool_blocking(monkeypatch):
    reset_kill_switch()
    with TestClient(app) as tc:
        s0 = tc.get("/status").json()
        assert s0["system_status"] == "ACTIVE"
        assert s0["killed"] is False

        # Trigger via /api/kill-switch
        r_halt = tc.post("/api/kill-switch", json={"action": "halt"})
        assert r_halt.status_code == 200
        assert r_halt.json() == {"system_status": "HALTED", "killed": True}
        assert is_killed() is True

        s1 = tc.get("/status").json()
        assert s1["system_status"] == "HALTED"
        assert s1["killed"] is True

        # Protected by PIXIE_API_TOKEN when set
        monkeypatch.setenv("PIXIE_API_TOKEN", "ks-token-123")
        assert tc.post("/api/kill-switch", json={"action": "reset"}).status_code == 401
        r_reset = tc.post(
            "/api/kill-switch",
            json={"action": "reset"},
            headers={"Authorization": "Bearer ks-token-123"},
        )
        assert r_reset.status_code == 200
        assert r_reset.json() == {"system_status": "ACTIVE", "killed": False}
        assert is_killed() is False


def test_registry_blocks_all_tools_when_killed():
    import json

    registry = ToolRegistry()
    registry.register(SystemDiagnosticsTool())

    assert not is_killed()
    res_ok = json.loads(registry.execute_tool("system_diagnostics", "{}"))
    assert res_ok["status"] == "success"

    trigger_kill_switch()
    try:
        res_halted = json.loads(registry.execute_tool("system_diagnostics", "{}"))
        assert res_halted["status"] == "error"
        assert res_halted["error"] == "kill_switch_active"
    finally:
        reset_kill_switch()

    res_resumed = json.loads(registry.execute_tool("system_diagnostics", "{}"))
    assert res_resumed["status"] == "success"


@pytest.mark.asyncio
async def test_scheduler_pauses_when_killed_and_does_not_leak_without_worker():
    auto_store = AutomationStore(":memory:")
    exec_store = ExecutionStore(":memory:")
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        target = now - datetime.timedelta(minutes=5)
        auto_store.create_automation(
            AutomationDefinition(
                automation_id="auto_ks",
                name="Due Task",
                description="",
                created_at=target.timestamp() - 1,
                updated_at=target.timestamp() - 1,
                trigger_definition=TriggerDefinition(
                    type=TriggerType.TIME,
                    configuration={"type": "exact", "timestamp": target.isoformat()},
                ),
                workflow_definition={"type": "sequential", "steps": []},
                enabled=True,
            )
        )

        # 1. Workerless scheduler (has_worker=False) must NOT accumulate items in queue
        workerless_scheduler = TriggerScheduler(
            auto_store, exec_store, has_worker=False
        )
        await workerless_scheduler.run_once(now.timestamp())
        assert workerless_scheduler.queue.qsize() == 0

        # 2. Scheduler with active queue pauses polling while kill switch is active
        q: asyncio.Queue = asyncio.Queue()
        active_scheduler = TriggerScheduler(auto_store, exec_store, queue=q)

        trigger_kill_switch()
        await active_scheduler.run_once(now.timestamp())
        assert q.qsize() == 0

        # Resumes polling cleanly after reset
        reset_kill_switch()
        await active_scheduler.run_once(now.timestamp())
        assert q.qsize() == 1
    finally:
        reset_kill_switch()
        exec_store.close()
        auto_store.close()
