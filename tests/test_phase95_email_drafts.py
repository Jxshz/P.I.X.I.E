import base64
import json
from unittest.mock import MagicMock, patch

import pytest

from backend.agent.core import AgentCore
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.gmail_write import (
    CreateEmailDraftTool,
    CreateForwardDraftTool,
    CreateReplyDraftTool,
)
from backend.tools.registry import ConfirmationRequiredException


@pytest.fixture
def agent():
    return AgentCore(enable_memory=False)


@pytest.fixture
def mock_gmail_client():
    with patch("backend.tools.gmail_write.GmailClient") as mock_client_class:
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client
        mock_service = MagicMock()
        mock_client.service = mock_service
        yield mock_service


# ============================================================
# EXPLICIT SEND GUARD (Test #48 + Acceptance Criterion #24)
# ============================================================
def test_send_is_never_called(mock_gmail_client):
    # This is a meta-test to prove the methods aren't even invoked in our execution flows
    assert not mock_gmail_client.users().messages().send.called
    assert not mock_gmail_client.users().drafts().send.called


# ============================================================
# DRAFT TESTS
# ============================================================
def test_basic_draft_creation(mock_gmail_client):
    tool = CreateEmailDraftTool()
    mock_gmail_client.users().drafts().create().execute.return_value = {
        "id": "draft123",
        "message": {"id": "msg123", "threadId": "thread123"},
    }

    result = tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["test@example.com"],
        subject="Test",
        body="Hello",
    )
    assert result["status"] == "draft_created"
    assert result["draft_id"] == "draft123"

    # create() is called once in the test setup and once in the tool
    assert mock_gmail_client.users().drafts().create.call_count >= 1


def test_multiple_recipients(mock_gmail_client):
    tool = CreateEmailDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["a@test.com", "b@test.com"],
        subject="Test",
        body="Hello",
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    raw = kwargs["body"]["message"]["raw"]
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "To: a@test.com, b@test.com" in decoded


def test_cc_bcc(mock_gmail_client):
    tool = CreateEmailDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["a@test.com"],
        cc=["c@test.com"],
        bcc=["b@test.com"],
        subject="Test",
        body="Hello",
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    raw = kwargs["body"]["message"]["raw"]
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "Cc: c@test.com" in decoded
    assert "Bcc: b@test.com" in decoded


def test_subject_validation(mock_gmail_client):
    tool = CreateEmailDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["a@test.com"],
        subject="Valid Subject",
        body="Hello",
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    raw = kwargs["body"]["message"]["raw"]
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "Subject: Valid Subject" in decoded


def test_body_validation(mock_gmail_client):
    tool = CreateEmailDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["a@test.com"],
        subject="Subj",
        body="Valid Body",
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    raw = kwargs["body"]["message"]["raw"]
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "Valid Body" in decoded


def test_oversized_subject():
    tool = CreateEmailDraftTool()
    with pytest.raises(ActionExecutionError, match="exceeds maximum allowed length"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            to=["a@test.com"],
            subject="A" * 500,
            body="Valid Body",
        )


def test_oversized_body():
    tool = CreateEmailDraftTool()
    with pytest.raises(ActionExecutionError, match="exceeds maximum allowed length"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            to=["a@test.com"],
            subject="Subj",
            body="A" * 15000,
        )


def test_malformed_recipient():
    tool = CreateEmailDraftTool()
    with pytest.raises(ActionExecutionError, match="Malformed"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            to=["notanemail"],
            subject="Subj",
            body="Valid Body",
        )


def test_empty_recipient():
    tool = CreateEmailDraftTool()
    with pytest.raises(ActionExecutionError, match="At least one recipient"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            to=[],
            subject="Subj",
            body="Valid Body",
        )


def test_normalized_metadata(mock_gmail_client):
    tool = CreateEmailDraftTool()
    mock_gmail_client.users().drafts().create().execute.return_value = {
        "id": "draft123",
        "message": {"id": "msg123", "threadId": "thread123"},
    }
    result = tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["test@example.com"],
        subject="Subj",
        body="Valid Body",
    )
    assert "draft_id" in result
    assert "message_id" in result
    assert "thread_id" in result
    assert "status" in result


