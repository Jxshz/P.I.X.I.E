#!/usr/bin/env python3
"""
Refreshes or re-authorizes Gmail OAuth2 credentials locally using InstalledAppFlow,
writes .gmail_token.json (0o600), and prints single-line JSON ready for Render's
GMAIL_TOKEN_JSON environment variable.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.integrations.gmail.auth import GmailAuthenticator
from backend.integrations.gmail.scopes import GMAIL_SCOPES


def refresh_gmail_token(
    *,
    token_path: str | Path | None = None,
    env_path: str | Path | None = None,
) -> str:
    """Runs InstalledAppFlow, saves .gmail_token.json, and returns single-line JSON."""
    resolved_env = Path(env_path) if env_path else REPO_ROOT / ".env"
    if resolved_env.exists():
        load_dotenv(dotenv_path=resolved_env)

    target_token_path = str(token_path or (REPO_ROOT / ".gmail_token.json"))
    authenticator = GmailAuthenticator(token_path=target_token_path)
    client_config = authenticator._get_client_config()

    flow = InstalledAppFlow.from_client_config(client_config, GMAIL_SCOPES)
    creds = flow.run_local_server(port=0)
    authenticator._loaded_from_env = False
    authenticator._save_credentials(creds)

    parsed = json.loads(creds.to_json())
    return json.dumps(parsed, separators=(",", ":"))


def main() -> int:
    try:
        single_line_json = refresh_gmail_token()
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("Saved Gmail OAuth token to .gmail_token.json (mode 0600).")
    print("Paste the following value into Render -> GMAIL_TOKEN_JSON:")
    print(single_line_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
