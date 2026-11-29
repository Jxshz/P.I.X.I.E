import os
from pathlib import Path

import pytest

from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.filesystem_read import (
    GetFileMetadataTool,
    GrabFileTool,
    ListDirectoryTool,
    ReadFileTool,
    SearchFilesTool,
    get_allowed_root,
    resolve_and_validate_path,
)


# Fixture to mock the allowed root to a temporary directory
@pytest.fixture
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def context():
    return ExecutionContext(tool_call_id="test", is_confirmed=False)


def test_resolve_and_validate_path_valid(isolated_root):
    # Create a real file
    test_file = isolated_root / "test.txt"
    test_file.touch()

    # Relative path should resolve
    res1 = resolve_and_validate_path("test.txt")
    assert res1 == test_file

    # Absolute path within root should resolve
    res2 = resolve_and_validate_path(str(test_file))
    assert res2 == test_file


def test_resolve_and_validate_path_traversal(isolated_root):
    with pytest.raises(ActionExecutionError) as exc:
        resolve_and_validate_path("../outside.txt")
    assert "permission_denied" in exc.value.code

    with pytest.raises(ActionExecutionError):
        resolve_and_validate_path("/etc/passwd")


def test_resolve_symlink_escape(isolated_root):
    escape_link = isolated_root / "escape"
    try:
        # Create a symlink pointing to /etc
        os.symlink("/etc", escape_link)
    except OSError:
        pytest.skip("Symlink creation requires privileges or unsupported on this OS")

    with pytest.raises(ActionExecutionError):
        resolve_and_validate_path("escape")


def test_list_directory_tool(isolated_root, context):
    (isolated_root / "test1.txt").touch()
    (isolated_root / "dir1").mkdir()
    (isolated_root / ".hidden").touch()

    tool = ListDirectoryTool()

    # Default without hidden
    res = tool.execute(context, path="")
    assert res["truncated"] is False
    assert res["total_count"] == len(res["entries"])
    names = [e["name"] for e in res["entries"]]
    assert "test1.txt" in names
    assert "dir1" in names
    assert ".hidden" not in names

    # With hidden
    res_hidden = tool.execute(context, path="", include_hidden=True)
    assert res_hidden["truncated"] is False
    assert res_hidden["total_count"] == res["total_count"] + 1
    names_hidden = [e["name"] for e in res_hidden["entries"]]
    assert ".hidden" in names_hidden


def test_list_directory_sorts_newest_mtime_and_caps_25(isolated_root, context):
    camera = isolated_root / "Camera"
    camera.mkdir()
    base_ts = 1_700_000_000
    for idx in range(40):
        p = camera / f"IMG_{idx:04d}.jpg"
        p.write_bytes(b"img")
        os.utime(p, (base_ts + idx * 10, base_ts + idx * 10))

    tool = ListDirectoryTool()
    res = tool.execute(context, path="Camera")
    assert res["total_count"] == 40
    assert res["truncated"] is True
    assert len(res["entries"]) == 25
    assert res["entries"][0]["name"] == "IMG_0039.jpg"
    assert res["entries"][-1]["name"] == "IMG_0015.jpg"

    grab = GrabFileTool()
    latest_res = grab.execute(context, path="Camera", latest=True, pattern="photo")
    assert latest_res["attachment"]["filename"] == "IMG_0039.jpg"


def test_get_file_metadata_tool(isolated_root, context):
    f = isolated_root / "test.txt"
    f.write_text("hello")

    tool = GetFileMetadataTool()
    res = tool.execute(context, path="test.txt")

    assert res["name"] == "test.txt"
    assert res["type"] == "file"
    assert res["size"] == 5
    assert res["extension"] == ".txt"


def test_read_file_tool(isolated_root, context):
    f = isolated_root / "test.txt"
    f.write_text("hello world")

    tool = ReadFileTool()
    res = tool.execute(context, path="test.txt")
    assert res == "hello world"


def test_read_file_binary_rejection(isolated_root, context):
    f = isolated_root / "bin.dat"
    f.write_bytes(b"hello\x00world")

    tool = ReadFileTool()
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context, path="bin.dat")
    assert "binary_file" in exc.value.code


def test_read_file_truncation(isolated_root, context):
    f = isolated_root / "large.txt"
    # Create file slightly larger than max size
    tool = ReadFileTool()
    f.write_text("a" * (tool.MAX_FILE_SIZE + 100))

    res = tool.execute(context, path="large.txt")
    assert res.startswith("a" * tool.MAX_FILE_SIZE)
    assert "[TRUNCATED" in res
    assert len(res) > tool.MAX_FILE_SIZE


