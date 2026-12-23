import json
import smtplib

from sqlalchemy.exc import OperationalError

from utils.diagnostics import DiagnosticError, describe_failure


def test_fixed_diagnostics_keep_the_check_and_json_position_without_document_data():
    assert "Published catalog event is missing" in describe_failure(DiagnosticError("Published catalog event is missing"))
    detail = describe_failure(json.JSONDecodeError("private message", "private document", 2))
    assert "json_line=1 column=3" in detail and "private" not in detail


def test_smtp_exception_keeps_response_codes_and_call_site_but_no_recipient_or_reply():
    try:
        try:
            raise smtplib.SMTPRecipientsRefused({"private@example.test": (550, b"private recipient")})
        except smtplib.SMTPException:
            raise ValueError("private wrapper") from None
    except ValueError as error:
        detail = describe_failure(error)
    assert "SMTPRecipientsRefused smtp=550" in detail and "test_diagnostics.py:" in detail
    assert "private" not in detail


def test_file_and_sql_errors_preserve_machine_codes_without_values():
    file_error = FileNotFoundError(2, "private message", "private-path")
    db_error = OperationalError("private query", {"secret": "private args"}, Exception(1213, "private driver error"))
    assert describe_failure(file_error) == "FileNotFoundError errno=ENOENT"
    assert describe_failure(db_error) == "OperationalError db_code=1213"
