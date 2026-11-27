from base64 import urlsafe_b64encode
from unittest.mock import MagicMock, patch

from backend.integrations.gmail.parser import EmailParser, SafeHTMLParser
from backend.tools.execution import ExecutionContext
from backend.tools.gmail_read import GetEmailThreadTool, GetEmailTool, ReadEmailsTool


def test_safe_html_parser():
    html = (
        "<html><body><h1>Hello</h1><script>alert(1);</script><p>World</p></body></html>"
    )
    parser = SafeHTMLParser()
    parser.feed(html)
    text = parser.get_text()

    # Scripts shouldn't be executed, but their text might be present.
    # The key is that HTML tags are stripped.
    assert "<h1>" not in text
    assert "<script>" not in text
    assert "Hello alert(1); World" == text or "Helloalert(1);World" in text.replace(
        " ", ""
    )


def test_email_parser_decode():
    encoded = urlsafe_b64encode(b"Test Body").decode("utf-8")
    payload = {"body": {"data": encoded}}
    assert EmailParser._decode_body(payload) == "Test Body"


def test_email_parser_max_body():
    long_text = "A" * 6000
    encoded = urlsafe_b64encode(long_text.encode("utf-8")).decode("utf-8")

    msg_data = {
        "id": "1",
        "payload": {"mimeType": "text/plain", "body": {"data": encoded}},
    }

    parsed = EmailParser.parse_message(msg_data)
    assert len(parsed["body_text"]) <= EmailParser.MAX_BODY_CHARS + 50
    assert "[TRUNCATED]" in parsed["body_text"]


def test_email_parser_multipart():
    html_body = urlsafe_b64encode(b"<p>HTML Content</p>").decode("utf-8")
    text_body = urlsafe_b64encode(b"Plain Content").decode("utf-8")

    msg_data = {
        "id": "1",
        "payload": {
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/html", "body": {"data": html_body}},
                {"mimeType": "text/plain", "body": {"data": text_body}},
            ],
        },
    }

    parsed = EmailParser.parse_message(msg_data)
    assert parsed["body_text"] == "Plain Content"


@patch("backend.tools.gmail_read.GmailClient")
def test_read_emails_tool(MockGmailClient):
    mock_service = MagicMock()
    MockGmailClient.return_value.service = mock_service

    # Mock list
    mock_service.users().messages().list().execute.return_value = {
        "messages": [{"id": "msg1"}],
        "nextPageToken": "token123",
    }

    # Mock get
    mock_service.users().messages().get().execute.return_value = {
        "id": "msg1",
        "snippet": "Test snippet",
        "payload": {
            "headers": [{"name": "Subject", "value": "Test Subj"}],
            "mimeType": "text/plain",
            "body": {"data": urlsafe_b64encode(b"Hello World").decode("utf-8")},
        },
    }

    tool = ReadEmailsTool()
    ctx = ExecutionContext("session1", is_confirmed=True)
    result = tool.execute(ctx, max_results=1)

    assert len(result["messages"]) == 1
    assert result["messages"][0]["subject"] == "Test Subj"
    assert result["messages"][0]["body_text"] == "Hello World"
    assert result["next_page_token"] == "token123"


@patch("backend.tools.gmail_read.GmailClient")
def test_get_email_tool(MockGmailClient):
    mock_service = MagicMock()
    MockGmailClient.return_value.service = mock_service

    mock_service.users().messages().get().execute.return_value = {
        "id": "msg1",
        "payload": {
            "headers": [{"name": "From", "value": "test@example.com"}],
            "mimeType": "text/plain",
            "body": {"data": urlsafe_b64encode(b"Email content").decode("utf-8")},
        },
    }

    tool = GetEmailTool()
    ctx = ExecutionContext("session1", is_confirmed=True)
    result = tool.execute(ctx, message_id="msg1")

    assert result["from"] == "test@example.com"
    assert result["body_text"] == "Email content"


@patch("backend.tools.gmail_read.GmailClient")
def test_get_email_thread_tool(MockGmailClient):
    mock_service = MagicMock()
    MockGmailClient.return_value.service = mock_service

    mock_service.users().threads().get().execute.return_value = {
        "id": "thread1",
        "messages": [
            {
                "id": "msg1",
                "payload": {
                    "mimeType": "text/plain",
                    "body": {"data": urlsafe_b64encode(b"Msg 1").decode("utf-8")},
                },
            },
            {
                "id": "msg2",
                "payload": {
                    "mimeType": "text/plain",
                    "body": {"data": urlsafe_b64encode(b"Msg 2").decode("utf-8")},
                },
            },
        ],
    }

    tool = GetEmailThreadTool()
    ctx = ExecutionContext("session1", is_confirmed=True)
    result = tool.execute(ctx, thread_id="thread1")

    assert result["thread_id"] == "thread1"
    assert result["message_count"] == 2
    assert result["messages"][0]["body_text"] == "Msg 1"
    assert result["messages"][1]["body_text"] == "Msg 2"
