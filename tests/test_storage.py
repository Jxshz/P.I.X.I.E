import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.storage.usage_store import UsageStore

client = TestClient(app)


@pytest.fixture
def temp_db(tmp_path):
    db_path = tmp_path / "test_usage.db"
    store = UsageStore(str(db_path))
    yield store
    if db_path.exists():
        db_path.unlink()


def test_usage_store_initialization(temp_db):
    conn = temp_db._get_connection()
    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='usage_logs'"
    )
    assert cursor.fetchone() is not None


def test_record_success(temp_db):
    temp_db.record_success("test-model", request_tokens=100, total_tokens=150)
    conn = temp_db._get_connection()
    cursor = conn.execute("SELECT * FROM usage_logs")
    row = cursor.fetchone()
    assert row["model"] == "test-model"
    assert row["request_tokens"] == 100
    assert row["total_tokens"] == 150
    assert row["was_rate_limited"] == 0


def test_record_rate_limit(temp_db):
    temp_db.record_rate_limit("test-model")
    conn = temp_db._get_connection()
    cursor = conn.execute("SELECT * FROM usage_logs")
    row = cursor.fetchone()
    assert row["model"] == "test-model"
    assert row["request_tokens"] is None
    assert row["total_tokens"] == 0
    assert row["was_rate_limited"] == 1


def test_daily_aggregation(temp_db):
    # Record a mix of successes and blocks
    temp_db.record_success("test-model", request_tokens=10, total_tokens=20)
    temp_db.record_success("test-model", request_tokens=5, total_tokens=10)
    temp_db.record_rate_limit("test-model")

    history = temp_db.get_daily_history()
    days = history["days"]
    assert len(days) == 1

    today = datetime.fromtimestamp(time.time()).strftime("%Y-%m-%d")
    assert days[0]["date"] == today
    assert days[0]["requests"] == 2
    assert days[0]["tokens"] == 30
    assert days[0]["rate_limit_blocks"] == 1


def test_history_endpoint(tmp_path):
    from pathlib import Path

    import backend.main as main_module

    # Ensure endpoint reads from isolated tmp_path storage, never backend/storage/*.db
    storage_dir = (
        Path(__file__).resolve().parent.parent / "backend" / "storage"
    ).resolve()
    active_usage_db = Path(main_module.session_manager.usage_store.db_path).resolve()
    assert active_usage_db.parent != storage_dir

    response = client.get("/usage/history")
    assert response.status_code == 200
    data = response.json()
    assert "days" in data
    assert isinstance(data["days"], list)


def test_p15_audit_and_usage_store_wal_concurrency_and_close(tmp_path):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    from backend.storage.audit_store import AuditStore
    from backend.storage.usage_store import UsageStore

    audit_db = tmp_path / "audit_wal.db"
    usage_db = tmp_path / "usage_wal.db"

    audit_store = AuditStore(db_path=str(audit_db))
    usage_store = UsageStore(db_path=str(usage_db))
    try:
        # Both stores must enable WAL journal mode for file-backed SQLite DBs
        assert (
            audit_store._get_connection()
            .execute("PRAGMA journal_mode")
            .fetchone()[0]
            .lower()
            == "wal"
        )
        assert (
            usage_store._get_connection()
            .execute("PRAGMA journal_mode")
            .fetchone()[0]
            .lower()
            == "wal"
        )

        # Concurrent multi-threaded writes must succeed cleanly under thread locks
        def write_audit(idx: int):
            audit_store.log_event(
                "started", tool_name="diag", correlation_id=f"c-{idx}"
            )

        def write_usage(idx: int):
            usage_store.record_success("llama-test", total_tokens=10, request_tokens=5)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write_audit, range(24)))
            list(pool.map(write_usage, range(24)))

        audit_count = (
            sqlite3.connect(str(audit_db))
            .execute("SELECT COUNT(*) FROM audit_events")
            .fetchone()[0]
        )
        assert audit_count == 24
        assert usage_store.get_daily_history(days=1)["days"][0]["requests"] == 24
    finally:
        audit_store.close()
        usage_store.close()

    assert audit_store._conn is None
    assert usage_store._conn is None