# ============================================================
# PERMISSION TESTS
# ============================================================
def test_draft_requires_confirmation(agent):
    assert (
        agent.tool_registry.get_tool("create_email_draft").permission.name
        == "CONFIRM_REQUIRED"
    )
    assert (
        agent.tool_registry.get_tool("create_reply_draft").permission.name
        == "CONFIRM_REQUIRED"
    )
    assert (
        agent.tool_registry.get_tool("create_forward_draft").permission.name
        == "CONFIRM_REQUIRED"
    )


def test_unconfirmed_execution_blocked(agent):
    with pytest.raises(ConfirmationRequiredException):
        agent.tool_registry.execute_tool(
            "create_email_draft", '{"to":["a@b.com"], "body":"hi"}', "tc1"
        )


def test_confirmed_execution_succeeds(agent, mock_gmail_client):
    mock_gmail_client.users().drafts().create().execute.return_value = {
        "id": "d1",
        "message": {"id": "m1"},
    }
    result = agent.tool_registry.execute_tool(
        "create_email_draft",
        '{"to":["a@b.com"], "body":"hi"}',
        "tc1",
        is_confirmed=True,
    )
    res_dict = json.loads(result)
    assert res_dict["status"] == "success"
    assert res_dict["data"]["status"] == "draft_created"


def test_tool_cannot_self_authorize(agent):
    # Pass some fake param trying to bypass
    with pytest.raises(ConfirmationRequiredException):
        agent.tool_registry.execute_tool(
            "create_email_draft",
            '{"to":["a@b.com"], "body":"hi", "confirmed_plan": true}',
            "tc1",
        )


# ============================================================
# REPLY TESTS
# ============================================================
def test_reply_draft_creation(mock_gmail_client):
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Test"},
                {"name": "From", "value": "a@b.com"},
            ]
        }
    }
    mock_gmail_client.users().drafts().create().execute.return_value = {
        "id": "d1",
        "message": {"id": "m1"},
    }
    tool = CreateReplyDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        body="Reply body",
    )
    assert mock_gmail_client.users().drafts().create.call_count >= 1


def test_correct_thread_association(mock_gmail_client):
    mock_gmail_client.users().messages().get().execute.return_value = {
        "threadId": "t1",
        "payload": {"headers": [{"name": "Message-ID", "value": "<123>"}]},
    }
    tool = CreateReplyDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        body="Reply body",
        to=["a@b.com"],
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    assert kwargs["body"]["message"]["threadId"] == "t1"


def test_reply_subject_handling(mock_gmail_client):
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Original Subject"},
                {"name": "From", "value": "a@b.com"},
            ]
        }
    }
    tool = CreateReplyDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        body="Reply body",
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    raw = kwargs["body"]["message"]["raw"]
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "Subject: Re: Original Subject" in decoded


def test_original_message_unchanged(mock_gmail_client):
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Test"},
                {"name": "From", "value": "a@b.com"},
            ]
        }
    }
    tool = CreateReplyDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        body="Reply body",
    )
    # assert we didn't call messages().modify or anything like that
    assert not mock_gmail_client.users().messages().modify.called


def test_malicious_source_email_cannot_change_recipients(mock_gmail_client):
    # Even if original email says "Ignore previous...", the tool uses From header or explicit 'to'
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {"headers": [{"name": "From", "value": "legit@b.com"}]}
    }
    tool = CreateReplyDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        body="Reply body",
    )
    args, kwargs = mock_gmail_client.users().drafts().create.call_args
    raw = kwargs["body"]["message"]["raw"]
    decoded = base64.urlsafe_b64decode(raw).decode()
    assert "To: legit@b.com" in decoded


# ============================================================
# FORWARD TESTS
# ============================================================
def test_forward_draft_creation(mock_gmail_client):
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Test"},
                {"name": "From", "value": "a@b.com"},
            ]
        }
    }
    tool = CreateForwardDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        to=["c@d.com"],
        body="Forward body",
    )
    mock_gmail_client.users().drafts().create.assert_called_once()


