"""Copy source-only snapshots for one disposable browser stand; never load project config."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import stat
from datetime import datetime, timezone

_EXCLUDED_NAMES = frozenset({
    ".git", ".env", ".npmrc", "pip.conf", "pip.ini", ".aws", ".codex", ".venv", "venv", "node_modules", "storage", "private",
    "build", "dist", ".svelte-kit", ".pytest_cache", ".ruff_cache", "__pycache__", ".coverage",
})
_EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".db", ".sqlite", ".sqlite3", ".sql", ".pem", ".key", ".log")
_MAX_FILE_BYTES = 128 * 1024 * 1024
_MAX_SNAPSHOT_BYTES = 1024 * 1024 * 1024
_MAX_SNAPSHOT_FILES = 20000


def excluded(name: str) -> bool:
    return name in _EXCLUDED_NAMES or name.startswith(".env.") or name.endswith(_EXCLUDED_SUFFIXES)


def _walk_error(error: OSError) -> None:
    raise error


def snapshot(source: Path, destination: Path, *, root_entries: frozenset[str] | None = None) -> dict[str, object]:
    """Do not follow source symlinks or copy persistent state into build contexts."""
    if not source.is_dir() or source.is_symlink():
        raise ValueError(f"A source directory is missing or linked: {source.name}")
    destination.mkdir(parents=True, exist_ok=False)
    digest = hashlib.sha256()
    count = 0
    total_bytes = 0
    for current, directories, files in os.walk(source, followlinks=False, onerror=_walk_error):
        current_path = Path(current)
        directories[:] = sorted(name for name in directories if not excluded(name) and not (current_path / name).is_symlink())
        relative = current_path.relative_to(source)
        if relative == Path(".") and root_entries is not None:
            directories[:] = [name for name in directories if name in root_entries]
            files = [name for name in files if name in root_entries]
        target = destination / relative
        target.mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            path = current_path / name
            if excluded(name) or path.is_symlink() or not path.is_file():
                continue
            if source not in path.resolve(strict=True).parents:
                raise ValueError("A source file resolves outside its source tree")
            size = path.stat().st_size
            if size > _MAX_FILE_BYTES or count >= _MAX_SNAPSHOT_FILES or total_bytes + size > _MAX_SNAPSHOT_BYTES:
                raise ValueError("Source snapshot exceeds its file/count/size limit")
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(descriptor, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise ValueError("Source snapshot contains a non-regular file")
                contents = file.read(_MAX_FILE_BYTES + 1)
            if len(contents) > _MAX_FILE_BYTES or total_bytes + len(contents) > _MAX_SNAPSHOT_BYTES:
                raise ValueError("Source file grew beyond the snapshot limit")
            (target / name).write_bytes(contents)
            digest.update((relative / name).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(contents).digest())
            count += 1
            total_bytes += len(contents)
    return {"files": count, "bytes": total_bytes, "sha256": digest.hexdigest()}


def git_info(repository: Path) -> dict[str, object]:
    def run(*arguments: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "--no-optional-locks", "-c", f"safe.directory={repository}", "-C", str(repository), *arguments],
                capture_output=True, text=True, timeout=5, check=False,
            )
            return result.stdout.strip() if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    revision = run("rev-parse", "HEAD")
    branch = run("branch", "--show-current")
    status = run("status", "--porcelain", "--untracked-files=normal")
    return {
        "revision": revision if revision and re.fullmatch(r"[0-9a-f]{40,64}", revision) else None,
        "branch": branch,
        "dirty": bool(status) if status is not None else None,
    }


def file_hash(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def prepare(repository: Path, output: Path, suite: str, local_bafser: bool, shop: Path | None = None) -> dict[str, object]:
    repository = repository.resolve(strict=True)
    output = output.resolve()
    bafser = (repository.parent / "bafser").resolve(strict=True) if local_bafser else None
    shop = (shop or repository.parent / "indiecon").resolve(strict=True) if suite != "admin" else None
    active_roots = [root for root in (repository, bafser, shop) if root is not None]
    if any(output == root or root in output.parents for root in active_roots):
        raise ValueError("E2E output must be outside every active source repository")
    if bafser is not None and not (bafser / "pyproject.toml").is_file():
        raise ValueError("E2E_LOCAL_BAFSER=1 requires the sibling bafser repository")
    if output.exists() and any(output.iterdir()):
        raise ValueError("E2E output directory must be empty")
    output.mkdir(parents=True, exist_ok=True)
    context = output / "context"
    context.mkdir()
    metadata: dict[str, object] = {
        "schemaVersion": 1,
        "preparedAt": datetime.now(timezone.utc).isoformat(),
        "suite": suite,
        "ticketSystem": git_info(repository),
        "sources": {},
        "dependencies": {},
    }
    sources: dict[str, object] = {}
    for name in ("backend", "frontend"):
        sources[name] = snapshot(repository / name, context / name)
    sources["e2e"] = snapshot(repository / "scripts" / "e2e", context / "scripts" / "e2e")
    if bafser is not None:
        sources["bafser"] = snapshot(bafser, context / "bafser", root_entries=frozenset({"src", "pyproject.toml", "README.md", "LICENSE"}))
        metadata["bafser"] = git_info(bafser)
    else:
        (context / "bafser").mkdir()
        (context / "bafser" / ".not-present").write_text("Install pinned backend requirements.\n", encoding="utf-8")
        metadata["bafser"] = {"source": "backend/requirements.txt"}
    if shop is not None:
        sources["shop"] = snapshot(shop, context / "shop")
        metadata["shop"] = git_info(shop)
    for name in ("admin", "shop", "certs", "results", "results/scanner"):
        (output / name).mkdir(parents=True, exist_ok=True)
    metadata["sources"] = sources
    metadata["dependencies"] = {
        "backendRequirementsSha256": file_hash(context / "backend" / "requirements.txt"),
        "frontendLockSha256": file_hash(context / "frontend" / "package-lock.json"),
        "browserLockSha256": file_hash(context / "scripts" / "e2e" / "package-lock.json"),
        "shopLockSha256": file_hash(context / "shop" / "package-lock.json"),
    }
    (output / "results" / "provenance.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--suite", choices=("admin", "checkout", "all"), required=True)
    parser.add_argument("--shop", type=Path)
    parser.add_argument("--local-bafser", action="store_true")
    arguments = parser.parse_args()
    metadata = prepare(arguments.repository, arguments.output, arguments.suite, arguments.local_bafser, arguments.shop)
    print(json.dumps({"output": str(arguments.output.resolve()), "suite": arguments.suite, "sources": metadata["sources"]}))


if __name__ == "__main__":
    main()
