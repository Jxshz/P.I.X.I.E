import asyncio
import gc
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from backend.agent.core import (
    AgentCore,
    format_display_response,
    generate_spoken_response,
)
from backend.agent.token_governor import TokenGovernor
from backend.llm import (
    LLMProvider,
    bind_shared_governance,
    unbind_shared_governance,
)
from backend.memory import MemoryObservabilityService, MemoryService
from backend.storage.memory_audit_store import MemoryAuditStore
from backend.storage.memory_store import MemoryStore
from backend.storage.session_store import SessionStore
from backend.storage.usage_store import UsageStore

DEFAULT_SESSION_TITLE = "New Chat"


def derive_session_title(message: str, max_len: int = 42) -> str:
    """Derives a clean, concise session title from the first user message."""
    normalized = " ".join((message or "").split()).strip()
    if not normalized:
        return DEFAULT_SESSION_TITLE
    if len(normalized) <= max_len:
        return normalized
    truncated = normalized[:max_len].rsplit(" ", 1)[0].strip()
    if not truncated or len(truncated) < max_len // 2:
        truncated = normalized[:max_len].strip()
    return f"{truncated}..."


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
        max_cached_sessions: int | None = None,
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
        self.llm_provider = LLMProvider(
            governor=self.governor,
            usage_store=self.usage_store,
            model=self.model,
        )
        bind_shared_governance(self.governor, self.usage_store)
        self.memory_audit_store = MemoryAuditStore(db_path=resolved_memory_audit_db)
        self.memory_observability = MemoryObservabilityService(
            audit_store=self.memory_audit_store
        )
        self.memory_store = MemoryStore(db_path=resolved_memory_db)
        self.memory_service = MemoryService(
            memory_store=self.memory_store, observability=self.memory_observability
        )

        self.max_cached_sessions = self._resolve_max_cached_sessions(
            max_cached_sessions
        )
        self._active_agents: OrderedDict[str, AgentCore] = OrderedDict()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _resolve_max_cached_sessions(explicit: int | None) -> int:
        if explicit is not None:
            return max(1, int(explicit))
        raw = os.getenv("PIXIE_MAX_CACHED_SESSIONS", "10").strip()
        try:
            val = int(raw)
            return val if val >= 1 else 10
        except ValueError:
            return 10

    def _evict_lru_locked(self, protected_session_id: str | None = None) -> bool:
        evicted = False
        if len(self._active_agents) <= self.max_cached_sessions:
            return False

        for candidate_sid in list(self._active_agents.keys()):
            if len(self._active_agents) <= self.max_cached_sessions:
                break
            if candidate_sid == protected_session_id:
                continue
            lock = self._session_locks.get(candidate_sid)
            if lock is not None and lock.locked():
                continue
            evicted_agent = self._active_agents.pop(candidate_sid, None)
            if evicted_agent and hasattr(evicted_agent, "close"):
                evicted_agent.close()
            self._session_locks.pop(candidate_sid, None)
            evicted = True
        return evicted

    def _build_agent(self, session_id: str) -> AgentCore:
        return AgentCore(
            session_store=self.session_store,
            session_id=session_id,
            memory_service=self.memory_service,
            memory_db_path=self.memory_store.db_path,
            memory_audit_db_path=self.memory_audit_store.db_path,
            governor=self.governor,
            usage_store=self.usage_store,
            llm_provider=self.llm_provider,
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
        evicted = False
        with self._lock:
            meta = self.session_store.create_session(title=title, session_id=session_id)
            sid = meta["id"]
            agent = self._build_agent(sid)
            self._active_agents[sid] = agent
            self._active_agents.move_to_end(sid)
            if sid not in self._session_locks:
                self._session_locks[sid] = asyncio.Lock()
            evicted = self._evict_lru_locked(protected_session_id=sid)
        if evicted:
            gc.collect()
        return agent

    def get_session(self, session_id: str) -> AgentCore | None:
        """
        Retrieves the AgentCore instance for a given session_id.
        Returns None if the session does not exist in SessionStore.
        """
        evicted = False
        with self._lock:
            if session_id in self._active_agents:
                self._active_agents.move_to_end(session_id)
                return self._active_agents[session_id]

            meta = self.session_store.get_session(session_id)
            if not meta:
                return None

            agent = self._build_agent(session_id)
            self._active_agents[session_id] = agent
            self._active_agents.move_to_end(session_id)
            if session_id not in self._session_locks:
                self._session_locks[session_id] = asyncio.Lock()
            evicted = self._evict_lru_locked(protected_session_id=session_id)
        if evicted:
            gc.collect()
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

    def _maybe_auto_rename_session(
        self, session_id: str, user_input: str
    ) -> str | None:
        """
        Automatically updates a default-titled ('New Chat') session title from its
        first user message. Never overwrites custom titles or later turns.
        """
        derived = derive_session_title(user_input)
        if not derived or derived == DEFAULT_SESSION_TITLE:
            return None

        meta = self.session_store.get_session(session_id)
        if not meta:
            return None
        current_title = (meta.get("title") or "").strip()
        if current_title and current_title != DEFAULT_SESSION_TITLE:
            return current_title

        messages = self.session_store.get_messages(session_id)
        user_messages = [m for m in messages if m.get("role") == "user"]
        if len(user_messages) > 1:
            return current_title or DEFAULT_SESSION_TITLE

        updated = self.session_store.update_session_title(session_id, derived)
        if updated:
            return updated.get("title")
        return derived

    async def process_intent(
        self,
        session_id: str,
        user_input: str,
        storage_unlock_token: str | None = None,
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Processes a user turn for the specified session serially under that session's lock,
        and auto-renames default 'New Chat' sessions on their first user message.
        """
        agent = self.get_or_create_session(session_id)
        lock = self.get_session_lock(agent.session_id)
        async with lock:
            if storage_unlock_token is not None:
                result = await agent.process_intent(
                    user_input, storage_unlock_token=storage_unlock_token
                )
            else:
                result = await agent.process_intent(user_input)
            self._maybe_auto_rename_session(agent.session_id, user_input)
            return result

    async def handle_confirmation(
        self,
        session_id: str,
        confirmation_id: str,
        approved: bool,
        storage_unlock_token: str | None = None,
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
            if storage_unlock_token is not None:
                return await agent.handle_confirmation(
                    confirmation_id,
                    approved,
                    storage_unlock_token=storage_unlock_token,
                )
            return await agent.handle_confirmation(confirmation_id, approved)

    async def handle_storage_unlock(
        self, session_id: str, challenge_id: str, storage_unlock_token: str
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Resumes a pending storage challenge for the specified session serially.
        """
        agent = self.get_session(session_id)
        if not agent:
            msg = (
                "Storage unlock failed: Unknown, expired, or already used challenge ID."
            )
            return format_display_response(msg), generate_spoken_response(msg), None

        lock = self.get_session_lock(agent.session_id)
        async with lock:
            return await agent.handle_storage_unlock(challenge_id, storage_unlock_token)

    async def cancel_storage_challenge(
        self, session_id: str, challenge_id: str
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Cancels a pending storage challenge for the specified session serially.
        """
        agent = self.get_session(session_id)
        if not agent:
            msg = "Storage access cancelled."
            return format_display_response(msg), generate_spoken_response(msg), None

        lock = self.get_session_lock(agent.session_id)
        async with lock:
            return await agent.cancel_storage_challenge(challenge_id)

    def remove_session(self, session_id: str) -> bool:
        """
        Removes active AgentCore instance & lock from memory and deletes session from SessionStore.
        """
        with self._lock:
            removed = self._active_agents.pop(session_id, None)
            if removed and hasattr(removed, "close"):
                removed.close()
            self._session_locks.pop(session_id, None)
            return self.session_store.delete_session(session_id)

    def clear_session_cache(self, session_id: str | None = None) -> None:
        """
        Clears cached AgentCore instances & locks from memory without deleting persistent records.
        """
        with self._lock:
            if session_id:
                removed = self._active_agents.pop(session_id, None)
                if removed and hasattr(removed, "close"):
                    removed.close()
                self._session_locks.pop(session_id, None)
            else:
                for agent in self._active_agents.values():
                    if hasattr(agent, "close"):
                        agent.close()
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
            for agent in self._active_agents.values():
                if hasattr(agent, "close"):
                    agent.close()
            self._active_agents.clear()
            self._session_locks.clear()
            unbind_shared_governance(self.governor, self.usage_store)
            self.session_store.close()
            self.usage_store.close()
            self.memory_service.close()
            self.memory_audit_store.close()
