import base64
from email.message import EmailMessage
from typing import Any


class EmailBuilderError(Exception):
    pass


class EmailBuilder:
    MAX_SUBJECT_LENGTH = 300
    MAX_BODY_LENGTH = 10000

    @classmethod
    def validate_recipient(cls, address: str) -> str:
        """Validates a single email address, preventing header injection."""
        if not address:
            return ""
        # Check for CRLF injection
        if "\r" in address or "\n" in address:
            raise EmailBuilderError("Invalid characters (CR/LF) in recipient address.")

        # Simple email pattern check, though email module will also encode properly.
        # It's better to just ensure it has an @ and no newlines.
        if "@" not in address:
            raise EmailBuilderError(f"Malformed recipient address: {address}")

        return address.strip()

    @classmethod
    def validate_recipients(cls, addresses: list[str] | str | None) -> list[str]:
        if not addresses:
            return []

        if isinstance(addresses, str):
            addresses = [a.strip() for a in addresses.split(",") if a.strip()]

        valid = []
        for addr in addresses:
            valid.append(cls.validate_recipient(addr))
        return valid

    @classmethod
    def validate_subject(cls, subject: str) -> str:
        """Validates subject to prevent header injection and unbounded length."""
        if not subject:
            return ""
        if "\r" in subject or "\n" in subject:
            raise EmailBuilderError("Invalid characters (CR/LF) in subject.")

        if len(subject) > cls.MAX_SUBJECT_LENGTH:
            raise EmailBuilderError(
                f"Subject exceeds maximum allowed length of {cls.MAX_SUBJECT_LENGTH} characters."
            )

        return subject.strip()

    @classmethod
    def validate_body(cls, body: str) -> str:
        """Validates body length."""
        if not body:
            return ""

        if len(body) > cls.MAX_BODY_LENGTH:
            # We strictly reject instead of truncating, as drafts are meant to be deliberate
            raise EmailBuilderError(
                f"Body exceeds maximum allowed length of {cls.MAX_BODY_LENGTH} characters."
            )

        return body

    @classmethod
    def _create_base_message(
        cls, to: list[str], cc: list[str], bcc: list[str], subject: str, body: str
    ) -> EmailMessage:
        message = EmailMessage()

        if to:
            message["To"] = ", ".join(to)
        if cc:
            message["Cc"] = ", ".join(cc)
        if bcc:
            message["Bcc"] = ", ".join(bcc)

        if subject:
            message["Subject"] = subject

        if body:
            message.set_content(body)

        return message

    @classmethod
    def build_email_draft(
        cls,
        to: list[str] | str,
        cc: list[str] | str | None = None,
        bcc: list[str] | str | None = None,
        subject: str = "",
        body: str = "",
    ) -> dict[str, Any]:
        """Builds a new email draft payload."""
        to_list = cls.validate_recipients(to)
        cc_list = cls.validate_recipients(cc)
        bcc_list = cls.validate_recipients(bcc)
        valid_subject = cls.validate_subject(subject)
        valid_body = cls.validate_body(body)

        if not to_list and not cc_list and not bcc_list:
            raise EmailBuilderError("At least one recipient (To, Cc, Bcc) is required.")

        msg = cls._create_base_message(
            to_list, cc_list, bcc_list, valid_subject, valid_body
        )

        encoded_message = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        return {"message": {"raw": encoded_message}}

    @classmethod
    def build_reply_draft(
        cls,
        original_message_data: dict[str, Any],
        to: list[str] | str | None = None,
        cc: list[str] | str | None = None,
        bcc: list[str] | str | None = None,
        body: str = "",
    ) -> dict[str, Any]:
        """Builds a reply draft payload."""
        valid_body = cls.validate_body(body)

        # Original metadata
        payload = original_message_data.get("payload", {})
        headers_list = payload.get("headers", [])

        headers = {}
        for h in headers_list:
            headers[h["name"].lower()] = h["value"]

        orig_subject = headers.get("subject", "")
        if not orig_subject.lower().startswith("re:"):
            subject = f"Re: {orig_subject}"
        else:
            subject = orig_subject

        # Determine fallback 'To' if none provided explicitly
        if to is None:
            # Typically reply goes to Reply-To or From
            to = headers.get("reply-to") or headers.get("from", "")

        to_list = cls.validate_recipients(to)
        cc_list = cls.validate_recipients(cc)
        bcc_list = cls.validate_recipients(bcc)

        msg = cls._create_base_message(
            to_list, cc_list, bcc_list, cls.validate_subject(subject), valid_body
        )

        # Add thread reference headers
        message_id = headers.get("message-id", "")
        references = headers.get("references", "")

        if message_id:
            msg["In-Reply-To"] = message_id
            if references:
                msg["References"] = f"{references} {message_id}"
            else:
                msg["References"] = message_id

        encoded_message = base64.urlsafe_b64encode(msg.as_bytes()).decode()

        draft = {"message": {"raw": encoded_message}}

        # Preserve thread ID for Gmail API
        thread_id = original_message_data.get("threadId")
        if thread_id:
            draft["message"]["threadId"] = thread_id

        return draft

    @classmethod
    def build_forward_draft(
        cls,
        original_message_data: dict[str, Any],
        to: list[str] | str,
        cc: list[str] | str | None = None,
        bcc: list[str] | str | None = None,
        body: str = "",
    ) -> dict[str, Any]:
        """Builds a forward draft payload."""
        to_list = cls.validate_recipients(to)
        cc_list = cls.validate_recipients(cc)
        bcc_list = cls.validate_recipients(bcc)
        valid_body = cls.validate_body(body)

        if not to_list and not cc_list and not bcc_list:
            raise EmailBuilderError("At least one recipient (To, Cc, Bcc) is required.")

        payload = original_message_data.get("payload", {})
        headers_list = payload.get("headers", [])

        headers = {}
        for h in headers_list:
            headers[h["name"].lower()] = h["value"]

        orig_subject = headers.get("subject", "")
        if not orig_subject.lower().startswith("fwd:"):
            subject = f"Fwd: {orig_subject}"
        else:
            subject = orig_subject

        # Optional: We append some of the original content to the forward body
        # For this draft, we will just prepend the user's body
        # Note: the full forwarded content requires complex MIME handling if there are attachments.
        # Phase 9.5 specifies: "Phase 9.3 only provides attachment metadata... NO attachment bytes...
        # If the source email has attachments, preserve metadata only unless the official Gmail draft
        # operation can reference them without downloading... Otherwise leave attachments out and report this explicitly."
        # We will extract original text from the payload.
        from .parser import EmailParser

        orig_text = EmailParser.parse_message(original_message_data).get(
            "body_text", ""
        )

        forward_prefix = "\n\n---------- Forwarded message ---------\n"
        forward_prefix += f"From: {headers.get('from', '')}\n"
        forward_prefix += f"Date: {headers.get('date', '')}\n"
        forward_prefix += f"Subject: {orig_subject}\n"
        forward_prefix += f"To: {headers.get('to', '')}\n\n"

        combined_body = cls.validate_body(valid_body + forward_prefix + orig_text)

        msg = cls._create_base_message(
            to_list, cc_list, bcc_list, cls.validate_subject(subject), combined_body
        )

        encoded_message = base64.urlsafe_b64encode(msg.as_bytes()).decode()

        return {"message": {"raw": encoded_message}}
