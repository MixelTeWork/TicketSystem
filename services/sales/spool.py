from __future__ import annotations

import hashlib
import heapq
import math
import os
import re
import stat
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from bafser import atomic_write

_FINGERPRINT = re.compile(r"[0-9a-f]{64}\Z")
_BASENAME = re.compile(r"[1-9][0-9]*-[0-9a-f]{64}\.spool\Z")
_TEMP_BASENAME = re.compile(r"\.ticket-[a-z0-9_]{8}\.tmp\Z")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAGIC = b"TSPNG01\n"
_HEADER = struct.Struct(">8sddQ32s")
_MAX_TTL_SECONDS = 24 * 60 * 60
_CLEANUP_CURSOR = ".cleanup-cursor"
_CURSOR_LIMIT = 128


class SpoolError(Exception):
    """Report a fixed filesystem delivery code without paths or private values."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class SpoolConfig:
    private_dir: Path
    max_png_bytes: int = 16 * 1024 * 1024
    ttl_seconds: int = _MAX_TTL_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.private_dir, Path) or not self.private_dir.is_absolute():
            raise ValueError("Spool private directory must be absolute")
        if type(self.max_png_bytes) is not int or not 8 <= self.max_png_bytes <= 64 * 1024 * 1024:
            raise ValueError("Invalid spool PNG limit")
        if type(self.ttl_seconds) is not int or not 1 <= self.ttl_seconds <= _MAX_TTL_SECONDS:
            raise ValueError("Invalid spool lifetime")


def load_spooled_png(ticket_id: int, fingerprint: str, *, now: datetime, config: SpoolConfig) -> bytes | None:
    """Return cached bytes only; callers must separately verify current authoritative data."""
    basename = _basename(ticket_id, fingerprint)
    instant = _timestamp(now)
    try:
        path = _directory(config) / basename
        value = _read(path, config=config)
        if value is None:
            return None
        created, expires, png = value
        if not _is_fresh(created, expires, instant, config):
            return None
        return png
    except OSError:
        raise SpoolError("spool_unavailable") from None


def get_spooled_png_size(ticket_id: int, fingerprint: str, *, now: datetime, config: SpoolConfig) -> int | None:
    """Estimate attachment cost from the header. Sending still verifies the full PNG."""
    basename = _basename(ticket_id, fingerprint)
    instant = _timestamp(now)
    try:
        header = _read_header(_directory(config) / basename, config)
        if header is not None:
            created, expires, length, _ = header
            if _is_fresh(created, expires, instant, config):
                return length
    except OSError:
        raise SpoolError("spool_unavailable") from None
    return None


def _is_fresh(created: float, expires: float, instant: float, config: SpoolConfig) -> bool:
    return created <= instant < min(expires, created + config.ttl_seconds)


def store_spooled_png(ticket_id: int, fingerprint: str, png: bytes, *, now: datetime, config: SpoolConfig) -> None:
    """Atomically replace a private cache entry without ORM or transaction side effects."""
    basename = _basename(ticket_id, fingerprint)
    instant = _timestamp(now)
    if not isinstance(png, bytes) or not png.startswith(_PNG_SIGNATURE) or len(png) > config.max_png_bytes:
        raise SpoolError("spool_invalid_png")
    header = _HEADER.pack(_MAGIC, instant, instant + config.ttl_seconds, len(png), hashlib.sha256(png).digest())

    def write(stream: BinaryIO) -> None:
        stream.write(header)
        stream.write(png)

    try:
        directory = _directory(config, create=True)
        atomic_write(directory / basename, write, mode=0o600, temp_prefix=".ticket-")
    except OSError:
        raise SpoolError("spool_unavailable") from None


def delete_spooled_png(ticket_id: int, fingerprint: str, *, config: SpoolConfig) -> None:
    """Delete after confirmed SMTP acceptance; missing entries are already clean."""
    basename = _basename(ticket_id, fingerprint)
    try:
        (_directory(config) / basename).unlink(missing_ok=True)
    except OSError:
        raise SpoolError("spool_unavailable") from None


def cleanup_spooled_png(*, now: datetime, config: SpoolConfig, limit: int = 100) -> int:
    """Rotate fairly through at most limit headers; name enumeration is streaming O(N)."""
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise SpoolError("spool_invalid_input")
    instant = _timestamp(now)
    removed = 0
    try:
        directory = _directory(config)
        if not directory.exists():
            return 0
        for name in cleanup_batch(directory, directory / _CLEANUP_CURSOR, limit, _cleanup_name):
            path = directory / name
            try:
                if _TEMP_BASENAME.fullmatch(name):
                    metadata = path.lstat()
                    if stat.S_ISREG(metadata.st_mode) and metadata.st_mtime + config.ttl_seconds <= instant:
                        path.unlink(missing_ok=True)
                        removed += 1
                    continue
                value = _cleanup_header(path, config=config)
                if value is None or not value[0] <= instant < min(value[1], value[0] + config.ttl_seconds):
                    path.unlink(missing_ok=True)
                    removed += 1
            except FileNotFoundError:
                continue
        return removed
    except OSError:
        raise SpoolError("spool_unavailable") from None


def _timestamp(now: datetime) -> float:
    if not isinstance(now, datetime):
        raise SpoolError("spool_invalid_input")
    value = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return value.timestamp()


def _directory(config: SpoolConfig, *, create: bool = False) -> Path:
    root = config.private_dir
    directory = root / "ticket-spool"
    if root.is_symlink() or directory.is_symlink():
        raise SpoolError("spool_unavailable")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        os.chmod(directory, 0o700)
    return directory


def _basename(ticket_id: int, fingerprint: str) -> str:
    if (
        type(ticket_id) is not int
        or not 1 <= ticket_id <= 2**63 - 1
        or not isinstance(fingerprint, str)
        or _FINGERPRINT.fullmatch(fingerprint) is None
    ):
        raise SpoolError("spool_invalid_input")
    return f"{ticket_id}-{fingerprint}.spool"


def _read_regular(path: Path, maximum: int, *, read_size: int | None = None) -> tuple[bytes, int] | None:
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > maximum:
            return None
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(descriptor, "rb") as stream:
            current = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(current.st_mode)
                or current.st_size > maximum
                or (metadata.st_dev, metadata.st_ino) != (current.st_dev, current.st_ino)
            ):
                return None
            return stream.read(maximum + 1 if read_size is None else read_size), current.st_size
    except (FileNotFoundError, IsADirectoryError):
        return None


def _parse_header(raw: bytes, file_size: int, config: SpoolConfig) -> tuple[float, float, int, bytes] | None:
    if len(raw) != _HEADER.size:
        return None
    magic, created, expires, size, digest = _HEADER.unpack(raw)
    if (
        magic != _MAGIC
        or not math.isfinite(created)
        or not math.isfinite(expires)
        or expires <= created
        or expires - created > _MAX_TTL_SECONDS
        or not len(_PNG_SIGNATURE) <= size <= config.max_png_bytes
        or size + _HEADER.size != file_size
    ):
        return None
    return created, expires, size, digest


def _read(path: Path, *, config: SpoolConfig) -> tuple[float, float, bytes] | None:
    result = _read_regular(path, _HEADER.size + config.max_png_bytes)
    if result is None:
        return None
    raw, _ = result
    header = _parse_header(raw[: _HEADER.size], len(raw), config)
    if header is None:
        return None
    created, expires, _, digest = header
    png = raw[_HEADER.size :]
    if not png.startswith(_PNG_SIGNATURE) or hashlib.sha256(png).digest() != digest:
        return None
    return created, expires, png


def _cleanup_name(name: str) -> bool:
    return len(name) <= _CURSOR_LIMIT and (_BASENAME.fullmatch(name) is not None or _TEMP_BASENAME.fullmatch(name) is not None)


def _read_cleanup_cursor(path: Path, matches: Callable[[str], bool]) -> str:
    limit = _CURSOR_LIMIT + 1
    stored = _read_regular(path, limit, read_size=limit)
    if stored is None:
        return ""
    raw, _ = stored
    try:
        name = raw.decode("ascii").removesuffix("\n")
        return name if matches(name) else ""
    except UnicodeError:
        return ""


def cleanup_batch(directory: Path, cursor_path: Path, limit: int, matches: Callable[[str], bool]) -> Iterator[str]:
    """Visit up to limit matching files per pass, keeping progress in a private directory."""
    cursor = _read_cleanup_cursor(cursor_path, matches)
    # scandir has no portable persistent resume cookie. Enumerate names only;
    # nsmallest bounds memory and the following stat/header work to this budget.
    with os.scandir(directory) as entries:
        names = heapq.nsmallest(limit, (entry.name for entry in entries if matches(entry.name) and entry.name > cursor))
    if cursor and len(names) < limit:
        with os.scandir(directory) as entries:
            names.extend(heapq.nsmallest(limit - len(names), (entry.name for entry in entries if matches(entry.name) and entry.name <= cursor)))
    yield from names
    if names:
        atomic_write(cursor_path, names[-1].encode("ascii") + b"\n", temp_prefix=".ticket-")


def _cleanup_header(path: Path, *, config: SpoolConfig) -> tuple[float, float] | None:
    header = _read_header(path, config)
    return None if header is None else (header[0], header[1])


def _read_header(path: Path, config: SpoolConfig) -> tuple[float, float, int, bytes] | None:
    result = _read_regular(path, _HEADER.size + config.max_png_bytes, read_size=_HEADER.size)
    if result is None:
        return None
    raw, file_size = result
    return _parse_header(raw, file_size, config)