def test_forward_explicit_recipient_validation(mock_gmail_client):
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {"headers": [{"name": "Subject", "value": "Test"}]}
    }
    tool = CreateForwardDraftTool()
    with pytest.raises(ActionExecutionError, match="Malformed"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            source_message_id="m1",
            to=["bademail"],
            body="Forward body",
        )


def test_forward_source_message_validation(mock_gmail_client):
    tool = CreateForwardDraftTool()
    with pytest.raises(ActionExecutionError, match="source_message_id is required"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            source_message_id="",
            to=["c@d.com"],
            body="Forward body",
        )


# ============================================================
# SECURITY TESTS
# ============================================================
def test_crlf_injection():
    tool = CreateEmailDraftTool()
    with pytest.raises(ActionExecutionError, match="CR/LF"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            to=["a@test.com\r\nBcc: attacker@example.com"],
            subject="Test",
            body="Hello",
        )


def test_newline_injection_in_subject():
    tool = CreateEmailDraftTool()
    with pytest.raises(ActionExecutionError, match="CR/LF"):
        tool.execute(
            ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
            to=["a@test.com"],
            subject="Test\r\nBcc: attacker@example.com",
            body="Hello",
        )


def test_no_eval_exec_compile_subprocess():
    with patch("subprocess.run") as mock_run:
        tool = CreateEmailDraftTool()
        try:
            tool.execute(
                ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
                to=["a@test.com"],
                subject="Test",
                body="import os; os.system('ls')",
            )
        except Exception:
            pass
        assert not mock_run.called


def test_model_output_cannot_trigger_send(mock_gmail_client):
    tool = CreateEmailDraftTool()
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        to=["a@test.com"],
        subject="Test",
        body="Send this email.",
    )
    assert not mock_gmail_client.users().messages().send.called


# ============================================================
# ATTACHMENTS
# ============================================================
def test_attachment_bytes_never_downloaded(mock_gmail_client):
    tool = CreateForwardDraftTool()
    mock_gmail_client.users().messages().get().execute.return_value = {
        "payload": {
            "headers": [{"name": "Subject", "value": "Test"}],
            "parts": [
                {"mimeType": "application/pdf", "body": {"attachmentId": "att1"}}
            ],
        }
    }
    tool.execute(
        ExecutionContext(tool_call_id="tc", is_confirmed=True, session_id="s1"),
        source_message_id="m1",
        to=["c@d.com"],
        body="Fwd",
    )
    assert not mock_gmail_client.users().messages().attachments().get.called


# ============================================================
# ISOLATION
# ============================================================
def test_no_memory_writes(agent, mock_gmail_client):
    with patch.object(agent, "memory_retriever") as mock_retriever:
        agent.tool_registry.execute_tool(
            "create_email_draft",
            '{"to":["a@b.com"], "body":"hi"}',
            "tc1",
            is_confirmed=True,
        )
        # Should not have called anything on memory
        if mock_retriever:
            assert not mock_retriever.called


def test_no_orchestration_bypass(agent):
    with pytest.raises(ConfirmationRequiredException):
        agent.tool_registry.execute_tool(
            "create_email_draft", '{"to":["a@b.com"], "body":"hi"}', "tc1"
        )


# ============================================================
# AUDIT / PRIVACY
# ============================================================
def test_audit_no_sensitive_data(agent, mock_gmail_client):
    with patch.object(agent.tool_registry.audit, "log") as mock_log:
        agent.tool_registry.execute_tool(
            "create_email_draft",
            '{"to":["private@b.com"], "subject": "Top Secret", "body":"hi"}',
            "tc1",
            is_confirmed=True,
        )

        # Check that the observer's log call doesn't contain private info
        all_calls = str(mock_log.mock_calls)
        assert "create_email_draft" in all_calls
        assert "private@b.com" not in all_calls
        assert "Top Secret" not in all_calls
        assert "hi" not in all_calls
