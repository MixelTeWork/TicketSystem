from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import SMTP
import smtplib
import ssl
import traceback

import pytest

from integrations.mail import MailConfig, MailError, MailPartData, PngAttachment, SMTPConfig, SMTPMailTransport, build_ticket_message

NOW = datetime(2026, 11, 20, 10, 30)
PRIVATE_MARKER = "private-value-must-not-leak"
PNG = b"\x89PNG\r\n\x1a\n" + b"fixture-png-content" * 10


def part(**changes) -> MailPartData:
    return MailPartData("00000123", "buyer@example.org", "<delivery-123@example.org>", NOW, 1, 1, **changes)


def attachments() -> tuple[PngAttachment, ...]:
    return (PngAttachment(1, "001-0001", PNG), PngAttachment(2, "001-0002", PNG))


@pytest.fixture
def mail_config() -> MailConfig:
    return MailConfig("tickets@example.org", "support@example.org", 20 * 1024 * 1024)


@pytest.fixture
def smtp_config() -> SMTPConfig:
    return SMTPConfig("smtp.example.org", 587, "mail-user", PRIVATE_MARKER)


def assert_safe_error(error: pytest.ExceptionInfo[MailError], code: str) -> None:
    assert error.value.code == code and str(error.value) == code
    assert PRIVATE_MARKER not in "".join(traceback.format_exception(error.type, error.value, error.tb))


def test_mime_is_reproducible_with_stable_headers_refund_instructions_and_every_png(mail_config: MailConfig):
    raw = build_ticket_message(part(), attachments(), config=mail_config)
    assert raw == build_ticket_message(part(), attachments(), config=mail_config)
    message = BytesParser(policy=SMTP).parsebytes(raw)
    assert str(message["Message-ID"]) == part().message_id
    assert str(message["To"]) == "buyer@example.org" and str(message["Reply-To"]) == mail_config.support_email
    assert str(message["Subject"]) == "Билеты к заказу #00000123"
    content = message.get_body(preferencelist=("plain",)).get_content()
    assert content.startswith("Благодарим за покупку билета на наше мероприятие!")
    assert all(text in content for text in ("Заказ #00000123.", "Билеты во вложении.", "001-0001", "001-0002", "support@example.org"))
    assert "Для оформления возврата или по любым другим вопросам пишите на нашу почту" in content
    files = list(message.iter_attachments())
    assert [file.get_filename() for file in files] == ["Билет 1.png", "Билет 2.png"]
    assert [file.get_payload(decode=True) for file in files] == [PNG, PNG]
    assert all(file.get_content_type() == "image/png" for file in files)
    assert b"\n" not in raw.replace(b"\r\n", b"")


def test_additional_batch_and_local_numbering_are_explicit(mail_config: MailConfig):
    value = replace(part(), repeated=True, part_number=2, part_count=3)
    message = BytesParser(policy=SMTP).parsebytes(build_ticket_message(value, attachments(), config=mail_config))
    assert str(message["Subject"]) == "Билеты к заказу #00000123, письмо 2 из 3 (повторно)"
    content = message.get_body(preferencelist=("plain",)).get_content()
    assert "Заказ #00000123. Письмо 2 из 3. Отправляем билеты повторно." in content


def test_continuation_is_distinct_from_a_resend(mail_config: MailConfig):
    value = replace(part(), continuation=True, part_count=2)
    message = BytesParser(policy=SMTP).parsebytes(build_ticket_message(value, attachments(), config=mail_config))
    assert str(message["Subject"]) == "Билеты к заказу #00000123, письмо 1 из 2 (продолжение)"
    assert "Оставшиеся билеты во вложении" in message.get_body(preferencelist=("plain",)).get_content()


def test_size_limit_applies_to_final_mime_bytes_not_just_png_sum(mail_config: MailConfig):
    raw = build_ticket_message(part(), attachments(), config=mail_config)
    assert len(raw) > sum(len(file.png) for file in attachments())
    exact = replace(mail_config, max_message_bytes=len(raw))
    assert build_ticket_message(part(), attachments(), config=exact) == raw
    with pytest.raises(MailError) as error:
        build_ticket_message(part(), attachments(), config=replace(exact, max_message_bytes=len(raw) - 1))
    assert_safe_error(error, "delivery_part_too_large")


