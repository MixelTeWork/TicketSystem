from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import stat
import traceback

import pytest

from services.sales.spool import SpoolConfig, SpoolError, cleanup_spooled_png, delete_spooled_png, load_spooled_png, store_spooled_png
import services.sales.spool as spool

NOW = datetime(2026, 11, 20, 10, 30)
FINGERPRINT = "a" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"fixture-png-content" * 10


@pytest.fixture
def config(tmp_path: Path) -> SpoolConfig:
    return SpoolConfig(tmp_path / "private", max_png_bytes=1024)


def cache_file(config: SpoolConfig, ticket_id: int = 101) -> Path:
    return config.private_dir / "ticket-spool" / f"{ticket_id}-{FINGERPRINT}.spool"


def test_private_atomic_cache_roundtrip_and_acceptance_cleanup(config: SpoolConfig):
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) is None
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) == PNG
    assert load_spooled_png(101, "b" * 64, now=NOW, config=config) is None
    assert list(cache_file(config).parent.iterdir()) == [cache_file(config)]
    if os.name != "nt":
        assert stat.S_IMODE(config.private_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(cache_file(config).parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(cache_file(config).stat().st_mode) == 0o600
    delete_spooled_png(101, FINGERPRINT, config=config)
    delete_spooled_png(101, FINGERPRINT, config=config)
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) is None


def test_ttl_exact_boundary_future_entries_and_shortened_configuration(config: SpoolConfig):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    assert load_spooled_png(101, FINGERPRINT, now=NOW + timedelta(hours=24, microseconds=-1), config=config) == PNG
    assert load_spooled_png(101, FINGERPRINT, now=NOW + timedelta(hours=24), config=config) is None
    assert load_spooled_png(101, FINGERPRINT, now=NOW - timedelta(seconds=1), config=config) is None
    assert load_spooled_png(101, FINGERPRINT, now=NOW + timedelta(seconds=60), config=replace(config, ttl_seconds=60)) is None


def test_cleanup_removes_expired_and_corrupt_entries_but_keeps_current_png(config: SpoolConfig):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW - timedelta(hours=24), config=config)
    store_spooled_png(102, FINGERPRINT, PNG, now=NOW, config=config)
    store_spooled_png(103, FINGERPRINT, PNG, now=NOW, config=config)
    cache_file(config, 103).write_bytes(b"corrupt")
    assert cleanup_spooled_png(now=NOW, config=config) == 2
    assert not cache_file(config).exists() and not cache_file(config, 103).exists()
    assert load_spooled_png(102, FINGERPRINT, now=NOW, config=config) == PNG


@pytest.mark.parametrize("corruption", ["truncated", "digest", "oversized", "extra"])
def test_corrupt_or_unbounded_cache_is_a_miss(config: SpoolConfig, corruption: str):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    path = cache_file(config)
    raw = path.read_bytes()
    values = {"truncated": raw[:7], "digest": raw[:-1] + bytes([raw[-1] ^ 1]), "oversized": b"x" * 2048, "extra": raw + b"extra"}
    path.write_bytes(values[corruption])
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) is None


@pytest.mark.parametrize("ticket_id,fingerprint", [(True, FINGERPRINT), (0, FINGERPRINT), (101, "../../outside"), (101, "A" * 64)])
def test_paths_use_only_validated_ticket_ids_and_hashes(config: SpoolConfig, ticket_id, fingerprint):
    for operation in (
        lambda: store_spooled_png(ticket_id, fingerprint, PNG, now=NOW, config=config),
        lambda: load_spooled_png(ticket_id, fingerprint, now=NOW, config=config),
        lambda: delete_spooled_png(ticket_id, fingerprint, config=config),
    ):
        with pytest.raises(SpoolError, match="^spool_invalid_input$"):
            operation()
    assert not config.private_dir.exists()


@pytest.mark.parametrize("changes", [{"max_png_bytes": True}, {"max_png_bytes": 7}, {"ttl_seconds": 0}, {"ttl_seconds": 86401}])
def test_limits_never_allow_more_than_one_day(config: SpoolConfig, changes: dict):
    with pytest.raises(ValueError):
        replace(config, **changes)


