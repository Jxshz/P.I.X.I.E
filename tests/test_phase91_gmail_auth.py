import json
import os
import stat
from unittest.mock import MagicMock, patch

import pytest

from backend.integrations.gmail.auth import GmailAuthenticator
from backend.integrations.gmail.client import GmailClient
from backend.integrations.gmail.scopes import GMAIL_SCOPES


@pytest.fixture
def mock_env():
    with patch.dict(
        os.environ,
        {
            "GMAIL_CLIENT_ID": "mock_client_id",
            "GMAIL_CLIENT_SECRET": "mock_client_secret",
        },
    ):
        yield


def test_gmail_authenticator_missing_env():
    """Ensure ValueError is raised if env vars are missing."""
    with patch.dict(os.environ, {}, clear=True):
        auth = GmailAuthenticator(token_path="dummy.json")
        with pytest.raises(ValueError, match="must be set in the environment"):
            auth._get_client_config()


def test_gmail_authenticator_client_config(mock_env):
    """Ensure client config is built correctly from env vars."""
    auth = GmailAuthenticator(token_path="dummy.json")
    config = auth._get_client_config()

    assert config["installed"]["client_id"] == "mock_client_id"
    assert config["installed"]["client_secret"] == "mock_client_secret"


@patch("backend.integrations.gmail.auth.InstalledAppFlow")
def test_gmail_authenticator_new_login(mock_installed_app_flow, mock_env, tmp_path):
    """Test the flow when no token exists and a new login is required."""
    token_file = tmp_path / ".gmail_token.json"
    auth = GmailAuthenticator(token_path=str(token_file))

    # Mock the flow and credentials
    mock_flow_instance = MagicMock()
    mock_installed_app_flow.from_client_config.return_value = mock_flow_instance

    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_creds.to_json.return_value = '{"token": "mock_token"}'

    mock_flow_instance.run_local_server.return_value = mock_creds

    # Execute
    creds = auth.get_credentials()

    # Verify
    assert creds == mock_creds
    mock_installed_app_flow.from_client_config.assert_called_once()
    mock_flow_instance.run_local_server.assert_called_once_with(port=0)

    # Check that file was created and permissions are restrictive
    assert token_file.exists()
    assert token_file.read_text(encoding="utf-8") == '{"token": "mock_token"}'

    if hasattr(os, "stat"):
        st_mode = os.stat(token_file).st_mode
        # Permissions should be exactly 0o600 for the file part
        assert stat.S_IMODE(st_mode) == 0o600


def test_gmail_authenticator_load_existing_token(mock_env, tmp_path):
    """Test loading an existing, valid token."""
    token_file = tmp_path / ".gmail_token.json"
    token_data = {
        "token": "valid_token",
        "refresh_token": "refresh_token",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "mock_client_id",
        "client_secret": "mock_client_secret",
        "scopes": GMAIL_SCOPES,
    }
    token_file.write_text(json.dumps(token_data), encoding="utf-8")
    token_file.chmod(0o600)

    auth = GmailAuthenticator(token_path=str(token_file))

    with patch("backend.integrations.gmail.auth.Credentials") as mock_creds_cls:
        mock_creds_instance = MagicMock()
        mock_creds_instance.valid = True
        mock_creds_cls.from_authorized_user_info.return_value = mock_creds_instance

        creds = auth.get_credentials()

        assert creds == mock_creds_instance
        mock_creds_cls.from_authorized_user_info.assert_called_once_with(
            token_data, GMAIL_SCOPES
        )


def test_gmail_authenticator_refresh_token(mock_env, tmp_path):
    """Test refreshing an expired token."""
    token_file = tmp_path / ".gmail_token.json"
    token_data = {
        "token": "expired_token",
        "refresh_token": "refresh_token",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "mock_client_id",
        "client_secret": "mock_client_secret",
        "scopes": GMAIL_SCOPES,
    }
    token_file.write_text(json.dumps(token_data), encoding="utf-8")

    auth = GmailAuthenticator(token_path=str(token_file))

    with patch("backend.integrations.gmail.auth.Credentials") as mock_creds_cls:
        mock_creds_instance = MagicMock()
        mock_creds_instance.valid = False
        mock_creds_instance.expired = True
        mock_creds_instance.refresh_token = "refresh_token"
        mock_creds_instance.to_json.return_value = '{"token": "new_token"}'

        mock_creds_cls.from_authorized_user_info.return_value = mock_creds_instance

        with patch("backend.integrations.gmail.auth.Request") as mock_request:
            creds = auth.get_credentials()

            # Should have refreshed
            mock_creds_instance.refresh.assert_called_once()
            assert creds == mock_creds_instance

            # File should have been updated with new token json
            assert token_file.read_text(encoding="utf-8") == '{"token": "new_token"}'


@patch("backend.integrations.gmail.client.build")
def test_gmail_client(mock_build, mock_env):
    """Test the GmailClient abstraction."""
    mock_auth = MagicMock()
    mock_creds = MagicMock()
    mock_auth.get_credentials.return_value = mock_creds

    client = GmailClient(authenticator=mock_auth)
    service = client.service

    mock_auth.get_credentials.assert_called_once()
    mock_build.assert_called_once_with("gmail", "v1", credentials=mock_creds)
    assert service == mock_build.return_value