def test_single_ticket_filename_has_no_position(mail_config: MailConfig):
    raw = build_ticket_message(part(), (PngAttachment(None, "001-0001", PNG),), config=mail_config)
    assert next(BytesParser(policy=SMTP).parsebytes(raw).iter_attachments()).get_filename() == "Билет.png"


@pytest.mark.parametrize("repeated", [False, True])
def test_derived_single_png_budget_fits_long_valid_addresses_including_resend(repeated: bool):
    domain = "b" * 63 + "." + "c" * 63 + "." + "d" * 61
    sender, support, buyer = (local * 64 + "@" + domain for local in ("s", "r", "a"))
    assert all(len(address) == 254 for address in (sender, support, buyer))
    config = MailConfig(sender, support, 2 * 1024 * 1024)
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * (config.png_budget - 8)
    value = MailPartData(
        "2147483647", buyer,
        "<12345678123441238123123456789abc@tickets.invalid>", NOW, 20, 20, repeated=repeated, continuation=True,
    )
    files = (PngAttachment(2_147_483_647, "023-031224-3-07-4321", png),)

    raw = build_ticket_message(value, files, config=config)

    assert len(raw) <= config.max_message_bytes
    message = BytesParser(policy=SMTP).parsebytes(raw)
    assert next(message.iter_attachments()).get_payload(decode=True) == png
    assert str(message["To"]) == buyer
    suffix = " (повторно)" if repeated else ""
    assert str(message["Subject"]) == f"Билеты к заказу #2147483647, письмо 20 из 20 (продолжение){suffix}"


@pytest.mark.parametrize("changes", [
    {"recipient_email": "buyer@example.org\r\nBcc: hidden@example.org"}, {"message_id": "<x>\nprivate"},
    {"part_number": True}, {"part_count": 0}, {"repeated": 0}, {"order_number": "x\ny"},
    {"order_number": "12345678-1234-4123-8123-123456789abc"},
])
def test_invalid_part_never_builds_headers(mail_config: MailConfig, changes: dict):
    with pytest.raises(MailError) as error:
        build_ticket_message(replace(part(), **changes), attachments(), config=mail_config)
    assert_safe_error(error, "mail_invalid_message")


@pytest.mark.parametrize("files", [(), (PngAttachment(True, "code", PNG),), (PngAttachment(1, "code\nother", PNG),),
                                    (PngAttachment(1, "code", b"not-png"),), (PngAttachment(1, "code", PNG),) * 2])
def test_invalid_or_duplicate_attachment_is_never_silently_dropped(mail_config: MailConfig, files: tuple[PngAttachment, ...]):
    with pytest.raises(MailError) as error:
        build_ticket_message(part(), files, config=mail_config)
    assert_safe_error(error, "mail_invalid_message")


@pytest.mark.parametrize("address", [
    "a\nb@example.org", "a@example.org, b@example.org", "Display <a@example.org>", "a..b@example.org", "a@-invalid.org",
    "a@\u00adexample.org",
])
def test_sender_and_support_addresses_are_validated(address: str):
    with pytest.raises(ValueError):
        MailConfig(address, "support@example.org", 20 * 1024 * 1024)
    with pytest.raises(ValueError):
        MailConfig("tickets@example.org", address, 20 * 1024 * 1024)


def test_address_domain_normalization_matches_non_smtputf8_buyer_contract():
    config = MailConfig("tickets@ПРИМЕР.РФ", "support@example.org", 20 * 1024 * 1024)
    assert config.sender_email == "tickets@xn--e1afmkfd.xn--p1ai"


@pytest.mark.parametrize("changes", [
    {"security": "plain"}, {"host": "x\ny"}, {"username": "x\ny"}, {"password": "x\ny"},
    {"port": True}, {"port": 0}, {"timeout_seconds": 0}, {"timeout_seconds": float("nan")},
])
def test_smtp_configuration_fails_safely_before_network(smtp_config: SMTPConfig, changes: dict):
    with pytest.raises(ValueError) as error:
        replace(smtp_config, **changes)
    assert PRIVATE_MARKER not in str(error.value)


