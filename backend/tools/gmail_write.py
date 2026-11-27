from typing import Any

from backend.integrations.gmail.builder import EmailBuilder, EmailBuilderError
from backend.integrations.gmail.client import GmailClient
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.gmail_read import _handle_gmail_error
from backend.tools.permissions import PermissionLevel


class CreateEmailDraftTool(BaseTool):
    name = "create_email_draft"
    description = "Creates a new email draft in Gmail. Requires confirmation. DOES NOT send the email."
    permission = PermissionLevel.CONFIRM_REQUIRED

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of recipient email addresses.",
                },
                "cc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of CC email addresses.",
                },
                "bcc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of BCC email addresses.",
                },
                "subject": {
                    "type": "string",
                    "description": "The subject of the email.",
                },
                "body": {"type": "string", "description": "The body of the email."},
            },
            "required": ["to", "body"],
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        to = kwargs.get("to")
        cc = kwargs.get("cc")
        bcc = kwargs.get("bcc")
        subject = kwargs.get("subject", "")
        body = kwargs.get("body", "")

        try:
            draft_payload = EmailBuilder.build_email_draft(to, cc, bcc, subject, body)

            client = GmailClient()
            service = client.service

            # The API call to create a draft
            draft = (
                service.users()
                .drafts()
                .create(userId="me", body=draft_payload)
                .execute()
            )

            message = draft.get("message", {})
            return {
                "draft_id": draft.get("id"),
                "message_id": message.get("id"),
                "thread_id": message.get("threadId"),
                "status": "draft_created",
            }
        except EmailBuilderError as e:
            raise ActionExecutionError("validation_error", str(e))
        except Exception as e:
            raise ActionExecutionError("gmail_api_error", _handle_gmail_error(e))


class CreateReplyDraftTool(BaseTool):
    name = "create_reply_draft"
    description = "Creates a draft reply to an existing email thread. Requires confirmation. DOES NOT send the email."
    permission = PermissionLevel.CONFIRM_REQUIRED

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "source_message_id": {
                    "type": "string",
                    "description": "The ID of the message being replied to.",
                },
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional explicit recipients (otherwise inferred from original message).",
                },
                "cc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional CC recipients.",
                },
                "bcc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional BCC recipients.",
                },
                "body": {"type": "string", "description": "The body of the reply."},
            },
            "required": ["source_message_id", "body"],
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        source_message_id = kwargs.get("source_message_id")
        to = kwargs.get("to")
        cc = kwargs.get("cc")
        bcc = kwargs.get("bcc")
        body = kwargs.get("body", "")

        if not source_message_id:
            raise ActionExecutionError(
                "validation_error", "source_message_id is required"
            )

        try:
            client = GmailClient()
            service = client.service

            # Fetch the original message metadata to construct thread context
            orig_msg = (
                service.users()
                .messages()
                .get(userId="me", id=source_message_id, format="metadata")
                .execute()
            )

            draft_payload = EmailBuilder.build_reply_draft(orig_msg, to, cc, bcc, body)

            draft = (
                service.users()
                .drafts()
                .create(userId="me", body=draft_payload)
                .execute()
            )

            message = draft.get("message", {})
            return {
                "draft_id": draft.get("id"),
                "message_id": message.get("id"),
                "thread_id": message.get("threadId"),
                "status": "draft_created",
            }
        except EmailBuilderError as e:
            raise ActionExecutionError("validation_error", str(e))
        except Exception as e:
            raise ActionExecutionError("gmail_api_error", _handle_gmail_error(e))


class CreateForwardDraftTool(BaseTool):
    name = "create_forward_draft"
    description = "Creates a draft forwarding an existing email. Requires confirmation. DOES NOT send the email."
    permission = PermissionLevel.CONFIRM_REQUIRED

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "source_message_id": {
                    "type": "string",
                    "description": "The ID of the message to forward.",
                },
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of explicit recipient email addresses.",
                },
                "cc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional CC recipients.",
                },
                "bcc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional BCC recipients.",
                },
                "body": {
                    "type": "string",
                    "description": "Optional text to prepend to the forwarded content.",
                },
            },
            "required": ["source_message_id", "to"],
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        source_message_id = kwargs.get("source_message_id")
        to = kwargs.get("to")
        cc = kwargs.get("cc")
        bcc = kwargs.get("bcc")
        body = kwargs.get("body", "")

        if not source_message_id:
            raise ActionExecutionError(
                "validation_error", "source_message_id is required"
            )
        if not to:
            raise ActionExecutionError(
                "validation_error", "to recipient is required for forward"
            )

        try:
            client = GmailClient()
            service = client.service

            # Fetch the original message (full format required to extract body for forwarding)
            orig_msg = (
                service.users()
                .messages()
                .get(userId="me", id=source_message_id, format="full")
                .execute()
            )

            draft_payload = EmailBuilder.build_forward_draft(
                orig_msg, to, cc, bcc, body
            )

            draft = (
                service.users()
                .drafts()
                .create(userId="me", body=draft_payload)
                .execute()
            )

            message = draft.get("message", {})
            return {
                "draft_id": draft.get("id"),
                "message_id": message.get("id"),
                "thread_id": message.get("threadId"),
                "status": "draft_created",
            }
        except EmailBuilderError as e:
            raise ActionExecutionError("validation_error", str(e))
        except Exception as e:
            raise ActionExecutionError("gmail_api_error", _handle_gmail_error(e))
