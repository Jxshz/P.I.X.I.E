from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TriggerType(Enum):
    TIME = "time"
    STATE = "state"


@dataclass
class TriggerDefinition:
    type: TriggerType
    configuration: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type.value,
            "configuration": self.configuration,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TriggerDefinition":
        return cls(
            type=TriggerType(data["type"]),
            configuration=data["configuration"],
        )


@dataclass
class AutomationDefinition:
    automation_id: str
    name: str
    description: str
    trigger_definition: TriggerDefinition
    workflow_definition: dict[str, Any]
    enabled: bool = True
    authorization_metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "automation_id": self.automation_id,
            "name": self.name,
            "description": self.description,
            "trigger_definition": self.trigger_definition.to_dict(),
            "workflow_definition": self.workflow_definition,
            "enabled": self.enabled,
            "authorization_metadata": self.authorization_metadata,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AutomationDefinition":
        return cls(
            automation_id=data["automation_id"],
            name=data["name"],
            description=data.get("description", ""),
            trigger_definition=TriggerDefinition.from_dict(data["trigger_definition"]),
            workflow_definition=data["workflow_definition"],
            enabled=data.get("enabled", True),
            authorization_metadata=data.get("authorization_metadata", {}),
            created_at=data.get("created_at", 0.0),
            updated_at=data.get("updated_at", 0.0),
        )


class ExecutionStatus(Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    WAITING_CONFIRMATION = "WAITING_CONFIRMATION"
    SKIPPED = "SKIPPED"


@dataclass
class ExecutionRecord:
    automation_id: str
    occurrence_id: str
    status: ExecutionStatus
    started_at: float
    completed_at: float | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "automation_id": self.automation_id,
            "occurrence_id": self.occurrence_id,
            "status": self.status.value,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExecutionRecord":
        return cls(
            automation_id=data["automation_id"],
            occurrence_id=data["occurrence_id"],
            status=ExecutionStatus(data["status"]),
            started_at=data["started_at"],
            completed_at=data.get("completed_at"),
            error_message=data.get("error_message"),
        )
