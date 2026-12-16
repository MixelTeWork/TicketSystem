"""Source snapshot regressions; no application import, DB, Docker or external IO."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

_SOURCE = Path(__file__).resolve().parents[1] / "prepare.py"
_SPEC = importlib.util.spec_from_file_location("e2e_prepare", _SOURCE)
assert _SPEC is not None and _SPEC.loader is not None
prepare = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(prepare)


class PrepareChecks(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ticketsystem-source-check-", dir=os.environ.get("E2E_TEST_TEMP_DIR"))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repository = self.root / "TicketSystem"
        for folder in ("backend", "frontend", "scripts/e2e"):
            (self.repository / folder).mkdir(parents=True)
        (self.repository / "backend/requirements.txt").write_text("bafser==2.19.0\n", encoding="utf-8")
        (self.repository / "frontend/package-lock.json").write_text("{}", encoding="utf-8")
        (self.repository / "scripts/e2e/package-lock.json").write_text("{}", encoding="utf-8")

    def test_no_secrets_build_outputs_or_symlinks(self) -> None:
        backend = self.repository / "backend"
        for name in (".env", ".env.production", ".npmrc", "pip.conf", "pip.ini", "dump.sql", "client.key", "server.pem", "old.log"):
            (backend / name).write_text("synthetic-secret-canary", encoding="utf-8")
        for name in ("storage", "private", "node_modules", ".git", "__pycache__"):
            (backend / name).mkdir()
            (backend / name / "do-not-copy").write_text("synthetic-secret-canary", encoding="utf-8")
        secret = self.root / "outside-secret"
        secret.write_text("synthetic-secret-canary", encoding="utf-8")
        (backend / "linked-file").symlink_to(secret)
        (backend / "linked-dir").symlink_to(self.root, target_is_directory=True)
        output = self.root / "run"

        result = prepare.prepare(self.repository, output, "admin", False)

        self.assertEqual([path.name for path in (output / "context/backend").rglob("*")], ["requirements.txt"])
        self.assertTrue((output / "context/bafser/.not-present").is_file())
        self.assertEqual(result["sources"]["backend"]["files"], 1)
        self.assertEqual(len(result["dependencies"]["backendRequirementsSha256"]), 64)
        self.assertNotIn("synthetic-secret-canary", (output / "results/provenance.json").read_text(encoding="utf-8"))

    def test_nonempty_output_is_never_overwritten(self) -> None:
        output = self.root / "run"
        output.mkdir()
        sentinel = output / "keep"
        sentinel.write_text("keep", encoding="utf-8")

        with self.assertRaises(ValueError):
            prepare.prepare(self.repository, output, "admin", False)

        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    def test_output_cannot_live_inside_the_repository(self) -> None:
        output = self.repository / "backend/run"

        with self.assertRaises(ValueError):
            prepare.prepare(self.repository, output, "admin", False)

        self.assertFalse(output.exists())

    def test_output_inside_local_library_src_is_rejected_before_context_write(self) -> None:
        library = self.root / "bafser"
        (library / "src").mkdir(parents=True)
        (library / "pyproject.toml").write_text('[project]\nname="bafser"\n', encoding="utf-8")
        output = library / "src/run"
        output.mkdir()

        with self.assertRaises(ValueError):
            prepare.prepare(self.repository, output, "admin", True)

        self.assertEqual(list(output.iterdir()), [])
        self.assertFalse((output / "context").exists())

    def test_output_inside_custom_shop_is_rejected_before_context_write(self) -> None:
        shop = self.root / "custom-shop"
        (shop / "src").mkdir(parents=True)
        output = shop / "src/run"
        output.mkdir()

        with self.assertRaises(ValueError):
            prepare.prepare(self.repository, output, "checkout", False, shop)

        self.assertEqual(list(output.iterdir()), [])
        self.assertFalse((output / "context").exists())

    def test_unreadable_directory_does_not_silently_truncate_the_snapshot(self) -> None:
        source = self.root / "input"
        blocked = source / "help"
        blocked.mkdir(parents=True)
        (blocked / "article.md").write_text("Must not silently disappear", encoding="utf-8")
        scandir = os.scandir

        def checked_scandir(path):
            if Path(path) == blocked:
                raise PermissionError("Synthetic inaccessible source directory")
            return scandir(path)

        with patch.object(prepare.os, "scandir", side_effect=checked_scandir), self.assertRaises(PermissionError):
            prepare.snapshot(source, self.root / "output")

    def test_file_size_limit_is_applied_before_copy(self) -> None:
        source = self.root / "input"
        source.mkdir()
        (source / "large").write_bytes(b"x" * 1025)

        with patch.object(prepare, "_MAX_FILE_BYTES", 1024), self.assertRaises(ValueError):
            prepare.snapshot(source, self.root / "output")

        self.assertFalse((self.root / "output/large").exists())

    def test_total_and_count_limits_bound_the_snapshot(self) -> None:
        source = self.root / "input"
        source.mkdir()
        (source / "one").write_bytes(b"xx")
        (source / "two").write_bytes(b"xx")

        with patch.object(prepare, "_MAX_SNAPSHOT_BYTES", 3), self.assertRaises(ValueError):
            prepare.snapshot(source, self.root / "size-output")
        with patch.object(prepare, "_MAX_SNAPSHOT_FILES", 1), self.assertRaises(ValueError):
            prepare.snapshot(source, self.root / "count-output")

        self.assertEqual(len(list((self.root / "size-output").iterdir())), 1)
        self.assertEqual(len(list((self.root / "count-output").iterdir())), 1)

    def test_checkout_uses_the_explicit_sibling_snapshot(self) -> None:
        shop = self.root / "indiecon"
        shop.mkdir()
        (shop / "package-lock.json").write_text('{"synthetic":true}', encoding="utf-8")
        output = self.root / "run"

        result = prepare.prepare(self.repository, output, "checkout", False)

        self.assertEqual((output / "context/shop/package-lock.json").read_text(encoding="utf-8"), '{"synthetic":true}')
        self.assertEqual(result["sources"]["shop"]["files"], 1)
        self.assertEqual(len(result["dependencies"]["shopLockSha256"]), 64)

    def test_local_library_is_opt_in_and_uses_only_package_files(self) -> None:
        library = self.root / "bafser"
        library.mkdir()
        (library / "pyproject.toml").write_text('[project]\nname="bafser"\n', encoding="utf-8")
        (library / "not-a-package-file").write_text("must not be copied", encoding="utf-8")
        output = self.root / "run"

        result = prepare.prepare(self.repository, output, "admin", True)

        self.assertTrue((output / "context/bafser/pyproject.toml").is_file())
        self.assertEqual(result["sources"]["bafser"]["files"], 1)
        self.assertFalse((output / "context/bafser/not-a-package-file").exists())


if __name__ == "__main__":
    unittest.main()