def test_private_fields_are_absent_from_repr_and_production_transport_is_immutable(smtp_config: SMTPConfig, mail_config: MailConfig):
    transport = SMTPMailTransport(smtp_config)
    for value in (smtp_config, transport, mail_config, part(), attachments()[0]):
        assert all(marker not in repr(value) for marker in (PRIVATE_MARKER, "buyer@example.org", "mail-user", "support@example.org", "001-0001"))
    assert not transport.testing_only
    with pytest.raises(FrozenInstanceError):
        transport.config = smtp_config


class SMTPDouble:
    def __init__(self, *, failure_at: str | None = None, failure: Exception | None = None, refused: bool = False):
        self.calls: list[tuple] = []
        self.failure_at = failure_at
        self.failure = failure
        self.refused = refused

    def record(self, name: str, *args):
        self.calls.append((name, *args))
        if name == self.failure_at:
            raise self.failure or OSError(PRIVATE_MARKER)

    def set_debuglevel(self, level):
        self.record("debug", level)

    def ehlo(self):
        self.record("ehlo")
        return 250, b"OK"

    def starttls(self, *, context):
        self.record("starttls", context)
        return 220, b"OK"

    def login(self, username, password):
        self.record("login", username, password)

    def sendmail(self, sender, recipients, message):
        self.record("sendmail", sender, recipients, message)
        return {recipients[0]: (550, PRIVATE_MARKER)} if self.refused else {}

    def close(self):
        self.record("close")


def patch_smtp(monkeypatch, double: SMTPDouble):
    constructors = []

    def constructor(*args, **kwargs):
        constructors.append((args, kwargs))
        return double

    monkeypatch.setattr(smtplib, "SMTP", constructor)
    monkeypatch.setattr(smtplib, "SMTP_SSL", constructor)
    return constructors


