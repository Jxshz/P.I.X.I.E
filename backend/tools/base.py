from abc import ABC, abstractmethod
from typing import Any

from backend.tools.execution import ExecutionContext
from backend.tools.permissions import PermissionLevel

_VALID_JSON_SCHEMA_TYPES = frozenset(
    {"string", "boolean", "integer", "number", "array", "object"}
)
_PYTHON_TYPE_MAP: dict[type, str] = {
    str: "string",
    bool: "boolean",
    int: "integer",
    float: "number",
    list: "array",
    dict: "object",
}
_TYPE_ALIASES: dict[str, str] = {
    "str": "string",
    "text": "string",
    "bool": "boolean",
    "int": "integer",
    "float": "number",
    "double": "number",
    "list": "array",
    "dict": "object",
}


def _normalize_json_schema_type(raw_type: Any, node: dict[str, Any], *, is_root: bool) -> str:
    if isinstance(raw_type, type) and raw_type in _PYTHON_TYPE_MAP:
        return _PYTHON_TYPE_MAP[raw_type]
    if isinstance(raw_type, list):
        for candidate in raw_type:
            if candidate is None or candidate == "null":
                continue
            resolved = _normalize_json_schema_type(candidate, node, is_root=is_root)
            if resolved in _VALID_JSON_SCHEMA_TYPES:
                return resolved
    if isinstance(raw_type, str):
        lowered = raw_type.strip().lower()
        mapped = _TYPE_ALIASES.get(lowered, lowered)
        if mapped in _VALID_JSON_SCHEMA_TYPES:
            return mapped
    if is_root or isinstance(node.get("properties"), dict):
        return "object"
    if isinstance(node.get("items"), dict):
        return "array"
    return "string"


def _sanitize_schema_node(node: Any, *, is_root: bool = False) -> dict[str, Any]:
    raw = node if isinstance(node, dict) else {}
    schema_type = _normalize_json_schema_type(raw.get("type"), raw, is_root=is_root)
    if is_root:
        schema_type = "object"

    sanitized: dict[str, Any] = {"type": schema_type}

    desc = raw.get("description")
    if isinstance(desc, str) and desc.strip():
        sanitized["description"] = desc

    if schema_type == "object":
        raw_props = raw.get("properties")
        if isinstance(raw_props, dict):
            props: dict[str, Any] = {}
            for key, prop_schema in raw_props.items():
                if not isinstance(key, str) or not key:
                    continue
                props[key] = _sanitize_schema_node(prop_schema, is_root=False)
            sanitized["properties"] = props
        elif is_root or raw.get("additionalProperties") is False:
            sanitized["properties"] = {}

        raw_req = raw.get("required")
        if isinstance(raw_req, (list, tuple)) and isinstance(
            sanitized.get("properties"), dict
        ):
            props_keys = sanitized["properties"]
            seen: set[str] = set()
            req_list: list[str] = []
            for req_key in raw_req:
                if (
                    isinstance(req_key, str)
                    and req_key in props_keys
                    and req_key not in seen
                ):
                    seen.add(req_key)
                    req_list.append(req_key)
            if req_list:
                sanitized["required"] = req_list

        if isinstance(raw.get("additionalProperties"), bool):
            sanitized["additionalProperties"] = raw["additionalProperties"]
    elif schema_type == "array":
        raw_items = raw.get("items")
        sanitized["items"] = (
            _sanitize_schema_node(raw_items, is_root=False)
            if isinstance(raw_items, dict)
            else {"type": "string"}
        )

    raw_enum = raw.get("enum")
    if isinstance(raw_enum, (list, tuple)):
        clean_enum = [item for item in raw_enum if item is not None]
        if clean_enum:
            sanitized["enum"] = clean_enum

    return sanitized


def sanitize_tool_schema(raw_schema: Any) -> dict[str, Any]:
    """
    Normalizes a tool parameter JSON Schema for OpenAI/Groq compatibility:
    ensures valid string types, removes unsupported keywords (such as 'default'),
    and filters 'required' to keys present in 'properties'.
    """
    return _sanitize_schema_node(raw_schema, is_root=True)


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

    def to_openai_schema(self) -> dict[str, Any]:
        """Returns the sanitized OpenAI/Groq function-calling schema for this tool."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": sanitize_tool_schema(self.schema),
            },
        }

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
