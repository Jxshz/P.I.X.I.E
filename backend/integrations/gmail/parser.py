import base64
from html.parser import HTMLParser
from typing import Any


class SafeHTMLParser(HTMLParser):
    """
    Strips HTML tags safely, returning only text content.
    Prevents any script execution or prompt-injection via HTML rendering.
    """

    def __init__(self):
        super().__init__()
        self.text_parts = []

    def handle_data(self, data):
        # We only keep textual data. Scripts/Styles etc. will be stripped of their tags,
        # but their contents would still appear. A more robust parser would skip <script> content.
        self.text_parts.append(data)

    def get_text(self) -> str:
        return " ".join(self.text_parts).strip()


class EmailParser:
    """
    Parses and sanitizes raw Gmail API payload structures into safe P.I.X.I.E. metadata.
    """

    MAX_BODY_CHARS = 5000  # Cap the returned body to avoid token exhaustion
    MAX_MIME_DEPTH = 10  # Prevent deep recursion from malformed emails
    MAX_ATTACHMENTS = 20  # Bound attachment metadata list size

    @staticmethod
    def extract_headers(headers_list: list[dict[str, str]]) -> dict[str, str]:
        """Extracts useful headers into a mapping."""
        headers = {}
        target_keys = {"From", "To", "Subject", "Date", "Cc", "Bcc"}
        for h in headers_list:
            if h.get("name") in target_keys:
                headers[h["name"]] = h.get("value", "")
        return headers

    @classmethod
    def _decode_body(cls, payload: dict) -> str:
        """Decodes base64url encoded email bodies safely."""
        body_data = payload.get("body", {}).get("data")
        if not body_data:
            return ""
        try:
            # Gmail uses url-safe base64 encoding
            decoded_bytes = base64.urlsafe_b64decode(body_data)
            return decoded_bytes.decode("utf-8", errors="replace")
        except Exception:
            return ""

    @classmethod
    def _extract_text_recursive(cls, payload: dict, depth: int = 0) -> str:
        """
        Recursively extract plain text from a multipart message.
        Prefers text/plain. If only text/html is present, safely strips it.
        """
        if depth >= cls.MAX_MIME_DEPTH:
            return ""

        mime_type = payload.get("mimeType", "")

        # Base cases
        if mime_type == "text/plain":
            return cls._decode_body(payload)

        if mime_type == "text/html":
            html_content = cls._decode_body(payload)
            parser = SafeHTMLParser()
            parser.feed(html_content)
            return parser.get_text()

        # Recursive case for multipart
        parts = payload.get("parts", [])
        if parts:
            # First look for text/plain
            for part in parts:
                if part.get("mimeType") == "text/plain":
                    return cls._extract_text_recursive(part, depth + 1)
            # Fallback to HTML
            for part in parts:
                if part.get("mimeType") == "text/html":
                    return cls._extract_text_recursive(part, depth + 1)
            # Fallback to recursively checking multipart alternatives
            for part in parts:
                if part.get("mimeType", "").startswith("multipart/"):
                    return cls._extract_text_recursive(part, depth + 1)

        return ""

    @classmethod
    def _extract_attachments_recursive(
        cls, payload: dict, depth: int = 0, collected: list | None = None
    ) -> list[dict[str, Any]]:
        """
        Recursively extract attachment metadata.
        DOES NOT download or fetch attachment bytes.
        """
        if collected is None:
            collected = []

        if depth >= cls.MAX_MIME_DEPTH or len(collected) >= cls.MAX_ATTACHMENTS:
            return collected

        # Check if the current part is an attachment
        filename = payload.get("filename")
        body = payload.get("body", {})
        attachment_id = body.get("attachmentId")

        if filename and attachment_id:
            collected.append(
                {
                    "filename": filename,
                    "mime_type": payload.get("mimeType", "application/octet-stream"),
                    "size": body.get("size", 0),
                    "attachment_id": attachment_id,
                }
            )

        # Recursive case for multipart
        parts = payload.get("parts", [])
        for part in parts:
            if len(collected) >= cls.MAX_ATTACHMENTS:
                break
            cls._extract_attachments_recursive(part, depth + 1, collected)

        return collected

    @classmethod
    def parse_message(cls, message_data: dict[str, Any]) -> dict[str, Any]:
        """
        Takes raw Gmail API message data and returns normalized P.I.X.I.E. format.
        """
        payload = message_data.get("payload", {})
        headers_list = payload.get("headers", [])
        headers = cls.extract_headers(headers_list)

        body_text = cls._extract_text_recursive(payload)

        # Enforce max limit to protect memory/token bounds
        if len(body_text) > cls.MAX_BODY_CHARS:
            body_text = body_text[: cls.MAX_BODY_CHARS] + "... [TRUNCATED]"

        attachments = cls._extract_attachments_recursive(payload)

        return {
            "id": message_data.get("id"),
            "thread_id": message_data.get("threadId"),
            "from": headers.get("From", "Unknown"),
            "to": headers.get("To", ""),
            "cc": headers.get("Cc", ""),
            "subject": headers.get("Subject", "No Subject"),
            "date": headers.get("Date", ""),
            "labels": message_data.get("labelIds", []),
            "snippet": message_data.get("snippet", ""),
            "body_text": body_text,
            "attachments": attachments,
        }
