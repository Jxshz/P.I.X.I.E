from typing import Any, NoReturn

from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from backend.integrations.gmail.auth import (
    GmailNotConfiguredError,
    GmailReauthRequiredError,
)
from backend.integrations.gmail.client import GmailClient
from backend.integrations.gmail.parser import EmailParser
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.permissions import PermissionLevel


def is_gmail_reauth_error(exc: Exception) -> bool:
    """Returns True when an exception indicates expired/revoked Gmail OAuth credentials."""
    msg = str(exc or "").lower()
    return (
        isinstance(exc, (GmailReauthRequiredError, RefreshError))
        or "invalid_grant" in msg
        or "token has been expired or revoked" in msg
    )


def is_gmail_not_configured_error(exc: Exception) -> bool:
    """Returns True when Gmail OAuth credentials or tokens are not configured."""
    msg = str(exc or "").lower()
    return (
        isinstance(exc, GmailNotConfiguredError)
        or "gmail is not connected" in msg
        or "must be set in the environment" in msg
        or "could not locate runnable browser" in msg
    )


def _handle_gmail_error(e: Exception) -> str:
    """Normalizes provider failures."""
    if is_gmail_reauth_error(e):
        return (
            "Gmail OAuth token expired or revoked. Please run scripts/refresh_gmail_token.py "
            "and update GMAIL_TOKEN_JSON."
        )
    if is_gmail_not_configured_error(e):
        return (
            "Gmail is not connected on this server because Gmail credentials or tokens are missing. "
            "Run scripts/refresh_gmail_token.py locally and set GMAIL_TOKEN_JSON to connect Gmail."
        )
    if isinstance(e, HttpError):
        if e.resp.status in (401, 403):
            return f"Authentication or permission error: {e.reason}"
        elif e.resp.status == 404:
            return f"Resource not found: {e.reason}"
        elif e.resp.status == 429:
            return "Rate limit exceeded. Try again later."
        else:
            return f"Gmail API error: {e.reason}"
    return str(e)


def raise_gmail_execution_error(e: Exception) -> NoReturn:
    """Raises ActionExecutionError with gmail_reauth_required, gmail_not_configured, or gmail_api_error."""
    if is_gmail_reauth_error(e):
        raise ActionExecutionError(
            "gmail_reauth_required", _handle_gmail_error(e)
        ) from e
    if is_gmail_not_configured_error(e):
        raise ActionExecutionError(
            "gmail_not_configured", _handle_gmail_error(e)
        ) from e
    raise ActionExecutionError("gmail_api_error", _handle_gmail_error(e)) from e


class ReadEmailsTool(BaseTool):
    name = "read_emails"
    description = "Retrieves a bounded list of recent emails from the Gmail inbox."
    permission = PermissionLevel.SAFE

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "max_results": {
                    "type": "integer",
                    "description": "Number of emails to retrieve. Default is 10, max is 50.",
                },
                "page_token": {
                    "type": "string",
                    "description": "Optional token for retrieving the next page of results.",
                },
            },
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        max_results = min(kwargs.get("max_results", 10), 50)
        page_token = kwargs.get("page_token")

        try:
            client = GmailClient()
            service = client.service

            request = (
                service.users()
                .messages()
                .list(userId="me", maxResults=max_results, pageToken=page_token)
            )
            response = request.execute()

            messages = response.get("messages", [])
            next_page_token = response.get("nextPageToken")

            # Fetch details for each message to get snippet and metadata
            parsed_messages = []
            for msg in messages:
                msg_id = msg["id"]
                msg_detail = (
                    service.users()
                    .messages()
                    .get(
                        userId="me",
                        id=msg_id,
                        format="metadata",
                        metadataHeaders=["From", "To", "Subject", "Date"],
                    )
                    .execute()
                )

                parsed_messages.append(EmailParser.parse_message(msg_detail))

            return {"messages": parsed_messages, "next_page_token": next_page_token}

        except Exception as e:
            raise_gmail_execution_error(e)


