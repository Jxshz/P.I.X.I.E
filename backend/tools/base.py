from abc import ABC, abstractmethod
from typing import Any

from backend.tools.execution import ExecutionContext
from backend.tools.permissions import PermissionLevel


class BaseTool(ABC):
    """
    Abstract base class for all P.I.X.I.E. tools.
    Enforces a strict interface to ensure safety and predictability.
    """

    requires_storage_passcode: bool = False

    @property
    @abstractmethod
    def name(self) -> str:
        """The stable identifier for the tool (e.g., 'system_diagnostics')."""

    @property
    @abstractmethod
    def description(self) -> str:
        """A detailed description of what the tool does, used by the LLM."""

    @property
    @abstractmethod
    def schema(self) -> dict[str, Any]:
        """JSON Schema definition of the tool's input parameters."""

    @property
    @abstractmethod
    def permission(self) -> PermissionLevel:
        """The permission level required to execute this tool."""

    @property
    def timeout_seconds(self) -> int:
        """Default timeout boundary for the tool."""
        return 30

    @abstractmethod
    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        """
        The isolated execution logic.
        Must raise exceptions on failure, which will be caught by the registry.
        """
