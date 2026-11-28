import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from backend.security.passcode import verify_salted_sha256_hash
from scripts import generate_passcode_hash

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_and_dockerfile_blueprint():
    root_req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    backend_req = (ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")

    for pkg in (
        "fastapi",
        "uvicorn",
        "websockets",
        "groq",
        "pydantic",
        "python-dotenv",
        "libsql-experimental",
    ):
        assert pkg in root_req
        assert pkg in backend_req

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert "COPY requirements.txt" in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile
    assert "uvicorn backend.main:app" in dockerfile
    assert "--host 0.0.0.0" in dockerfile
    assert "--port ${PORT:-8000}" in dockerfile
    assert "--workers 1" in dockerfile


def test_render_yaml_blueprint_structure():
    raw = (ROOT / "render.yaml").read_text(encoding="utf-8")
    lines = raw.splitlines()
    assert lines[0] == "services:"
    assert "name: pixie-core-brain" in raw
    assert "runtime: docker" in raw
    assert "dockerfilePath: ./Dockerfile" in raw
    assert "plan: free" in raw
    assert "healthCheckPath: /health" in raw

    required_sync_false_keys = (
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "PIXIE_API_TOKEN",
        "PIXIE_PASSCODE_HASH",
        "PIXIE_ALLOWED_ORIGINS",
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
    )
    for key in required_sync_false_keys:
        assert f"- key: {key}" in raw
        section = raw.split(f"- key: {key}", 1)[1].split("- key:", 1)[0]
        assert "sync: false" in section, f"{key} must specify sync: false"


def test_generate_passcode_hash_helper(capsys):
    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("getpass.getpass", return_value="my-cloud-pin-99"),
    ):
        rc = generate_passcode_hash.main()
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("PIXIE_PASSCODE_HASH=sha256$")
    generated_hash = out.split("=", 1)[1]
    assert verify_salted_sha256_hash("my-cloud-pin-99", generated_hash) is True
    assert verify_salted_sha256_hash("wrong", generated_hash) is False

    with (
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("getpass.getpass", return_value="   "),
    ):
        rc_empty = generate_passcode_hash.main()
    assert rc_empty == 1

    # Also verify standalone script invocation without PYTHONPATH=.
    proc_empty = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_passcode_hash.py")],
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty.returncode == 1

    proc_ok = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate_passcode_hash.py")],
        input="piped-pin-77\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0
    line = proc_ok.stdout.strip()
    assert line.startswith("PIXIE_PASSCODE_HASH=sha256$")
    assert verify_salted_sha256_hash("piped-pin-77", line.split("=", 1)[1]) is True
