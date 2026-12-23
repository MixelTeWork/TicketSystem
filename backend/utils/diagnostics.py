"""Technical details of errors that may carry SQL parameters, email addresses or private paths."""

import errno
import json
import smtplib
from pathlib import Path
from traceback import walk_tb

from sqlalchemy.exc import DBAPIError
from typing_extensions import LiteralString


class DiagnosticError(ValueError):
    """An application check with a fixed message suitable for server logs."""

    def __init__(self, message: LiteralString):
        super().__init__(message)


def describe_failure(error: BaseException) -> str:
    """Keep the exception chain and source locations without rendering untrusted exception text."""
    causes = []
    seen = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        fields = [type(current).__name__]
        if isinstance(current, DiagnosticError):
            fields.append(str(current))
        elif isinstance(current, json.JSONDecodeError):
            fields.append(f"json_line={current.lineno} column={current.colno}")
        elif isinstance(current, smtplib.SMTPRecipientsRefused):
            codes = {item[0] for item in current.recipients.values() if isinstance(item, tuple) and item and type(item[0]) is int}
            fields.append("smtp=" + ",".join(map(str, sorted(codes))))
        elif isinstance(current, smtplib.SMTPResponseException):
            fields.append(f"smtp={current.smtp_code}")
        elif isinstance(current, OSError) and current.errno is not None:
            fields.append(f"errno={errno.errorcode.get(current.errno, current.errno)}")
        elif isinstance(current, DBAPIError):
            original = current.orig
            if original is not None and original.args and type(original.args[0]) is int:
                fields.append(f"db_code={original.args[0]}")
        frames = [f"{Path(frame.f_code.co_filename).name}:{line}:{frame.f_code.co_name}" for frame, line in walk_tb(current.__traceback__)]
        if frames:
            fields.append("at=" + ">".join(frames))
        causes.append(" ".join(fields))
        current = current.__cause__ or current.__context__
    return " caused_by=".join(causes)
