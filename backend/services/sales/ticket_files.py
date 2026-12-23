"""Short-lived static copies of the initial email attachments, with a private per-order index."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bafser import atomic_write, get_datetime_utc

from services.sales.config import SalesConfig
from services.sales.contracts import OrderStatusData, PurchasedTicketData, PurchasedTicketsData
from services.sales.spool import cleanup_batch
from utils.dates import as_utc_naive
from utils.diagnostics import describe_failure

_LIFETIME = timedelta(days=1)
_PUBLIC = re.compile(r"[a-f0-9]{64}\.png")
_PRIVATE = re.compile(r"[a-f0-9-]{36}\.json")
_TEMP = re.compile(r"\.preview-[a-f0-9]{64}-[a-z0-9_]{8}\.tmp")


def _write(path: Path, content: bytes, expires_at: datetime, *, mode: int) -> None:
    atomic_write(path, content, mode=mode, temp_prefix=f".preview-{secrets.token_hex(32)}-")
    # Keep cleanup independent of the private index, including interrupted publications.
    timestamp = (expires_at - _LIFETIME).replace(tzinfo=timezone.utc).timestamp()
    os.utime(path, (timestamp, timestamp))


def _public_directory(catalog: Path, private: Path) -> Path:
    folder = catalog / "tickets"
    # The stage catalog is private and links this subdirectory into public_html.
    if folder.is_symlink():
        folder = folder.resolve(strict=True)
        private = private.resolve()
        if folder.parts[-3:] != ("ticketshop", "catalog", "tickets") or private.is_relative_to(folder) or folder.is_relative_to(private):
            raise OSError("Invalid public ticket directory")
    return folder


def publish_ticket_files(
    config: SalesConfig, order_ref: str, expires_at: datetime, total: int, images: Iterable[tuple[int, str, str, bytes]], *, now: datetime,
) -> None:
    if config.catalog_dir is None or config.private_dir is None or now >= expires_at:
        return
    filename = f"{order_ref}.json"
    private = config.private_dir / "ticket-links"
    if not _PRIVATE.fullmatch(filename) or private.is_symlink():
        raise OSError("Invalid ticket index path")
    index = private / filename
    if index.exists():
        return
    private.mkdir(mode=0o700, parents=True, exist_ok=True)
    public = _public_directory(config.catalog_dir, config.private_dir)
    try:
        public.mkdir(mode=0o755)
    except FileExistsError:
        if not public.is_dir():
            raise
    else:
        public.chmod(0o755)  # Only the directory we created, even with umask 077.
    if not (public / "index.html").exists():
        atomic_write(public / "index.html", b"", mode=0o644)
    tickets: list[PurchasedTicketData] = []
    for position, person, variant, png in images:
        filename = secrets.token_hex(32) + ".png"
        _write(public / filename, png, expires_at, mode=0o644)
        tickets.append({"position": position, "personName": person, "typeName": variant, "file": filename})
    metadata: PurchasedTicketsData = {
        "expiresAt": expires_at.isoformat(timespec="seconds") + "Z", "total": total, "tickets": tickets,
    }
    _write(index, json.dumps(metadata, ensure_ascii=False).encode(), expires_at, mode=0o600)


def with_ticket_files(status: OrderStatusData, config: SalesConfig) -> OrderStatusData:
    """Only add links to a response that has passed the existing order access check."""
    filename = status["orderRef"] + ".json"
    if (
        config.private_dir is None or not _PRIVATE.fullmatch(filename) or status["paymentState"] != "paid"
        or status["fulfillmentState"] != "issued" or status["attentionCode"] not in (None, "payment_refunded")
    ):
        return status
    try:
        index = config.private_dir / "ticket-links" / filename
        if index.parent.is_symlink() or not stat.S_ISREG(index.lstat().st_mode):
            return status
        data = json.loads(index.read_bytes())
        if datetime.strptime(data["expiresAt"], "%Y-%m-%dT%H:%M:%SZ") <= as_utc_naive(get_datetime_utc()):
            return status
        if data["tickets"] and all(_PUBLIC.fullmatch(ticket["file"]) for ticket in data["tickets"]):
            status["ticketFiles"] = data
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as error:
        logging.error("ticket_index_unavailable order_id=%s %s", int(status["orderNumber"]), describe_failure(error))
    return status


def cleanup_ticket_files(config: SalesConfig, *, now: datetime, limit: int) -> tuple[int, int]:
    """Return counts of removed public tickets and private indexes, excluding interrupted writes."""
    if config.catalog_dir is None or config.private_dir is None:
        return 0, 0
    tickets = indexes = 0
    cutoff = (now - _LIFETIME).replace(tzinfo=timezone.utc).timestamp()
    for public in (True, False):
        try:
            folder = _public_directory(config.catalog_dir, config.private_dir) if public else config.private_dir / "ticket-links"
            if folder.is_symlink() or not folder.is_dir():
                continue
            cursor = config.private_dir / (".cleanup-png" if public else ".cleanup-links")
            pattern = _PUBLIC if public else _PRIVATE
            for name in cleanup_batch(folder, cursor, limit, lambda n, p=pattern: bool(p.fullmatch(n) or _TEMP.fullmatch(n))):
                path = folder / name
                try:
                    metadata = path.lstat()
                    if stat.S_ISREG(metadata.st_mode) and metadata.st_mtime <= cutoff:
                        path.unlink()
                        if pattern.fullmatch(name):
                            if public:
                                tickets += 1
                            else:
                                indexes += 1
                except FileNotFoundError:
                    continue
                except OSError as error:
                    logging.error("ticket_file_removal_failed public=%s %s", public, describe_failure(error))
        except OSError as error:
            logging.error("ticket_file_cleanup_failed public=%s %s", public, describe_failure(error))
    return tickets, indexes
