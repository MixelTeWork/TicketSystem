from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from bafser import db_session, get_datetime_utc
from sqlalchemy import select

from data.public_catalog import _build_snapshot, _prepare_catalog, _read_catalog
from data.sale import Sale
from data.sales_config import SalesConfig
from utils.file_lock import try_file_lock

_MAX_CURSOR_BYTES = 128


def _read_cursor(path: Path) -> int:
    if path.is_symlink():
        return 0
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CURSOR_BYTES + 1)
    except FileNotFoundError:
        return 0
    if len(raw) > _MAX_CURSOR_BYTES:
        return 0
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return 0
    return value if type(value) is int and value >= 0 else 0


def _write_cursor(path: Path, identifier: int) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=".catalog-recovery-", suffix=".tmp", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(f"{identifier}\n".encode("ascii"))
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            else:
                os.chmod(temporary, 0o600)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _candidate_ids(cursor: int, limit: int) -> list[int]:
    with db_session.create_session() as session:
        identifiers = list(session.execute(select(Sale.id).where(Sale.id > cursor).order_by(Sale.id).limit(limit)).scalars())
        if len(identifiers) < limit and cursor:
            identifiers.extend(
                session.execute(
                    select(Sale.id).where(Sale.id <= cursor).order_by(Sale.id).limit(limit - len(identifiers)),
                ).scalars()
            )
        return identifiers


def recover_catalogs(*, config: SalesConfig, limit: int = 100, now: datetime | None = None) -> int:
    """Stage bounded catalog repairs, returning the number of changed Sale intents.

    The publication queue owns filesystem retries and failure limits. A persisted
    ring cursor prevents healthy low IDs from starving later sales. Deployment
    must stop old writers and use one active SalesConfig for this private store.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("Invalid catalog recovery limit")
    if config.catalog_dir is None or config.private_dir is None:
        return 0
    directory = config.private_dir / "catalog-recovery"
    cursor_path = directory / "cursor.json"
    touched = 0
    with try_file_lock(directory / "scan.lock") as acquired:
        if not acquired:
            return 0
        for sale_id in _candidate_ids(_read_cursor(cursor_path), limit):
            try:
                snapshot = _build_snapshot(sale_id, config, get_datetime_utc() if now is None else now)
                path = config.catalog_dir / f"{snapshot.public_key}.json"
                with try_file_lock(config.private_dir / "catalog-locks" / f"{snapshot.public_key}.lock") as publication_acquired:
                    if publication_acquired:
                        existing = _read_catalog(path, snapshot.event_id)
                        prepared = _prepare_catalog(snapshot, config, existing, now)
                        touched += prepared is not None and prepared.touched
            except Exception:
                # Keep scanning independent sales and leave existing durable
                # targets/jobs intact. Do not expose paths or database contents.
                logging.error("catalog_recovery_failed sale_id=%s", sale_id)
            _write_cursor(cursor_path, sale_id)
    return touched
