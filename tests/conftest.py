import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

STORAGE_DIR = (Path(__file__).resolve().parent.parent / "backend" / "storage").resolve()

_SESSION_TEMP_DIR: tempfile.TemporaryDirectory | None = None
_ACTIVE_ISOLATED_DB_DIR: Path | None = None

_ORIG_STORE_INITS: dict[type, object] = {}


def _is_memory_path(db_path: str | None) -> bool:
    return bool(db_path and (db_path == ":memory:" or "mode=memory" in db_path))


def _resolve_isolated_db_path(db_path: str | None, default_name: str) -> str:
    iso_dir = _ACTIVE_ISOLATED_DB_DIR
    if iso_dir is None:
        return db_path if db_path is not None else str(STORAGE_DIR / default_name)

    if db_path is None:
        return str(iso_dir / default_name)

    if _is_memory_path(db_path):
        return db_path

    try:
        resolved = Path(db_path).resolve()
        if resolved.parent == STORAGE_DIR:
            return str(iso_dir / resolved.name)
    except OSError:
        pass
    return db_path


def _install_store_isolation():
    import backend.memory  # noqa: F401  # Avoid circular import when loading memory_store directly
    from backend.storage.audit_store import AuditStore
    from backend.storage.automation_store import AutomationStore
    from backend.storage.execution_store import ExecutionStore
    from backend.storage.memory_audit_store import MemoryAuditStore
    from backend.storage.memory_store import MemoryStore
    from backend.storage.session_store import SessionStore
    from backend.storage.usage_store import UsageStore

    store_specs = [
        (UsageStore, "usage.db", False),
        (SessionStore, "sessions.db", False),
        (AuditStore, "audit.db", False),
        (MemoryStore, "memory.db", False),
        (MemoryAuditStore, "memory_audit.db", True),
        (AutomationStore, "automations.db", False),
        (ExecutionStore, "automation_executions.db", False),
    ]

    for cls, default_name, has_memory_default in store_specs:
        if cls in _ORIG_STORE_INITS:
            continue
        orig_init = cls.__init__
        _ORIG_STORE_INITS[cls] = orig_init

        def _make_wrapped(orig, fname, mem_default):
            def _wrapped_init(self, db_path=None, *args, **kwargs):
                if mem_default and db_path is None:
                    target = ":memory:"
                else:
                    target = _resolve_isolated_db_path(db_path, fname)
                return orig(self, *args, db_path=target, **kwargs)

            return _wrapped_init

        cls.__init__ = _make_wrapped(orig_init, default_name, has_memory_default)


def pytest_configure(config):
    """Ensure even collection-time imports (e.g. backend.main) never touch live DBs."""
    global _SESSION_TEMP_DIR, _ACTIVE_ISOLATED_DB_DIR
    _SESSION_TEMP_DIR = tempfile.TemporaryDirectory(prefix="pixie_pytest_iso_")
    _ACTIVE_ISOLATED_DB_DIR = Path(_SESSION_TEMP_DIR.name)
    _install_store_isolation()


def pytest_unconfigure(config):
    global _SESSION_TEMP_DIR, _ACTIVE_ISOLATED_DB_DIR
    if "backend.main" in sys.modules:
        main_mod = sys.modules["backend.main"]
        sm = getattr(main_mod, "session_manager", None)
        if sm and hasattr(sm, "close"):
            try:
                sm.close()
            except Exception:
                pass
    for cls, orig_init in _ORIG_STORE_INITS.items():
        cls.__init__ = orig_init
    _ORIG_STORE_INITS.clear()
    _ACTIVE_ISOLATED_DB_DIR = None
    if _SESSION_TEMP_DIR is not None:
        _SESSION_TEMP_DIR.cleanup()
        _SESSION_TEMP_DIR = None


@pytest.fixture(autouse=True)
def isolate_databases_and_session_manager(tmp_path):
    """
    Isolates all default SQLite stores into tmp_path and resets SessionManager
    singletons between tests so no test ever mutates backend/storage/*.db.
    """
    global _ACTIVE_ISOLATED_DB_DIR
    prev_dir = _ACTIVE_ISOLATED_DB_DIR
    iso_dir = tmp_path / "isolated_storage"
    iso_dir.mkdir(parents=True, exist_ok=True)
    _ACTIVE_ISOLATED_DB_DIR = iso_dir

    created_sm = None
    main_mod = sys.modules.get("backend.main")
    if main_mod is not None:
        from backend.agent.session_manager import SessionManager

        old_sm = getattr(main_mod, "session_manager", None)
        if old_sm and hasattr(old_sm, "close"):
            try:
                old_sm.close()
            except Exception:
                pass
        created_sm = SessionManager(db_path=str(iso_dir / "sessions.db"))
        main_mod.session_manager = created_sm

    from backend.devices.relay import device_relay
    from backend.security.kill_switch import reset_kill_switch
    from backend.security.passcode import reset_passcode_state

    device_relay.reset()
    reset_kill_switch()
    reset_passcode_state()
    if main_mod is not None and hasattr(main_mod, "reset_endpoint_rate_limiter"):
        main_mod.reset_endpoint_rate_limiter()
    yield iso_dir
    device_relay.reset()
    reset_kill_switch()
    reset_passcode_state()
    main_mod_cleanup = sys.modules.get("backend.main")
    if main_mod_cleanup is not None and hasattr(
        main_mod_cleanup, "reset_endpoint_rate_limiter"
    ):
        main_mod_cleanup.reset_endpoint_rate_limiter()

    if created_sm is not None:
        try:
            created_sm.close()
        except Exception:
            pass
    main_mod_after = sys.modules.get("backend.main")
    if main_mod_after is not None:
        sm_after = getattr(main_mod_after, "session_manager", None)
        if (
            sm_after is not None
            and sm_after is not created_sm
            and hasattr(sm_after, "close")
        ):
            try:
                sm_after.close()
            except Exception:
                pass
    _ACTIVE_ISOLATED_DB_DIR = prev_dir


@pytest.fixture(autouse=True)
def isolate_gmail_oauth_for_tests():
    """
    Global test isolation to prevent automated tests from ever launching
    a real Safari OAuth window or hitting real Gmail APIs.
    """
    env_patch = patch.dict(os.environ, clear=False)
    env = env_patch.start()
    env.pop("GMAIL_CLIENT_ID", None)
    env.pop("GMAIL_CLIENT_SECRET", None)
    env.pop("GMAIL_TOKEN_JSON", None)
    env.pop("PIXIE_API_TOKEN", None)
    env.pop("PIXIE_HOST", None)
    env.pop("RENDER", None)
    env.pop("PIXIE_PASSCODE_HASH", None)
    env.pop("PIXIE_PASSCODE", None)
    env.pop("PIXIE_UNLOCK_TTL_MINUTES", None)
    env.pop("PIXIE_STORAGE_UNLOCK_TTL_MINUTES", None)
    env.pop("TURSO_DATABASE_URL", None)
    env.pop("TURSO_AUTH_TOKEN", None)
    env["DISABLE_SCHEDULER"] = "1"

    oauth_patch = patch(
        "backend.integrations.gmail.auth.InstalledAppFlow.run_local_server",
        side_effect=RuntimeError(
            "Real OAuth browser flow triggered during automated tests!"
        ),
    )
    oauth_patch.start()

    yield

    oauth_patch.stop()
    env_patch.stop()