@pytest.mark.parametrize("png", [b"not-png", b"\x89PNG\r\n\x1a\n" + b"x" * 1024])
def test_invalid_or_oversized_png_never_creates_a_cache_entry(config: SpoolConfig, png: bytes):
    with pytest.raises(SpoolError, match="^spool_invalid_png$"):
        store_spooled_png(101, FINGERPRINT, png, now=NOW, config=config)
    assert not config.private_dir.exists()


def test_failed_atomic_replace_keeps_old_entry_and_removes_temporary_file(config: SpoolConfig, monkeypatch):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)

    def fail_replace(source, destination):
        raise OSError("private-path-must-not-leak")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(SpoolError) as error:
        store_spooled_png(101, FINGERPRINT, PNG + b"changed", now=NOW, config=config)
    assert error.value.code == "spool_unavailable"
    assert "private-path-must-not-leak" not in "".join(traceback.format_exception(error.type, error.value, error.tb))
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) == PNG
    assert list(cache_file(config).parent.iterdir()) == [cache_file(config)]


def test_cleanup_is_bounded_and_ignores_unrelated_files(config: SpoolConfig):
    for ticket_id in range(101, 106):
        store_spooled_png(ticket_id, FINGERPRINT, PNG, now=NOW - timedelta(days=1), config=config)
    unrelated = cache_file(config).parent / "do-not-touch.txt"
    unrelated.write_text("unrelated", encoding="utf-8")
    assert cleanup_spooled_png(now=NOW, config=config, limit=2) <= 2
    assert unrelated.read_text(encoding="utf-8") == "unrelated"
    assert len(list(cache_file(config).parent.glob("*.spool"))) >= 3


def test_cleanup_cursor_reaches_expired_tail_behind_continuously_fresh_prefix(config: SpoolConfig):
    prefix = (101, 102, 103, 104)
    tail = (201, 202)
    for ticket_id in prefix:
        store_spooled_png(ticket_id, FINGERPRINT, PNG, now=NOW, config=config)
    for ticket_id in tail:
        store_spooled_png(ticket_id, FINGERPRINT, PNG, now=NOW - timedelta(days=1), config=config)
    assert cleanup_spooled_png(now=NOW, config=config, limit=2) == 0
    cursor = cache_file(config).parent / ".cleanup-cursor"
    assert cursor.read_text(encoding="ascii").strip() == cache_file(config, 102).name
    # Replacing the first files must not move the next call back to the prefix.
    for ticket_id in prefix:
        store_spooled_png(ticket_id, FINGERPRINT, PNG, now=NOW, config=config)
    assert cleanup_spooled_png(now=NOW, config=config, limit=2) == 0
    assert cleanup_spooled_png(now=NOW, config=config, limit=2) == 2
    assert all(not cache_file(config, ticket_id).exists() for ticket_id in tail)
    assert all(load_spooled_png(ticket_id, FINGERPRINT, now=NOW, config=config) == PNG for ticket_id in prefix)
    # The saved cursor may refer to a removed entry; wrap still visits the start.
    assert cleanup_spooled_png(now=NOW + timedelta(days=1), config=config, limit=2) == 2
    if os.name != "nt":
        assert stat.S_IMODE(cursor.stat().st_mode) == 0o600


def test_cleanup_reads_only_headers_without_hashing_png_bodies(config: SpoolConfig, monkeypatch):
    for ticket_id in range(101, 105):
        store_spooled_png(ticket_id, FINGERPRINT, PNG, now=NOW, config=config)
    original_fdopen = os.fdopen
    read_sizes = []

    class HeaderReads:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, size=-1):
            read_sizes.append(size)
            assert 0 < size <= 129
            return self.stream.read(size)

    def tracked_fdopen(*args, **kwargs):
        return HeaderReads(original_fdopen(*args, **kwargs))

    def forbidden_hash(*args, **kwargs):
        pytest.fail("GC must not hash a PNG body")

    monkeypatch.setattr(os, "fdopen", tracked_fdopen)
    monkeypatch.setattr(spool.hashlib, "sha256", forbidden_hash)
    assert cleanup_spooled_png(now=NOW, config=config, limit=2) == 0
    assert read_sizes == [64, 64]
    read_sizes.clear()
    assert cleanup_spooled_png(now=NOW, config=config, limit=2) == 0
    assert read_sizes == [129, 64, 64]


