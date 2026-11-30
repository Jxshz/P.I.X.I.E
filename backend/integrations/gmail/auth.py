"""
OAuth 2.0 flow abstraction for Gmail API.
Ensures tokens are managed securely without polluting application memory.
"""

import json
import os
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .scopes import GMAIL_SCOPES


class GmailReauthRequiredError(Exception):
    """Raised when Gmail OAuth credentials are expired or revoked (invalid_grant)."""


class GmailNotConfiguredError(Exception):
    """Raised when Gmail OAuth credentials or tokens are missing on the server."""


class GmailAuthenticator:
    """Manages the lifecycle of Gmail OAuth2 credentials securely."""

    def __init__(self, token_path: str = ".gmail_token.json"):
        # We store the token in the root of the project to isolate from SQLite state
        self.token_path = Path(token_path).resolve()
        self._loaded_from_env = False

    def _get_client_config(self) -> dict:
        """Constructs the client config from environment variables."""
        client_id = os.getenv("GMAIL_CLIENT_ID")
        client_secret = os.getenv("GMAIL_CLIENT_SECRET")

        if not client_id or not client_secret:
            raise ValueError(
                "GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET must be set in the environment."
            )

        return {
            "installed": {
                "client_id": client_id,
                "project_id": "pixie-gmail-integration",
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                "client_secret": client_secret,
                "redirect_uris": ["http://localhost"],
            }
        }

    def _load_credentials_from_env(self) -> Credentials | None:
        """Loads authorized user credentials directly from GMAIL_TOKEN_JSON."""
        raw_token_json = os.getenv("GMAIL_TOKEN_JSON", "").strip()
        if not raw_token_json:
            return None
        try:
            creds_data = json.loads(raw_token_json)
            if not isinstance(creds_data, dict):
                return None
            creds = Credentials.from_authorized_user_info(creds_data, GMAIL_SCOPES)
            self._loaded_from_env = True
            return creds
        except Exception:
            return None

    def _load_credentials(self) -> Credentials | None:
        """Loads existing credentials from local disk or GMAIL_TOKEN_JSON env var."""
        self._loaded_from_env = False
        if self.token_path.exists():
            try:
                # Enforce file permissions check (skip on Windows, but this is a macOS target)
                if hasattr(os, "stat"):
                    st_mode = os.stat(self.token_path).st_mode
                    # Check if others have read/write/execute permissions (0o077)
                    if st_mode & 0o077:
                        # Log a warning or automatically fix it. Let's fix it.
                        self.token_path.chmod(0o600)

                with open(self.token_path, "r", encoding="utf-8") as f:
                    creds_data = json.load(f)
                    return Credentials.from_authorized_user_info(
                        creds_data, GMAIL_SCOPES
                    )
            except Exception:
                pass

        return self._load_credentials_from_env()

    def _save_credentials(self, creds: Credentials) -> None:
        """Saves the credentials to the secure local file with restrictive permissions."""
        try:
            with open(self.token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())

            # Enforce 0o600 permissions so only the owner can read/write the token
            if hasattr(os, "chmod"):
                self.token_path.chmod(0o600)
        except OSError:
            if not self._loaded_from_env:
                raise

    def has_configured_credentials(self) -> bool:
        """Returns True if Gmail OAuth credentials exist locally or in GMAIL_TOKEN_JSON."""
        return self._load_credentials() is not None

    @staticmethod
    def _is_headless_server() -> bool:
        return bool(os.getenv("RENDER")) or (
            os.getenv("PIXIE_HEADLESS", "").strip().lower() in ("1", "true", "yes")
        )

    def get_credentials(self) -> Credentials:
        """
        Retrieves valid Gmail credentials.
        Refreshes them if expired. Initiates the OAuth flow if they don't exist.
        """
        creds = self._load_credentials()

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except RefreshError as exc:
                    raise GmailReauthRequiredError(
                        "Gmail OAuth token expired or revoked (invalid_grant). Run scripts/refresh_gmail_token.py to re-authenticate."
                    ) from exc
            else:
                if self._is_headless_server():
                    raise GmailNotConfiguredError(
                        "Gmail is not connected on this server because Gmail OAuth credentials or tokens are missing. "
                        "Run scripts/refresh_gmail_token.py locally and set GMAIL_TOKEN_JSON."
                    )
                client_config = self._get_client_config()
                flow = InstalledAppFlow.from_client_config(client_config, GMAIL_SCOPES)
                # Run local server on port 0 to find a free port
                try:
                    creds = flow.run_local_server(port=0)
                except OSError as exc:
                    raise GmailNotConfiguredError(
                        "Gmail is not connected on this server and interactive OAuth could not run. "
                        "Run scripts/refresh_gmail_token.py locally and set GMAIL_TOKEN_JSON."
                    ) from exc

            # Save refreshed/new credentials (tolerating read-only cloud disks when loaded from env)
            self._save_credentials(creds)

        return creds
