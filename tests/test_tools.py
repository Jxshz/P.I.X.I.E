import json

import pytest

from backend.tools.base import BaseTool
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ToolRegistry
from backend.tools.system_diagnostics import SystemDiagnosticsTool


class DummySafeTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_safe"

    @property
    def description(self) -> str:
        return "A safe dummy tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context, **kwargs):
        return "success"


class DummyConfirmTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_confirm"

    @property
    def description(self) -> str:
        return "Requires confirm"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context, **kwargs):
        return "confirmed_success"


class DummyProhibitedTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_prohibited"

    @property
    def description(self) -> str:
        return "Prohibited"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.PROHIBITED

    def execute(self, context, **kwargs):
        return "hacked"


class DummyFailingTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_fail"

    @property
    def description(self) -> str:
        return "Fails"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context, **kwargs):
        raise ValueError("Intentional crash")


def test_tool_registration():
    registry = ToolRegistry()
    tool = DummySafeTool()
    registry.register(tool)

    retrieved = registry.get_tool("dummy_safe")
    assert retrieved == tool

    with pytest.raises(KeyError):
        registry.get_tool("unknown_tool")


def test_tool_schemas():
    registry = ToolRegistry()
    registry.register(DummySafeTool())
    schemas = registry.get_all_tool_schemas()
    assert len(schemas) == 1
    assert schemas[0]["type"] == "function"
    assert schemas[0]["function"]["name"] == "dummy_safe"


def test_safe_execution():
    registry = ToolRegistry()
    registry.register(DummySafeTool())

    result = registry.execute_tool("dummy_safe", "{}")
    data = json.loads(result)
    assert "status" in data and data["status"] == "success"
    assert data["data"] == "success"


def test_unknown_tool_execution():
    registry = ToolRegistry()
    result = registry.execute_tool("unknown", "{}")
    data = json.loads(result)
    assert "error" in data
    assert data["error"] == "not_found"


def test_prohibited_tool_execution():
    registry = ToolRegistry()
    registry.register(DummyProhibitedTool())
    result = registry.execute_tool("dummy_prohibited", "{}")
    data = json.loads(result)
    assert "error" in data
    assert "denied" in data["message"].lower()


def test_confirm_required_tool_execution():
    registry = ToolRegistry()
    registry.require_confirmation = True
    registry.register(DummyConfirmTool())

    from backend.tools.registry import ConfirmationRequiredException

    with pytest.raises(ConfirmationRequiredException):
        registry.execute_tool("dummy_confirm", "{}")

    # Test bypass when REQUIRE_CONFIRMATION is false
    registry.require_confirmation = False
    result2 = registry.execute_tool("dummy_confirm", "{}")
    data2 = json.loads(result2)
    assert "status" in data2 and data2["status"] == "success"
    assert data2["data"] == "confirmed_success"


def test_failing_tool_execution():
    registry = ToolRegistry()
    registry.register(DummyFailingTool())
    result = registry.execute_tool("dummy_fail", "{}")
    data = json.loads(result)
    assert "error" in data
    assert "valueerror" in data["message"].lower()
    assert "intentional crash" not in data["message"].lower()


def test_invalid_json_arguments():
    registry = ToolRegistry()
    registry.register(DummySafeTool())
    result = registry.execute_tool("dummy_safe", "invalid { json")
    data = json.loads(result)
    assert "error" in data
    assert "invalid json" in data["message"].lower()


def test_system_diagnostics_tool():
    tool = SystemDiagnosticsTool()
    assert tool.name == "system_diagnostics"
    assert tool.permission == PermissionLevel.SAFE

    from backend.tools.execution import ExecutionContext

    result = tool.execute(
        context=ExecutionContext(tool_call_id="1", is_confirmed=False)
    )
    assert isinstance(result, dict)
    assert "platform" in result
    assert result["status"] == "operational"


class DummyPrivilegedTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_privileged"

    @property
    def description(self) -> str:
        return "Privileged"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.PRIVILEGED

    def execute(self, context, **kwargs):
        return "hacked_root"


class DummyUnknownPermissionTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_unknown_perm"

    @property
    def description(self) -> str:
        return "Unknown permission"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> str:
        return "made_up_level"

    def execute(self, context, **kwargs):
        return "should_not_execute"


class DummyMissingPermissionTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_missing_perm"

    @property
    def description(self) -> str:
        return "Missing permission"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self):
        return None

    def execute(self, context, **kwargs):
        return "should_not_execute"


def test_privileged_tool_execution():
    registry = ToolRegistry()
    registry.register(DummyPrivilegedTool())
    result = registry.execute_tool("dummy_privileged", "{}")
    data = json.loads(result)
    assert "error" in data
    assert "denied" in data["message"].lower()
    assert "privileged" in data["message"].lower()


def test_unknown_permission_execution():
    registry = ToolRegistry()
    registry.register(DummyUnknownPermissionTool())
    result = registry.execute_tool("dummy_unknown_perm", "{}")
    data = json.loads(result)
    assert "error" in data
    assert "unknown or invalid" in data["message"].lower()