@pytest.mark.parametrize("security", ["starttls", "ssl"])
def test_verified_tls_precedes_auth_and_sends_exactly_once_without_debug(
    monkeypatch, smtp_config: SMTPConfig, mail_config: MailConfig, security: str,
):
    double = SMTPDouble()
    constructors = patch_smtp(monkeypatch, double)
    message = build_ticket_message(part(), attachments(), config=mail_config)
    SMTPMailTransport(replace(smtp_config, security=security)).send(message, part().recipient_email)
    names = [call[0] for call in double.calls]
    expected = ["debug", "ehlo", "login", "sendmail", "close"]
    if security == "starttls":
        expected = ["debug", "ehlo", "starttls", "ehlo", "login", "sendmail", "close"]
    assert names == expected and double.calls[0] == ("debug", 0)
    assert constructors[0][0] == (smtp_config.host, smtp_config.port)
    assert constructors[0][1]["timeout"] == smtp_config.timeout_seconds
    context = next(call[1] for call in double.calls if call[0] == "starttls") if security == "starttls" else constructors[0][1]["context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    send = next(call for call in double.calls if call[0] == "sendmail")
    assert send[1:] == (mail_config.sender_email, [part().recipient_email], message)


@pytest.mark.parametrize("stage,failure,code", [
    ("starttls", smtplib.SMTPNotSupportedError(PRIVATE_MARKER), "mail_tls_unavailable"),
    ("starttls", ssl.SSLError(PRIVATE_MARKER), "mail_tls_failed"),
    ("login", smtplib.SMTPAuthenticationError(535, PRIVATE_MARKER), "mail_authentication_failed"),
    ("login", smtplib.SMTPAuthenticationError(454, PRIVATE_MARKER), "mail_unavailable"),
    ("ehlo", OSError(PRIVATE_MARKER), "mail_unavailable"),
    ("sendmail", TimeoutError(PRIVATE_MARKER), "mail_unknown"),
    ("sendmail", smtplib.SMTPDataError(550, PRIVATE_MARKER), "mail_rejected"),
    ("sendmail", smtplib.SMTPDataError(451, PRIVATE_MARKER), "mail_unavailable"),
    ("sendmail", smtplib.SMTPRecipientsRefused({"buyer@example.org": (450, PRIVATE_MARKER)}), "mail_unavailable"),
])
def test_smtp_errors_are_safe_without_internal_retry(monkeypatch, smtp_config: SMTPConfig, mail_config: MailConfig, stage, failure, code):
    double = SMTPDouble(failure_at=stage, failure=failure)
    constructors = patch_smtp(monkeypatch, double)
    with pytest.raises(MailError) as error:
        SMTPMailTransport(smtp_config).send(build_ticket_message(part(), attachments(), config=mail_config), part().recipient_email)
    assert_safe_error(error, code)
    assert len(constructors) == 1 and double.calls[-1] == ("close",)
    if stage == "starttls":
        assert "login" not in [call[0] for call in double.calls]


def test_recipient_rejection_is_not_a_success(monkeypatch, smtp_config: SMTPConfig, mail_config: MailConfig):
    patch_smtp(monkeypatch, SMTPDouble(refused=True))
    with pytest.raises(MailError) as error:
        SMTPMailTransport(smtp_config).send(build_ticket_message(part(), attachments(), config=mail_config), part().recipient_email)
    assert_safe_error(error, "mail_recipient_rejected")


def test_hidden_copy_refusal_does_not_fail_buyer_delivery(monkeypatch, caplog, smtp_config: SMTPConfig, mail_config: MailConfig):
    class CopyRefused(SMTPDouble):
        def has_extn(self, option):
            return option == "size"

        def mail(self, sender, *, options):
            self.record("mail", sender, options)
            return 250, b"OK"

        def rcpt(self, recipient):
            self.record("rcpt", recipient)
            return (450, PRIVATE_MARKER) if recipient == copy else (250, b"OK")

        def data(self, message):
            self.record("data", message)
            return 250, b"OK"

    copy = "archive@example.org"
    double = CopyRefused()
    patch_smtp(monkeypatch, double)
    message = build_ticket_message(part(), attachments(), config=mail_config)
    SMTPMailTransport(replace(smtp_config, copy_email=copy)).send(message, part().recipient_email)

    assert [call[1] for call in double.calls if call[0] == "rcpt"] == [part().recipient_email, copy]
    assert [call[1] for call in double.calls if call[0] == "data"] == [message]
    assert b"Bcc:" not in message and copy.encode() not in message
    assert "mail_copy_recipient_rejected" in caplog.text and PRIVATE_MARKER not in caplog.text and copy not in caplog.text

    def reject_buyer(recipient):
        double.record("rcpt", recipient)
        return 550, PRIVATE_MARKER

    double.calls.clear()
    monkeypatch.setattr(double, "rcpt", reject_buyer)
    with pytest.raises(MailError) as error:
        SMTPMailTransport(replace(smtp_config, copy_email=copy)).send(message, part().recipient_email)
    assert_safe_error(error, "mail_recipient_rejected")
    assert [call for call in double.calls if call[0] in ("rcpt", "data")] == [("rcpt", part().recipient_email)]


def test_cleanup_error_does_not_erase_confirmed_data_acceptance(monkeypatch, smtp_config: SMTPConfig, mail_config: MailConfig):
    double = SMTPDouble(failure_at="close", failure=OSError(PRIVATE_MARKER))
    patch_smtp(monkeypatch, double)
    SMTPMailTransport(smtp_config).send(build_ticket_message(part(), attachments(), config=mail_config), part().recipient_email)
    assert sum(call[0] == "sendmail" for call in double.calls) == 1


def test_mismatched_envelope_is_rejected_before_connecting(monkeypatch, smtp_config: SMTPConfig, mail_config: MailConfig):
    constructors = patch_smtp(monkeypatch, SMTPDouble())
    with pytest.raises(MailError) as error:
        SMTPMailTransport(smtp_config).send(build_ticket_message(part(), attachments(), config=mail_config), "other@example.org")
    assert_safe_error(error, "mail_invalid_message")
    assert constructors == []


def test_naive_and_explicit_utc_have_identical_stable_date(mail_config: MailConfig):
    assert build_ticket_message(part(), attachments(), config=mail_config) == build_ticket_message(
        replace(part(), created_at=NOW.replace(tzinfo=timezone.utc)), attachments(), config=mail_config,
    )
