from __future__ import annotations

import hashlib
import logging
import math
import re
import smtplib
import ssl
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.errors import MultipartInvariantViolationDefect
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.policy import SMTP
from email.utils import format_datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from jinja2 import Template

_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}\Z")
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_MESSAGE_ID = re.compile(r"<[A-Za-z0-9._-]{1,128}@[A-Za-z0-9.-]{1,100}>\Z")
_MAX_MESSAGE_BYTES = 128 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SINGLE_PNG_MIME_RESERVE = 4096


class MailError(Exception):
    """Expose a fixed delivery code without SMTP response text or private values."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class MailConfig:
    sender_email: str = field(repr=False)
    support_email: str = field(repr=False)
    # Set from the qualified SMTP account limit, including MIME/base64 overhead.
    max_message_bytes: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "sender_email", _email_address(self.sender_email))
        object.__setattr__(self, "support_email", _email_address(self.support_email))
        if type(self.max_message_bytes) is not int or not 1 <= self.max_message_bytes <= _MAX_MESSAGE_BYTES:
            raise ValueError("Invalid mail size limit")

    @property
    def png_budget(self) -> int:
        """Conservative single-PNG budget; final serialized bytes are still checked."""
        # Include long From/To/Reply-To addresses, the refund text and resend headers.
        return max(0, (self.max_message_bytes - _SINGLE_PNG_MIME_RESERVE) // 78 * 57)


@dataclass(frozen=True)
class SMTPConfig:
    host: str = field(repr=False)
    port: int
    username: str = field(repr=False)
    password: str = field(repr=False)
    security: str = "starttls"
    timeout_seconds: float = 20
    copy_email: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not _safe_text(self.host, 253) or not self.host.isascii() or any(char.isspace() or char in "/\\@?#" for char in self.host):
            raise ValueError("Invalid SMTP host")
        if type(self.port) is not int or not 1 <= self.port <= 65535 or self.security not in ("ssl", "starttls"):
            raise ValueError("Invalid SMTP connection settings")
        if not _safe_text(self.username, 254) or not _safe_text(self.password, 1024):
            raise ValueError("Invalid SMTP credentials")
        if type(self.timeout_seconds) not in (int, float) or not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 60:
            raise ValueError("Invalid SMTP timeout")
        if self.copy_email is not None:
            object.__setattr__(self, "copy_email", _email_address(self.copy_email))


@dataclass(frozen=True)
class MailPartData:
    order_number: str
    recipient_email: str = field(repr=False)
    message_id: str
    created_at: datetime
    part_number: int
    part_count: int
    repeated: bool = False
    continuation: bool = False


@dataclass(frozen=True)
class PngAttachment:
    position: int | None
    ticket_code: str = field(repr=False)
    png: bytes = field(repr=False)


class MailTransport(Protocol):
    testing_only: bool

    def send(self, message: bytes, recipient: str) -> None:
        """Return only after SMTP acceptance; errors carry safe delivery codes."""
        ...


def build_ticket_message(part: MailPartData, attachments: tuple[PngAttachment, ...], *, config: MailConfig) -> bytes:
    """Build reproducible final MIME bytes; membership and Message-ID belong to the durable plan."""
    try:
        recipient = _email_address(part.recipient_email)
        if (
            not isinstance(part.order_number, str) or re.fullmatch(r"[0-9]{8,}", part.order_number) is None
            or not isinstance(part.message_id, str)
            or _MESSAGE_ID.fullmatch(part.message_id) is None
            or not isinstance(part.created_at, datetime)
            or type(part.part_number) is not int
            or type(part.part_count) is not int
            or not 1 <= part.part_number <= part.part_count <= 1000
            or type(part.repeated) is not bool
            or type(part.continuation) is not bool
            or not isinstance(attachments, tuple)
            or not 1 <= len(attachments) <= 1000
        ):
            raise ValueError("Invalid mail part")
        positions: set[int | None] = set()
        for attachment in attachments:
            if (
                not isinstance(attachment, PngAttachment)
                or attachment.position is None and len(attachments) != 1
                or attachment.position is not None and (type(attachment.position) is not int or attachment.position < 1)
                or attachment.position in positions
                or not _safe_text(attachment.ticket_code, 128)
                or not isinstance(attachment.png, bytes)
                or not attachment.png.startswith(_PNG_SIGNATURE)
            ):
                raise ValueError("Invalid mail attachment")
            positions.add(attachment.position)
        if sum(len(attachment.png) for attachment in attachments) > config.max_message_bytes:
            raise MailError("delivery_part_too_large")

        created_at = part.created_at.replace(tzinfo=timezone.utc) if part.created_at.tzinfo is None else part.created_at.astimezone(timezone.utc)
        message = EmailMessage(policy=SMTP)
        message["From"] = config.sender_email
        message["To"] = recipient
        message["Reply-To"] = config.support_email
        message["Message-ID"] = part.message_id
        message["Date"] = format_datetime(created_at)
        values = {
            "repeated": part.repeated,
            "continuation": part.continuation,
            "order_number": part.order_number,
            "part_number": part.part_number,
            "part_count": part.part_count,
            "ticket_codes": ", ".join(attachment.ticket_code for attachment in attachments),
            "support_email": config.support_email,
        }
        subject, body = _mail_templates()
        message["Subject"] = subject.render(**values).strip()
        message.set_content(body.render(**values), charset="utf-8")
        for attachment in attachments:
            filename = "Билет.png" if attachment.position is None else f"Билет {attachment.position}.png"
            message.add_attachment(attachment.png, maintype="image", subtype="png", filename=filename)
        # A fixed boundary also makes the exact size used for planning reproducible after restart.
        boundary = hashlib.sha256(part.message_id.encode("ascii")).hexdigest()
        message.set_boundary(f"ticket-{boundary}")
        raw = message.as_bytes()
        if len(raw) > config.max_message_bytes:
            raise MailError("delivery_part_too_large")
        return raw
    except (ValueError, TypeError, AttributeError, UnicodeError, OverflowError):
        raise MailError("mail_invalid_message") from None


@dataclass(frozen=True)
class SMTPMailTransport:
    """One verified TLS connection per message; never retry or log SMTP content here."""

    config: SMTPConfig = field(repr=False)
    testing_only: bool = field(default=False, init=False)

    def send(self, message: bytes, recipient: str) -> None:
        try:
            recipient = _email_address(recipient)
            if not isinstance(message, bytes) or not 1 <= len(message) <= _MAX_MESSAGE_BYTES:
                raise ValueError("Invalid mail message")
            header_end = message.find(b"\r\n\r\n", 0, 65540)
            if header_end < 0 or header_end > 65536:
                raise ValueError("Invalid mail headers")
            headers = BytesHeaderParser(policy=SMTP).parsebytes(message[: header_end + 4])
            # Header-only parsing intentionally does not build a multipart tree.
            if (
                any(not isinstance(defect, MultipartInvariantViolationDefect) for defect in headers.defects)
                or len(headers.get_all("From", [])) != 1
                or len(headers.get_all("To", [])) != 1
                or "Bcc" in headers
                or headers["From"].defects
                or headers["To"].defects
            ):
                raise ValueError("Invalid mail envelope")
            sender = _email_address(str(headers["From"]))
            if str(headers["To"]) != recipient:
                raise ValueError("Invalid mail envelope")
        except (ValueError, TypeError, AttributeError, UnicodeError):
            raise MailError("mail_invalid_message") from None

        connection: smtplib.SMTP | None = None
        transmitting = False
        try:
            context = ssl.create_default_context()
            if self.config.security == "ssl":
                connection = smtplib.SMTP_SSL(self.config.host, self.config.port, timeout=self.config.timeout_seconds, context=context)
            else:
                connection = smtplib.SMTP(self.config.host, self.config.port, timeout=self.config.timeout_seconds)
            connection.set_debuglevel(0)
            connection.ehlo()
            if self.config.security == "starttls":
                connection.starttls(context=context)
                connection.ehlo()
            connection.login(self.config.username, self.config.password)
            copy = self.config.copy_email
            if copy is None or copy == recipient:
                transmitting = True
                refused = connection.sendmail(sender, [recipient], message)
                if recipient in refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
            else:
                # Only archive mail if the server accepts the buyer as a recipient.
                mail_options = (f"size={len(message)}",) if connection.has_extn("size") else ()
                code, response = connection.mail(sender, options=mail_options)
                if code != 250:
                    raise smtplib.SMTPSenderRefused(code, response, sender)
                code, response = connection.rcpt(recipient)
                if code not in (250, 251):
                    raise smtplib.SMTPRecipientsRefused({recipient: (code, response)})
                code, _ = connection.rcpt(copy)
                if code not in (250, 251):
                    logging.getLogger(__name__).warning("mail_copy_recipient_rejected", extra={"bafser_safe_message": True})
                transmitting = True
                code, response = connection.data(message)
                if code != 250:
                    raise smtplib.SMTPDataError(code, response)
        except smtplib.SMTPAuthenticationError as error:
            raise MailError("mail_unavailable" if 400 <= error.smtp_code < 500 else "mail_authentication_failed") from None
        except smtplib.SMTPNotSupportedError:
            raise MailError("mail_tls_unavailable") from None
        except ssl.SSLError:
            raise MailError("mail_tls_failed") from None
        except smtplib.SMTPRecipientsRefused as error:
            transient = any(
                isinstance(response, tuple) and response and type(response[0]) is int and 400 <= response[0] < 500
                for response in error.recipients.values()
            )
            raise MailError("mail_unavailable" if transient else "mail_recipient_rejected") from None
        except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as error:
            raise MailError("mail_unavailable" if 400 <= error.smtp_code < 500 else "mail_rejected") from None
        except (smtplib.SMTPException, OSError):
            raise MailError("mail_unknown" if transmitting else "mail_unavailable") from None
        finally:
            if connection is not None:
                # DATA acceptance is the delivery fact; a failed QUIT must not erase it.
                try:
                    connection.close()
                except (smtplib.SMTPException, OSError):
                    pass


def _email_address(value: str) -> str:
    if not isinstance(value, str) or len(value) > 254 or value.count("@") != 1 or any(unicodedata.category(char).startswith("C") for char in value):
        raise ValueError("Invalid mail address")
    local, domain = value.split("@")
    if _EMAIL_LOCAL.fullmatch(local) is None or local.startswith(".") or local.endswith(".") or ".." in local:
        raise ValueError("Invalid mail address")
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("Invalid mail address") from None
    labels = domain.split(".")
    if len(labels) < 2 or any(_DOMAIN_LABEL.fullmatch(label) is None for label in labels):
        raise ValueError("Invalid mail address")
    address = f"{local}@{domain}"
    if len(address) > 254:
        raise ValueError("Invalid mail address")
    return address


def _safe_text(value: str, maximum: int) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= maximum and not any(ord(char) < 32 or ord(char) == 127 for char in value)


@lru_cache(maxsize=1)
def _mail_templates() -> tuple[Template, Template]:
    from jinja2 import Environment, FileSystemLoader, StrictUndefined

    environment = Environment(
        loader=FileSystemLoader(Path(__file__).resolve().parent.parent / "resources" / "mail"),
        autoescape=False,
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    return environment.get_template("subject.txt"), environment.get_template("body.txt")