def test_missing_permission_execution():
    registry = ToolRegistry()
    registry.register(DummyMissingPermissionTool())
    result = registry.execute_tool("dummy_missing_perm", "{}")
    data = json.loads(result)
    assert "error" in data
    assert "unknown or invalid" in data["message"].lower()


def test_all_registered_tool_schemas_valid_for_groq():
    from backend.agent.core import AgentCore
    from backend.tools.registry import sanitize_tool_schema

    valid_types = {"string", "boolean", "integer", "number", "array", "object"}
    forbidden_keys = {"default", "title", "examples", "$schema", "$id"}

    def _assert_valid_node(node: dict, tool_name: str) -> None:
        assert isinstance(node, dict), f"{tool_name}: schema node must be dict"
        assert node.get("type") in valid_types, f"{tool_name}: invalid type in {node}"
        assert not (forbidden_keys & set(node.keys())), (
            f"{tool_name}: unsupported schema keys in {node}"
        )
        if node["type"] == "object" and "properties" in node:
            props = node["properties"]
            assert isinstance(props, dict)
            for k, v in props.items():
                assert isinstance(k, str)
                _assert_valid_node(v, f"{tool_name}.{k}")
            if "required" in node:
                assert isinstance(node["required"], list)
                for req in node["required"]:
                    assert req in props, (
                        f"{tool_name}: required '{req}' missing from properties"
                    )
        if node["type"] == "array":
            assert isinstance(node.get("items"), dict)
            _assert_valid_node(node["items"], f"{tool_name}[]")

    agent = AgentCore(enable_memory=False)
    schemas = agent.tool_registry.get_all_tool_schemas()
    assert len(schemas) >= 40
    by_name = {s["function"]["name"]: s for s in schemas}
    for name, tool in agent.tool_registry._tools.items():
        assert by_name[name] == tool.to_openai_schema()
        params = by_name[name]["function"]["parameters"]
        assert params["type"] == "object"
        _assert_valid_node(params, name)

    # Specifically verify grab_file and list_directory parameter types
    grab_props = by_name["grab_file"]["function"]["parameters"]["properties"]
    assert grab_props["path"]["type"] == "string"
    assert grab_props["latest"]["type"] == "boolean"
    assert grab_props["pattern"]["type"] == "string"
    assert grab_props["target_device"]["type"] == "string"

    ls_props = by_name["list_directory"]["function"]["parameters"]["properties"]
    assert ls_props["path"]["type"] == "string"
    assert ls_props["include_hidden"]["type"] == "boolean"
    assert ls_props["limit"]["type"] == "integer"
    assert ls_props["target_device"]["type"] == "string"

    # Unit test sanitize_tool_schema on malformed inputs
    dirty = {
        "type": dict,
        "properties": {
            "flag": {"type": bool, "default": True, "title": "Flag"},
            "count": {"type": "int", "default": 5},
            "missing_type": {"description": "No explicit type"},
            "nullable": {"type": ["string", "null"]},
            "tags": {"type": list},
        },
        "required": ["flag", "nonexistent_field"],
    }
    clean = sanitize_tool_schema(dirty)
    assert clean["type"] == "object"
    assert clean["properties"]["flag"] == {"type": "boolean"}
    assert clean["properties"]["count"] == {"type": "integer"}
    assert clean["properties"]["missing_type"] == {
        "type": "string",
        "description": "No explicit type",
    }
    assert clean["properties"]["nullable"] == {"type": "string"}
    assert clean["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}
    assert clean["required"] == ["flag"]


def test_filesystem_tools_coerce_stringified_primitives(tmp_path, monkeypatch):
    import os

    from backend.tools.execution import ExecutionContext
    from backend.tools.filesystem_read import GrabFileTool, ListDirectoryTool

    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    cam = tmp_path / "Camera"
    cam.mkdir()
    (cam / ".hidden_note").write_text("hidden", encoding="utf-8")
    for idx in range(5):
        p = cam / f"photo_{idx}.jpg"
        p.write_bytes(b"img")
        os.utime(p, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))

    ctx = ExecutionContext(tool_call_id="tc-coerce", is_confirmed=True)
    ls_tool = ListDirectoryTool()
    res_false = ls_tool.execute(ctx, path="Camera", include_hidden="false", limit="2")
    assert res_false["total_count"] == 5
    assert res_false["truncated"] is True
    assert [e["name"] for e in res_false["entries"]] == ["photo_4.jpg", "photo_3.jpg"]

    res_true = ls_tool.execute(ctx, path="Camera", include_hidden="true", limit="10")
    assert res_true["total_count"] == 6
    assert any(e["name"] == ".hidden_note" for e in res_true["entries"])

    grab_tool = GrabFileTool()
    grab_res = grab_tool.execute(ctx, path="Camera", latest="true", pattern="photo")
    assert grab_res["attachment"]["filename"] == "photo_4.jpg"
