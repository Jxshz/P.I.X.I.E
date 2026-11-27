import time
import uuid
from typing import Any

from backend.memory.models import (
    MemoryCategory,
    MemoryRecord,
    MemorySource,
    MemoryValidationError,
)
from backend.memory.observability import MemoryEventType, MemoryObservabilityService
from backend.storage.memory_store import MemoryStore


class MemoryService:
    """
    Application-level CRUD and Lifecycle management service for P.I.X.I.E. persistent memory.
    Wraps MemoryStore, enforcing model validation, security boundaries,
    observability logging, and lifecycle state transitions while hiding storage internals.
    """

    def __init__(
        self,
        db_path: str | None = None,
        memory_store: MemoryStore | None = None,
        observability: MemoryObservabilityService | None = None,
    ):
        self.store = memory_store or MemoryStore(db_path=db_path)
        self.observability = observability

    def create_memory(
        self,
        category: MemoryCategory | str,
        key: str,
        value: str,
        source: MemorySource | str = MemorySource.EXPLICIT_USER_INPUT,
        confidence: float = 1.0,
        metadata_json: str | None = None,
        expires_at: float | None = None,
        is_active: bool = True,
        memory_id: str | None = None,
    ) -> MemoryRecord:
        """
        Creates and persists a new memory record after boundary and schema validation.
        """
        try:
            cat_enum = (
                category
                if isinstance(category, MemoryCategory)
                else MemoryCategory(category)
            )
        except ValueError as e:
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_REJECTED,
                    key=key,
                    category=str(category),
                    reason=str(e),
                )
            raise MemoryValidationError(f"Invalid memory category: {category}") from e

        try:
            src_enum = (
                source if isinstance(source, MemorySource) else MemorySource(source)
            )
        except ValueError as e:
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_REJECTED,
                    key=key,
                    category=cat_enum.value,
                    reason=str(e),
                )
            raise MemoryValidationError(f"Invalid memory source: {source}") from e

        now = time.time()
        record = MemoryRecord(
            id=memory_id or str(uuid.uuid4()),
            category=cat_enum,
            key=key,
            value=value,
            source=src_enum,
            confidence=confidence,
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
            is_active=is_active,
            metadata_json=metadata_json,
        )

        try:
            saved = self.store.save_memory(record)
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_CREATED,
                    memory_id=saved.id,
                    category=saved.category.value,
                    key=saved.key,
                    source=saved.source.value,
                    confidence=saved.confidence,
                    result="success",
                )
            return saved
        except MemoryValidationError as err:
            if self.observability:
                evt = (
                    MemoryEventType.MEMORY_SECURITY_REJECTED
                    if "Security Violation" in str(err)
                    else MemoryEventType.MEMORY_REJECTED
                )
                self.observability.record_event(
                    evt, key=key, category=cat_enum.value, reason=str(err)
                )
            raise

    def get_memory(self, memory_id: str) -> MemoryRecord | None:
        """Retrieves a memory record by ID."""
        if not memory_id or not isinstance(memory_id, str):
            return None
        return self.store.get_memory(memory_id)

    def get_memory_by_key(
        self, category: MemoryCategory | str, key: str, active_only: bool = True
    ) -> MemoryRecord | None:
        """Retrieves a memory record by its logical category and key."""
        if not key or not isinstance(key, str):
            return None
        return self.store.get_memory_by_key(category, key, active_only=active_only)

    def list_memories(
        self,
        category: MemoryCategory | str | None = None,
        active_only: bool = True,
        limit: int = 100,
    ) -> list[MemoryRecord]:
        """Lists stored memories with optional category/active filtering."""
        return self.store.list_memories(
            category=category, active_only=active_only, limit=limit
        )

    def update_memory(
        self,
        memory_id: str,
        value: str | None = None,
        source: MemorySource | str | None = None,
        metadata_json: str | None = None,
        confidence: float | None = None,
        expires_at: float | None = None,
        is_active: bool | None = None,
    ) -> MemoryRecord | None:
        """
        Updates fields of an existing memory record.
        Re-validates updated values against schema and security boundaries before saving.
        """
        existing = self.get_memory(memory_id)
        if not existing:
            return None

        new_value = value if value is not None else existing.value
        new_source = (
            MemorySource(source)
            if isinstance(source, str)
            else (source if source is not None else existing.source)
        )
        new_metadata_json = (
            metadata_json if metadata_json is not None else existing.metadata_json
        )
        new_confidence = confidence if confidence is not None else existing.confidence
        new_expires_at = expires_at if expires_at is not None else existing.expires_at
        new_is_active = is_active if is_active is not None else existing.is_active

        updated_record = MemoryRecord(
            id=existing.id,
            category=existing.category,
            key=existing.key,
            value=new_value,
            source=new_source,
            confidence=new_confidence,
            created_at=existing.created_at,
            updated_at=time.time(),
            expires_at=new_expires_at,
            is_active=new_is_active,
            metadata_json=new_metadata_json,
        )

        try:
            saved = self.store.save_memory(updated_record)
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_UPDATED,
                    memory_id=saved.id,
                    category=saved.category.value,
                    key=saved.key,
                    result="success",
                )
            return saved
        except MemoryValidationError as err:
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_REJECTED,
                    memory_id=existing.id,
                    key=existing.key,
                    category=existing.category.value,
                    reason=str(err),
                )
            raise

    def supersede_memory(
        self,
        category: MemoryCategory | str,
        key: str,
        value: str,
        source: MemorySource | str = MemorySource.EXPLICIT_USER_INPUT,
        confidence: float = 1.0,
        metadata_json: str | None = None,
        expires_at: float | None = None,
    ) -> MemoryRecord:
        """
        Supersedes an existing logical memory for (category, key) with a new value.
        Updates the existing logical key record atomically if present, or creates a new active memory.
        """
        existing = self.get_memory_by_key(category, key, active_only=False)
        if existing:
            updated = self.update_memory(
                memory_id=existing.id,
                value=value,
                source=source,
                metadata_json=metadata_json,
                confidence=confidence,
                expires_at=expires_at,
                is_active=True,
            )
            if updated is None:
                raise MemoryValidationError(
                    f"Failed to supersede memory with key: {key}"
                )
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_SUPERSEDED,
                    memory_id=updated.id,
                    category=updated.category.value,
                    key=updated.key,
                    result=f"superseded_existing:{existing.id}",
                )
            return updated
        else:
            created = self.create_memory(
                category=category,
                key=key,
                value=value,
                source=source,
                confidence=confidence,
                metadata_json=metadata_json,
                expires_at=expires_at,
                is_active=True,
            )
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_SUPERSEDED,
                    memory_id=created.id,
                    category=created.category.value,
                    key=created.key,
                    result="created_new",
                )
            return created

    def forget_memory(self, memory_id: str) -> bool:
        """
        Soft-deactivates (forgets) a memory record by ID (is_active = False).
        """
        if not memory_id or not isinstance(memory_id, str):
            return False
        rec = self.get_memory(memory_id)
        success = self.store.delete_memory(memory_id, hard_delete=False)
        if success and self.observability and rec:
            self.observability.record_event(
                MemoryEventType.MEMORY_FORGOTTEN,
                memory_id=memory_id,
                category=rec.category.value,
                key=rec.key,
                result="soft_deactivated",
            )
        return success

    def forget_memory_by_key(self, category: MemoryCategory | str, key: str) -> bool:
        """
        Soft-deactivates an active memory record by category and logical key.
        """
        existing = self.get_memory_by_key(category, key, active_only=True)
        if not existing:
            return False
        return self.forget_memory(existing.id)

    def reactivate_memory(self, memory_id: str) -> MemoryRecord | None:
        """
        Explicitly reactivates a forgotten/inactive memory record (is_active = True).
        """
        existing = self.get_memory(memory_id)
        if not existing:
            return None

        now = time.time()
        if existing.expires_at is not None and existing.expires_at <= now:
            if self.observability:
                self.observability.record_event(
                    MemoryEventType.MEMORY_REJECTED,
                    memory_id=memory_id,
                    reason="Cannot reactivate expired memory",
                )
            raise MemoryValidationError("Cannot reactivate an expired memory.")

        updated = self.update_memory(memory_id=memory_id, is_active=True)
        if updated and self.observability:
            self.observability.record_event(
                MemoryEventType.MEMORY_REACTIVATED,
                memory_id=memory_id,
                category=updated.category.value,
                key=updated.key,
            )
        return updated

    def prune_expired_memories(self, hard_delete: bool = False) -> int:
        """
        Prunes memories whose expires_at timestamp has passed.
        """
        count = self.store.prune_expired_memories(hard_delete=hard_delete)
        if count > 0 and self.observability:
            self.observability.record_event(
                MemoryEventType.MEMORY_EXPIRED,
                metadata={"pruned_count": count, "hard_delete": hard_delete},
            )
        return count

    def delete_memory(self, memory_id: str, hard_delete: bool = True) -> bool:
        """
        Deletes or deactivates a memory record by ID.
        """
        if not memory_id or not isinstance(memory_id, str):
            return False
        rec = self.get_memory(memory_id)
        success = self.store.delete_memory(memory_id, hard_delete=hard_delete)
        if success and self.observability and rec:
            evt = (
                MemoryEventType.MEMORY_DELETED
                if hard_delete
                else MemoryEventType.MEMORY_FORGOTTEN
            )
            self.observability.record_event(
                evt,
                memory_id=memory_id,
                category=rec.category.value,
                key=rec.key,
                result="hard_deleted" if hard_delete else "soft_deactivated",
            )
        return success

    def count_memories(self, active_only: bool = True) -> int:
        """Returns count of stored memory records."""
        return self.store.count_memories(active_only=active_only)

    def is_memory_enabled(self) -> bool:
        """Returns True if global memory functionality is enabled."""
        val = self.store.get_privacy_setting("memory_enabled", default_value="true")
        return str(val).lower() == "true"

    def is_capture_enabled(self) -> bool:
        """Returns True if memory capture is enabled."""
        if not self.is_memory_enabled():
            return False
        val = self.store.get_privacy_setting(
            "memory_capture_enabled", default_value="true"
        )
        return str(val).lower() == "true"

    def is_retrieval_enabled(self) -> bool:
        """Returns True if memory retrieval/context injection is enabled."""
        if not self.is_memory_enabled():
            return False
        val = self.store.get_privacy_setting(
            "memory_retrieval_enabled", default_value="true"
        )
        return str(val).lower() == "true"

    def set_memory_enabled(self, enabled: bool) -> bool:
        """Enables or disables global memory functionality persistently."""
        val_str = "true" if enabled else "false"
        success = self.store.set_privacy_setting("memory_enabled", val_str)
        if success and self.observability:
            evt = (
                MemoryEventType.PRIVACY_ENABLED
                if enabled
                else MemoryEventType.PRIVACY_DISABLED
            )
            self.observability.record_event(
                evt,
                reason="user_privacy_command",
                result=f"memory_enabled={val_str}",
            )
        return success

    def set_capture_enabled(self, enabled: bool) -> bool:
        """Enables or disables memory capture persistently."""
        val_str = "true" if enabled else "false"
        success = self.store.set_privacy_setting("memory_capture_enabled", val_str)
        if success and self.observability:
            self.observability.record_event(
                MemoryEventType.PRIVACY_SETTING_CHANGED,
                reason="user_privacy_command",
                result=f"memory_capture_enabled={val_str}",
            )
        return success

    def set_retrieval_enabled(self, enabled: bool) -> bool:
        """Enables or disables memory retrieval persistently."""
        val_str = "true" if enabled else "false"
        success = self.store.set_privacy_setting("memory_retrieval_enabled", val_str)
        if success and self.observability:
            self.observability.record_event(
                MemoryEventType.PRIVACY_SETTING_CHANGED,
                reason="user_privacy_command",
                result=f"memory_retrieval_enabled={val_str}",
            )
        return success

    def get_privacy_summary(self) -> dict[str, Any]:
        """Returns a privacy summary dictionary."""
        return {
            "memory_enabled": self.is_memory_enabled(),
            "capture_enabled": self.is_capture_enabled(),
            "retrieval_enabled": self.is_retrieval_enabled(),
            "active_memory_count": self.count_memories(active_only=True),
        }

    def close(self) -> None:
        """Closes underlying storage resources cleanly."""
        self.store.close()
