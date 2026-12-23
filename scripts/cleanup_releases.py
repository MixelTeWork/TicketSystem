"""Preview or remove old Timeweb deployments. Run from the current release."""

import argparse
import ast
from datetime import datetime
from pathlib import Path
import re
import shutil
import time

from scripts.admin_build import BUILD_ID, RESOURCE, build_lock

RELEASE = re.compile(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{8}")
DAY = 86400


def _directories(root: Path, pattern: re.Pattern[str]) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Expected a regular directory: {root}")
    return sorted((entry for entry in root.iterdir()
                   if pattern.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir()), reverse=True)


def _pointer(link: Path, candidates: list[Path]) -> Path:
    if not link.is_symlink() or (target := link.resolve(strict=True)) not in candidates:
        raise ValueError(f"Invalid deployment link: {link}")
    return target


def _verify_wsgi(path: Path, release: Path) -> None:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "BASE_DIR" for t in node.targets):
            if isinstance(node.value, ast.Constant) and node.value.value == str(release):
                return
            break
    raise ValueError(f"WSGI does not match {release}: {path}")


def _plan(base: Path, public: Path, now: float) -> list[tuple[Path, bool]]:
    releases = _directories(base / "releases", RELEASE)
    current = _pointer(base / "current", releases)
    _verify_wsgi(public / "index.wsgi", current)
    keep = {current, *releases[:3]}
    previous = base / "current.previous"
    backup = base / "index.wsgi.previous"
    if previous.is_symlink() or previous.exists() or backup.exists():
        target = _pointer(previous, releases)
        _verify_wsgi(backup, target)
        keep.add(target)
    keep.update(path for path in releases if now - path.stat().st_mtime < 7 * DAY)

    root = public / "build"
    builds = _directories(root, BUILD_ID)
    protected = {_pointer(root / "prod", builds)}
    stage = root / "stage"
    if stage.is_symlink() or stage.exists():
        protected.add(_pointer(stage, builds))
    for release in keep:
        if not (release / "scripts/admin_build.py").is_file():
            continue
        index = release / "build/index.html"
        match = RESOURCE.search(index.read_text(encoding="utf-8"))
        if not match:
            raise ValueError(f"Unknown build in {index}")
        protected.add(root / match[1])

    plan = [(path, path not in keep) for path in releases if (path / "main.py").is_file()]
    plan.extend((path, path not in protected and now - path.stat().st_mtime >= 30 * DAY)
                for path in builds if (path / "index.html").is_file())
    return plan


def _size(directory: Path) -> int:
    return sum(entry.lstat().st_size for entry in directory.rglob("*") if not entry.is_symlink() and entry.is_file())


def cleanup(base: Path, *, apply: bool = False) -> None:
    public = base.parent / "public_html"
    lock = base / ".deploy-lock"
    lock.mkdir()
    try:
        if (base / ".activation-pending").exists() or public.is_symlink():
            raise ValueError("Check pending deployment and public_html before cleaning up")
        with build_lock(public):
            remove = []
            total = 0
            for path, eligible in _plan(base, public, time.time()):
                modified = datetime.fromtimestamp(path.stat().st_mtime)
                size = _size(path)
                action = "удалить" if eligible else "оставить"
                print(f"{action:8}  {modified:%Y-%m-%d}  {size / 1024**2:9.1f} MiB  {path}")
                if eligible:
                    total += size
                    remove.append(path)
            print(f"К удалению {len(remove)}, {total / 1024**2:.1f} MiB")
            if not apply:
                print("Предпросмотр. Для удаления запустите команду с --apply.")
                return
            for path in remove:
                shutil.rmtree(path)
                print(f"Удалено {path}")
    finally:
        lock.rmdir()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Delete the listed directories")
    args = parser.parse_args()
    try:
        release = Path(__file__).resolve().parents[1]
        if release.parent.name != "releases" or not RELEASE.fullmatch(release.name):
            raise ValueError("Run from ~/ticketsystem/current on the server")
        cleanup(release.parent.parent, apply=args.apply)
    except (OSError, ValueError, SyntaxError) as error:
        parser.exit(1, f"Очистка остановлена. {error}\n")
