import os
from unittest.mock import patch

import pytest

from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.filesystem_write import (
    CreateDirectoryTool,
    DeleteFileTool,
    MoveFileTool,
    WriteFileTool,
)
from backend.tools.permissions import PermissionLevel


@pytest.fixture
def mock_fs_root(tmp_path):
    # Set the allowed FS root to a temporary directory for safe testing
    with patch.dict(os.environ, {"PIXIE_ALLOWED_FS_ROOT": str(tmp_path)}):
        yield tmp_path


@pytest.fixture
def empty_context():
    return ExecutionContext(
        session_id="test-session", tool_call_id="test-tool", is_confirmed=True
    )


def test_permissions_are_confirm_required():
    assert WriteFileTool().permission == PermissionLevel.CONFIRM_REQUIRED
    assert CreateDirectoryTool().permission == PermissionLevel.CONFIRM_REQUIRED
    assert MoveFileTool().permission == PermissionLevel.CONFIRM_REQUIRED
    assert DeleteFileTool().permission == PermissionLevel.CONFIRM_REQUIRED


def test_write_file_success(mock_fs_root, empty_context):
    tool = WriteFileTool()
    test_file = mock_fs_root / "test_write.txt"

    result = tool.execute(
        empty_context, path=str(test_file), content="Hello P.I.X.I.E."
    )
    assert "Successfully wrote" in result["message"]
    assert test_file.exists()
    assert test_file.read_text() == "Hello P.I.X.I.E."


def test_write_file_creates_parents(mock_fs_root, empty_context):
    tool = WriteFileTool()
    test_file = mock_fs_root / "nested" / "dir" / "test_write.txt"

    tool.execute(empty_context, path=str(test_file), content="Nested content")
    assert test_file.exists()
    assert test_file.read_text() == "Nested content"


def test_write_file_too_large(mock_fs_root, empty_context):
    tool = WriteFileTool()
    test_file = mock_fs_root / "large.txt"

    large_content = "A" * (WriteFileTool.MAX_FILE_SIZE + 1)

    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(empty_context, path=str(test_file), content=large_content)

    assert exc_info.value.code == "file_too_large"


def test_create_directory_success(mock_fs_root, empty_context):
    tool = CreateDirectoryTool()
    test_dir = mock_fs_root / "new_folder"

    result = tool.execute(empty_context, path=str(test_dir))
    assert "Successfully created" in result["message"]
    assert test_dir.exists()
    assert test_dir.is_dir()


def test_create_directory_already_exists(mock_fs_root, empty_context):
    tool = CreateDirectoryTool()
    test_dir = mock_fs_root / "existing_folder"
    test_dir.mkdir()

    result = tool.execute(empty_context, path=str(test_dir))
    assert "already exists" in result["message"]


def test_create_directory_file_exists(mock_fs_root, empty_context):
    tool = CreateDirectoryTool()
    test_file = mock_fs_root / "existing_file.txt"
    test_file.write_text("content")

    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(empty_context, path=str(test_file))

    assert exc_info.value.code == "already_exists"


def test_move_file_success(mock_fs_root, empty_context):
    tool = MoveFileTool()
    src_file = mock_fs_root / "src.txt"
    src_file.write_text("move me")

    dest_file = mock_fs_root / "dest.txt"

    result = tool.execute(
        empty_context, source=str(src_file), destination=str(dest_file)
    )
    assert "Successfully moved" in result["message"]
    assert not src_file.exists()
    assert dest_file.exists()
    assert dest_file.read_text() == "move me"


def test_move_file_dest_exists(mock_fs_root, empty_context):
    tool = MoveFileTool()
    src_file = mock_fs_root / "src.txt"
    src_file.write_text("move me")

    dest_file = mock_fs_root / "dest.txt"
    dest_file.write_text("existing")

    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(empty_context, source=str(src_file), destination=str(dest_file))

    assert exc_info.value.code == "already_exists"
    assert src_file.exists()  # Should not have been deleted


def test_delete_file_success(mock_fs_root, empty_context):
    tool = DeleteFileTool()
    test_file = mock_fs_root / "delete_me.txt"
    test_file.write_text("trash")

    result = tool.execute(empty_context, path=str(test_file))
    assert "Successfully deleted" in result["message"]
    assert not test_file.exists()


def test_delete_file_is_dir(mock_fs_root, empty_context):
    tool = DeleteFileTool()
    test_dir = mock_fs_root / "delete_dir"
    test_dir.mkdir()

    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(empty_context, path=str(test_dir))

    assert exc_info.value.code == "is_directory"
    assert test_dir.exists()


def test_capability_boundary_enforced(mock_fs_root, empty_context):
    tool = WriteFileTool()
    # Try to write outside the mock_fs_root
    outside_file = mock_fs_root.parent / "sneaky.txt"

    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(empty_context, path=str(outside_file), content="hack")

    assert exc_info.value.code == "permission_denied"


def test_write_sensitive_files_blocked(mock_fs_root, empty_context):
    tool = WriteFileTool()
    for name in (".gmail_token.json", "usage.db-wal", ".env", ".ssh/authorized_keys"):
        with pytest.raises(ActionExecutionError) as exc_info:
            tool.execute(empty_context, path=name, content="overwrite")
        assert exc_info.value.code == "permission_denied"
