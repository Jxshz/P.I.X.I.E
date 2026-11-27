"""
Gmail API client abstraction.
Provides a clean interface for interaction without exposing raw credentials.
"""

from typing import Any

from googleapiclient.discovery import build

from .auth import GmailAuthenticator


class GmailClient:
    """Provides structured access to the Gmail API."""

    def __init__(self, authenticator: GmailAuthenticator = None):
        self.authenticator = authenticator or GmailAuthenticator()
        self._service = None

    @property
    def service(self) -> Any:
        """Lazy-loads and returns the authenticated Gmail service object."""
        if self._service is None:
            creds = self.authenticator.get_credentials()
            self._service = build("gmail", "v1", credentials=creds)
        return self._service