def test_search_files_tool(isolated_root, context):
    (isolated_root / "foo.txt").touch()
    (isolated_root / "bar").mkdir()
    (isolated_root / "bar" / "foo2.txt").touch()
    (isolated_root / "bar" / "baz.log").touch()

    tool = SearchFilesTool()
    res = tool.execute(context, path="", query=r"foo.*\.txt")

    results = res["results"]
    assert len(results) == 2
    assert "foo.txt" in results
    # Because to_relative_path returns string with os separator
    assert str(Path("bar") / "foo2.txt") in results


def test_search_files_cancellation(isolated_root, context):
    # Cancel the event before starting
    context.cancel_event.set()

    tool = SearchFilesTool()
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context, path="", query=".*")
    assert "cancelled" in exc.value.code


def test_sensitive_file_policy(isolated_root, context):
    sensitive_files = [
        ".env",
        ".env.local",
        ".env.production",
        ".gmail_token.json",
        "credentials.json",
        "secret.txt",
        "private.pem",
        "private.key",
        "test.db",
        "test.db-wal",
        "test.db-shm",
        "test.sqlite",
        "test.sqlite3",
        "test.sqlite-wal",
    ]

    # Create sensitive files
    for name in sensitive_files:
        (isolated_root / name).write_text("secret")

    # Create sensitive directory files
    sensitive_dir_files = [
        ".git/config",
        ".ssh/id_rsa",
        ".aws/credentials",
        ".gnupg/secring.gpg",
    ]
    for rel in sensitive_dir_files:
        p = isolated_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("secret")

    # Create non-sensitive file
    (isolated_root / "public.txt").write_text("public")

    read_tool = ReadFileTool()
    search_tool = SearchFilesTool()

    # Verify rejection for read
    for name in sensitive_files + sensitive_dir_files:
        with pytest.raises(ActionExecutionError) as exc:
            read_tool.execute(context, path=name)
        assert "restricted by the sensitive file policy" in str(exc.value)

    # Verify non-sensitive is readable
    assert read_tool.execute(context, path="public.txt") == "public"

    # Verify rejection for search
    res = search_tool.execute(context, path="", query=".*", include_hidden=True)
    results = res["results"]
    for name in sensitive_files + sensitive_dir_files:
        assert name not in results
    assert "public.txt" in results


def test_sensitive_home_dirs_blocked_when_home_is_root(tmp_path, monkeypatch, context):
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PIXIE_ALLOWED_FS_ROOT", str(fake_home))

    for sens_dir in (".ssh", ".aws", ".gnupg"):
        d = fake_home / sens_dir
        d.mkdir()
        (d / "secret_item").write_text("keydata")

    read_tool = ReadFileTool()
    for sens_dir in (".ssh", ".aws", ".gnupg"):
        with pytest.raises(ActionExecutionError) as exc:
            read_tool.execute(context, path=f"{sens_dir}/secret_item")
        assert exc.value.code == "permission_denied"


def test_default_allowed_root_uses_pixie_workspace(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("PIXIE_ALLOWED_FS_ROOT", raising=False)

    root = get_allowed_root()
    expected = (fake_home / "Documents" / "PIXIE_Workspace").resolve()
    assert root == expected
    assert root.exists() and root.is_dir()


def test_search_depth_bound(isolated_root, context):
    tool = SearchFilesTool()

    # Create nested directories up to MAX_DEPTH + 2
    current_dir = isolated_root
    for i in range(tool.MAX_DEPTH + 2):
        dir_name = f"depth_{i}"
        current_dir = current_dir / dir_name
        current_dir.mkdir()
        (current_dir / f"file_{i}.txt").touch()

    res = tool.execute(context, path="", query="file_.*\\.txt")
    results = res["results"]

    # Files up to MAX_DEPTH - 1 should be found
    # e.g. depth_0/file_0.txt is at depth 0
    # depth_0/depth_1/.../depth_4/file_4.txt is at depth 4
    # depth_0/.../depth_5/file_5.txt is at depth 5 (should NOT be found)

    # We expect files from 0 to MAX_DEPTH - 1
    found_indices = []
    for r in results:
        # Extract the index from filename
        import re

        m = re.search(r"file_(\d+)\.txt", r)
        if m:
            found_indices.append(int(m.group(1)))

    assert len(found_indices) > 0
    for idx in found_indices:
        assert idx < tool.MAX_DEPTH

    assert tool.MAX_DEPTH not in found_indices
    assert tool.MAX_DEPTH + 1 not in found_indices
