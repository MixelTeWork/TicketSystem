"""Publish only the tested Vite artifact, without exposing a release or shared storage."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import tempfile

BUILD_ID = re.compile(r"[0-9a-f]{16}")
RESOURCE = re.compile(r'"/build/([0-9a-f]{16})/static/[\w.-]+\.js"')
PUBLIC_TYPES = {".html", ".js", ".css", ".json", ".svg", ".png", ".jpg", ".jpeg", ".ico", ".webp", ".txt",
                ".mp3", ".wav", ".woff", ".woff2", ".ttf", ".wasm"}


def _files(build: Path) -> list[Path]:
    if build.is_symlink() or not build.is_dir():
        raise ValueError(f"Expected a build directory at {build}")
    files: list[Path] = []
    for path in build.rglob("*"):
        if path.is_symlink() or path.name.startswith("."):
            raise ValueError(f"Unexpected build entry: {path}")
        if path.is_dir():
            continue
        if not path.is_file() or path.suffix.lower() not in PUBLIC_TYPES:
            raise ValueError(f"Unexpected build file: {path}")
        files.append(path.relative_to(build))
    return sorted(files)


def prepare(release: Path, public: Path) -> str:
    build = release / "build"
    files = _files(build)
    html = (build / "index.html").read_text(encoding="utf-8")
    match = RESOURCE.search(html)
    if not match:
        raise ValueError("Missing versioned admin bundle in build/index.html")
    version = match[1]
    if Path(match[0].strip('"').removeprefix(f"/build/{version}/")) not in files:
        raise ValueError("Missing JavaScript entry point")
    root = public / "build"
    if root.is_symlink():
        raise ValueError("public_html/build must be a regular directory")
    if not root.exists():
        root.mkdir(mode=0o755, exist_ok=True)
        root.chmod(0o755)  # stage.sh runs with umask 077.
    target = root / version
    if not target.exists() and not target.is_symlink():
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            copy = Path(tmp) / version
            for name in files:
                output = copy / name
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(build / name, output)
                output.chmod(0o644)
            for directory in [copy, *copy.rglob("*")]:
                if directory.is_dir():
                    directory.chmod(0o755)
            copy.rename(target)
    elif _files(target) != files or any((build / name).read_bytes() != (target / name).read_bytes() for name in files):
        raise ValueError(f"Public build {version} differs from the release")
    return version


@contextmanager
def build_lock(public: Path):
    """Stage and production share the same build directory on Timeweb."""
    if os.name == "nt":
        from utils.file_lock import try_file_lock

        with try_file_lock(public.parent / ".admin-build.lock") as acquired:
            if not acquired:
                raise BlockingIOError("Another admin build operation is running")
            yield
        return

    import fcntl

    fd = os.open(public, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def activate(public: Path, slot: str, version: str | None) -> None:
    with build_lock(public):
        _switch_build(public, slot, version)


def _switch_build(public: Path, slot: str, version: str | None) -> None:
    root = public / "build"
    if slot not in ("prod", "stage") or root.is_symlink():
        raise ValueError("Invalid public build slot")
    link = root / slot
    if link.is_symlink():
        if not BUILD_ID.fullmatch(str(link.readlink())):
            raise ValueError(f"Unmanaged link: {link}")
        # Start the retention period when the slot stops serving this bundle.
        old = root / link.readlink()
        if not old.is_symlink() and old.is_dir():
            os.utime(old, follow_symlinks=False)
    elif link.exists():
        raise ValueError(f"Unmanaged path: {link}")
    if version is None:
        # Rollback to a release predating public builds. Apache falls back to its WSGI.
        link.unlink(missing_ok=True)
        return
    if not BUILD_ID.fullmatch(version) or (root / version).is_symlink() or not (root / version / "index.html").is_file():
        raise ValueError("Incomplete public build")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        pending = Path(tmp) / slot
        pending.symlink_to(version)
        pending.replace(link)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "activate", "rollback"))
    parser.add_argument("release", type=Path)
    parser.add_argument("public", type=Path)
    args = parser.parse_args()
    if args.action == "rollback" and not (args.release / "scripts" / "admin_build.py").is_file():
        activate(args.public, "prod", None)
    else:
        build_id = prepare(args.release, args.public)
        if args.action != "prepare":
            activate(args.public, "prod", build_id)
        print(f"Admin build {build_id} ({args.action})")
