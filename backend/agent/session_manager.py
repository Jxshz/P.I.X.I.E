import asyncio
import os
import threading
from pathlib import Path
from typing import Any

from backend.agent.core import (
    AgentCore,
    format_display_response,
    generate_spoken_response,
)
from backend.agent.token_governor import TokenGovernor
from backend.memory import MemoryObservabilityService, MemoryService
from backend.storage.memory_audit_store import MemoryAuditStore
from backend.storage.memory_store import MemoryStore
from backend.storage.session_store import SessionStore
from backend.storage.usage_store import UsageStore


class SessionManager:
    """
    Orchestrates session lifecycle, manages session-scoped AgentCore instances,
    enforces per-session concurrency isolation, and shares global TokenGovernor,
    UsageStore, and isolated Memory/MemoryAudit SQLite stores across all sessions.
    """

    def __init__(
        self,
        db_path: str | None = None,
        session_store: SessionStore | None = None,
        usage_db_path: str | None = None,
        memory_db_path: str | None = None,
        memory_audit_db_path: str | None = None,
        governor: TokenGovernor | None = None,
        usage_store: UsageStore | None = None,
    ):
        self.session_store = session_store or SessionStore(db_path=db_path)
        self.model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")

        storage_dir = Path(__file__).resolve().parent.parent / "storage"
        store_db_path = self.session_store.db_path
        is_mem = store_db_path == ":memory:" or "mode=memory" in store_db_path

        if db_path is None and session_store is None:
            default_base_dir = storage_dir
        elif is_mem:
            default_base_dir = None
        else:
            default_base_dir = Path(store_db_path).resolve().parent

        resolved_usage_db = usage_db_path or (
            ":memory:"
            if default_base_dir is None
            else str(default_base_dir / "usage.db")
        )
        resolved_memory_db = memory_db_path or (
            ":memory:"
            if default_base_dir is None
            else str(default_base_dir / "memory.db")
        )
        resolved_memory_audit_db = memory_audit_db_path or (
            ":memory:"
            if default_base_dir is None
            else str(default_base_dir / "memory_audit.db")
        )

        # Shared global governor and isolated persistent stores across all sessions
        self.governor = governor if governor is not None else TokenGovernor()
        self.usage_store = (
            usage_store
            if usage_store is not None
            else UsageStore(db_path=resolved_usage_db)
        )
        self.memory_audit_store = MemoryAuditStore(db_path=resolved_memory_audit_db)
        self.memory_observability = MemoryObservabilityService(
            audit_store=self.memory_audit_store
        )
        self.memory_store = MemoryStore(db_path=resolved_memory_db)
        self.memory_service = MemoryService(
            memory_store=self.memory_store, observability=self.memory_observability
        )

        self._active_agents: dict[str, AgentCore] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._lock = threading.Lock()

    def _build_agent(self, session_id: str) -> AgentCore:
        return AgentCore(
            session_store=self.session_store,
            session_id=session_id,
            memory_service=self.memory_service,
            memory_db_path=self.memory_store.db_path,
            memory_audit_db_path=self.memory_audit_store.db_path,
            governor=self.governor,
            usage_store=self.usage_store,
        )

    def get_session_lock(self, session_id: str) -> asyncio.Lock:
        """
        Retrieves or creates an asyncio.Lock specific to the session_id.
        """
        with self._lock:
            if session_id not in self._session_locks:
                self._session_locks[session_id] = asyncio.Lock()
            return self._session_locks[session_id]

    def create_session(
        self, title: str = "New Chat", session_id: str | None = None
    ) -> AgentCore:
        """
        Persists a new session in SessionStore and initializes its AgentCore instance.
        """
        with self._lock:
            meta = self.session_store.create_session(title=title, session_id=session_id)
            sid = meta["id"]
            agent = self._build_agent(sid)
            self._active_agents[sid] = agent
            if sid not in self._session_locks:
                self._session_locks[sid] = asyncio.Lock()
            return agent

    def get_session(self, session_id: str) -> AgentCore | None:
        """
        Retrieves the AgentCore instance for a given session_id.
        Returns None if the session does not exist in SessionStore.
        """
        with self._lock:
            if session_id in self._active_agents:
                return self._active_agents[session_id]

            meta = self.session_store.get_session(session_id)
            if not meta:
                return None

            agent = self._build_agent(session_id)
            self._active_agents[session_id] = agent
            if session_id not in self._session_locks:
                self._session_locks[session_id] = asyncio.Lock()
            return agent

    def get_or_create_session(
        self, session_id: str | None = None, title: str = "New Chat"
    ) -> AgentCore:
        """
        Retrieves an existing session or creates a new one if session_id is None or missing.
        """
        if session_id:
            agent = self.get_session(session_id)
            if agent:
                return agent
        return self.create_session(title=title, session_id=session_id)

    async def process_intent(
        self, session_id: str, user_input: str
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Processes a user turn for the specified session serially under that session's lock.
        """
        agent = self.get_or_create_session(session_id)
        lock = self.get_session_lock(agent.session_id)
        async with lock:
            return await agent.process_intent(user_input)

    async def handle_confirmation(
        self, session_id: str, confirmation_id: str, approved: bool
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Handles a pending confirmation resolution for the specified session serially.
        """
        agent = self.get_session(session_id)
        if not agent:
            msg = "Confirmation failed: Unknown, expired, or already used confirmation ID."
            return format_display_response(msg), generate_spoken_response(msg), None

        lock = self.get_session_lock(agent.session_id)
        async with lock:
            return await agent.handle_confirmation(confirmation_id, approved)

    def remove_session(self, session_id: str) -> bool:
        """
        Removes active AgentCore instance & lock from memory and deletes session from SessionStore.
        """
        with self._lock:
            self._active_agents.pop(session_id, None)
            self._session_locks.pop(session_id, None)
            return self.session_store.delete_session(session_id)

    def clear_session_cache(self, session_id: str | None = None) -> None:
        """
        Clears cached AgentCore instances & locks from memory without deleting persistent records.
        """
        with self._lock:
            if session_id:
                self._active_agents.pop(session_id, None)
                self._session_locks.pop(session_id, None)
            else:
                self._active_agents.clear()
                self._session_locks.clear()

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        """
        Lists session metadata ordered by newest updated_at timestamp.
        """
        return self.session_store.list_sessions(limit=limit)

    def close(self) -> None:
        """
        Clears cached agents and locks, and closes underlying stores cleanly.
        """
        with self._lock:
            self._active_agents.clear()
            self._session_locks.clear()
            self.session_store.close()
            self.usage_store.close()
            self.memory_service.close()
            self.memory_audit_store.close()