class GetEmailTool(BaseTool):
    name = "get_email"
    description = "Retrieves the full content and metadata of a specific email by ID."
    permission = PermissionLevel.SAFE

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "The unique ID of the email message.",
                }
            },
            "required": ["message_id"],
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        message_id = kwargs.get("message_id")

        if not message_id:
            raise ActionExecutionError("invalid_arguments", "message_id is required.")

        try:
            client = GmailClient()
            service = client.service

            # Retrieve full message
            response = (
                service.users()
                .messages()
                .get(userId="me", id=message_id, format="full")
                .execute()
            )

            parsed_message = EmailParser.parse_message(response)
            return parsed_message

        except Exception as e:
            raise_gmail_execution_error(e)


class GetEmailThreadTool(BaseTool):
    name = "get_email_thread"
    description = "Retrieves an entire email thread chronologically."
    permission = PermissionLevel.SAFE

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "The unique ID of the email thread.",
                }
            },
            "required": ["thread_id"],
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        thread_id = kwargs.get("thread_id")

        if not thread_id:
            raise ActionExecutionError("invalid_arguments", "thread_id is required.")

        try:
            client = GmailClient()
            service = client.service

            response = (
                service.users().threads().get(userId="me", id=thread_id).execute()
            )

            messages = response.get("messages", [])

            # Bound thread size to 20 messages maximum to prevent context bloat
            if len(messages) > 20:
                messages = messages[-20:]  # Keep 20 most recent

            parsed_thread = [EmailParser.parse_message(m) for m in messages]

            return {
                "thread_id": thread_id,
                "message_count": len(parsed_thread),
                "messages": parsed_thread,
            }

        except Exception as e:
            raise_gmail_execution_error(e)


class SearchEmailsTool(BaseTool):
    name = "search_emails"
    description = (
        "Searches the Gmail inbox using a query string and returns bounded metadata."
    )
    permission = PermissionLevel.SAFE

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query (e.g., 'from:alice', 'subject:meeting').",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Number of emails to retrieve. Default is 10, max is 50.",
                },
                "page_token": {
                    "type": "string",
                    "description": "Optional token for retrieving the next page of results.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        query = kwargs.get("query")
        if not query or not isinstance(query, str):
            raise ActionExecutionError(
                "invalid_arguments", "query must be a non-empty string."
            )

        # SEARCH BOUNDARY: Hard constraint on query length to prevent unbounded API execution
        if len(query) > 500:
            raise ActionExecutionError(
                "invalid_arguments",
                "query exceeds maximum allowed length of 500 characters.",
            )

        max_results_param = kwargs.get("max_results", 10)
        # Strict validation: reject out-of-bounds rather than silently clamping, per instructions.
        if (
            not isinstance(max_results_param, int)
            or max_results_param < 1
            or max_results_param > 50
        ):
            raise ActionExecutionError(
                "invalid_arguments", "max_results must be an integer between 1 and 50."
            )

        page_token = kwargs.get("page_token")
        if page_token is not None:
            if not isinstance(page_token, str):
                raise ActionExecutionError(
                    "invalid_arguments", "page_token must be a string."
                )
            if len(page_token) > 200:
                raise ActionExecutionError(
                    "invalid_arguments",
                    "page_token exceeds maximum allowed length of 200 characters.",
                )

        try:
            client = GmailClient()
            service = client.service

            request = (
                service.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    maxResults=max_results_param,
                    pageToken=page_token,
                )
            )
            response = request.execute()

            messages = response.get("messages", [])
            next_page_token = response.get("nextPageToken")

            # Fetch details for each message to get metadata (and attachments via EmailParser)
            parsed_messages = []
            for msg in messages:
                msg_id = msg["id"]
                # Use format="full" to ensure payload parts (for attachments) are present
                msg_detail = (
                    service.users()
                    .messages()
                    .get(userId="me", id=msg_id, format="full")
                    .execute()
                )

                parsed_messages.append(EmailParser.parse_message(msg_detail))

            return {"messages": parsed_messages, "next_page_token": next_page_token}

        except Exception as e:
            raise_gmail_execution_error(e)