def test_cleanup_body_corruption_is_checked_only_when_the_png_is_loaded(config: SpoolConfig):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    path = cache_file(config)
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    assert cleanup_spooled_png(now=NOW, config=config) == 0
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) is None
    assert cleanup_spooled_png(now=NOW + timedelta(days=1), config=config) == 1


def test_invalid_cleanup_cursor_is_ignored_and_atomic_replace_keeps_it_private(config: SpoolConfig):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    store_spooled_png(102, FINGERPRINT, PNG, now=NOW - timedelta(days=1), config=config)
    cursor = cache_file(config).parent / ".cleanup-cursor"
    cursor.write_bytes(b"../../outside\n")
    assert cleanup_spooled_png(now=NOW, config=config, limit=1) == 0
    assert cursor.read_text(encoding="ascii").strip() == cache_file(config).name
    assert cleanup_spooled_png(now=NOW, config=config, limit=1) == 1
    assert not list(cache_file(config).parent.glob(".ticket-*.tmp"))
    if os.name != "nt":
        assert stat.S_IMODE(cursor.stat().st_mode) == 0o600


def test_failed_cleanup_cursor_replace_keeps_previous_progress_without_temporary_files(config: SpoolConfig, monkeypatch):
    for ticket_id in range(101, 104):
        store_spooled_png(ticket_id, FINGERPRINT, PNG, now=NOW, config=config)
    assert cleanup_spooled_png(now=NOW, config=config, limit=1) == 0
    cursor = cache_file(config).parent / ".cleanup-cursor"
    previous = cursor.read_bytes()

    def fail_replace(source, destination):
        raise OSError("private-path-must-not-leak")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(SpoolError, match="^spool_unavailable$"):
        cleanup_spooled_png(now=NOW, config=config, limit=1)
    assert cursor.read_bytes() == previous
    assert not list(cache_file(config).parent.glob(".ticket-*.tmp"))


def test_cleanup_removes_only_stale_private_temporary_entries(config: SpoolConfig):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    stale = cache_file(config).parent / ".ticket-12345678.tmp"
    active = cache_file(config).parent / ".ticket-abcdefgh.tmp"
    stale.write_bytes(b"partial-private-file")
    active.write_bytes(b"active-private-file")
    instant = NOW.replace(tzinfo=timezone.utc).timestamp()
    os.utime(stale, (instant - 86400, instant - 86400))
    os.utime(active, (instant, instant))
    assert cleanup_spooled_png(now=NOW, config=config) == 1
    assert not stale.exists() and active.exists()


@pytest.mark.skipif(os.name == "nt", reason="Symlink creation requires privileges on Windows")
def test_spool_directory_symlink_cannot_escape_private_root(config: SpoolConfig, tmp_path: Path):
    config.private_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (config.private_dir / "ticket-spool").symlink_to(outside, target_is_directory=True)
    with pytest.raises(SpoolError, match="^spool_unavailable$"):
        store_spooled_png(101, FINGERPRINT, PNG, now=NOW, config=config)
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="Symlink creation requires privileges on Windows")
def test_cache_file_symlink_is_a_miss_and_cleanup_never_changes_its_target(config: SpoolConfig, tmp_path: Path):
    store_spooled_png(102, FINGERPRINT, PNG, now=NOW, config=config)
    outside = tmp_path / "outside"
    outside.write_bytes(b"private-target")
    cache_file(config).symlink_to(outside)
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) is None
    cleanup_spooled_png(now=NOW, config=config)
    assert outside.read_bytes() == b"private-target" and not cache_file(config).is_symlink()


def test_aware_and_naive_utc_use_the_same_cache_age(config: SpoolConfig):
    store_spooled_png(101, FINGERPRINT, PNG, now=NOW.replace(tzinfo=timezone.utc), config=config)
    assert load_spooled_png(101, FINGERPRINT, now=NOW, config=config) == PNG
