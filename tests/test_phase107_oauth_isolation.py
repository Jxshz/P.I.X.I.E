import os

import pytest

from backend.integrations.gmail.auth import GmailAuthenticator


def test_oauth_isolation():
    """
    Proves that an automated test execution cannot reach real Gmail OAuth.
    The global isolation fixture in conftest.py will clear the environment variables,
    so GmailAuthenticator will raise ValueError immediately.
    Even if env vars were present, run_local_server is patched to raise RuntimeError.
    """
    auth = GmailAuthenticator(token_path="dummy_does_not_exist.json")
    with pytest.raises(ValueError, match="must be set in the environment"):
        auth.get_credentials()

    # Also test the fallback RuntimeError directly
    os.environ["GMAIL_CLIENT_ID"] = "mock_client_id"
    os.environ["GMAIL_CLIENT_SECRET"] = "mock_client_secret"

    with pytest.raises(
        RuntimeError,
        match="Real OAuth browser flow triggered during automated tests!",
    ):
        auth.get_credentials()

    # Cleanup
    os.environ.pop("GMAIL_CLIENT_ID", None)
    os.environ.pop("GMAIL_CLIENT_SECRET", None)
