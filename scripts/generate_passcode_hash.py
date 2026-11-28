#!/usr/bin/env python3
"""
Generates a salted SHA-256 PIXIE_PASSCODE_HASH for Render or .env configuration.
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.security.passcode import hash_passcode


def generate_hash_line(passcode: str) -> str:
    cleaned = passcode.strip()
    if not cleaned:
        raise ValueError("Passcode cannot be empty.")
    return f"PIXIE_PASSCODE_HASH={hash_passcode(cleaned)}"


def main() -> int:
    try:
        if sys.stdin.isatty():
            passcode = getpass.getpass("Enter P.I.X.I.E. passcode: ")
        else:
            passcode = sys.stdin.readline().rstrip("\r\n")
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.", file=sys.stderr)
        return 1

    try:
        line = generate_hash_line(passcode)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
