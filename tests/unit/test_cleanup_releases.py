import os
from pathlib import Path
import time

import pytest

from scripts.admin_build import activate
from scripts.cleanup_releases import DAY, cleanup


def _old(path: Path):
    past = time.time() - 45 * DAY
    os.utime(path, (past, past))


@pytest.fixture
def deployment(tmp_path: Path):
    base = tmp_path / "ticketsystem"
    public = tmp_path / "public_html"
    root = public / "build"
    builds = [root / f"{i:016x}" for i in range(10)]
    for build in builds:
        build.mkdir(parents=True)
        (build / "index.html").touch()
        _old(build)
    releases = [base / "releases" / f"2026010{i + 1}_120000_1234abcd" for i in range(7)]
    for release, build in zip(releases, builds):
        (release / "scripts").mkdir(parents=True)
        (release / "main.py").touch()
        (release / "scripts/admin_build.py").touch()
        (release / "build").mkdir()
        (release / "build/index.html").write_text(f'<script src="/build/{build.name}/static/index.js"></script>')
        _old(release)
    for link, wsgi, release in [(base / "current", public / "index.wsgi", releases[1]),
                                (base / "current.previous", base / "index.wsgi.previous", releases[0])]:
        link.symlink_to(release)
        wsgi.write_text(f"BASE_DIR = {str(release)!r}\n")
    activate(public, "prod", builds[1].name)
    activate(public, "stage", builds[7].name)
    return base, releases, builds


def test_preview_then_cleanup_preserves_active_previous_recent_and_stage(deployment, capsys):
    base, releases, builds = deployment
    public = base.parent / "public_html"
    activate(public, "stage", builds[8].name)
    os.utime(releases[3])
    (releases[2] / "storage").symlink_to(base)
    _old(releases[2])
    unknown = builds[0].parent / "user-files"
    unknown.mkdir()
    indirect = releases[0].parent / "20251111_131415_abcdef01"
    indirect.symlink_to(releases[0])
    cleanup(base)
    preview = capsys.readouterr().out
    assert "MiB" in preview and str(releases[2]) in preview and str(builds[9]) in preview
    assert "К удалению 3," in preview and "оставить" in preview and str(releases[0]) in preview
    assert releases[2].is_dir() and builds[9].is_dir()
    cleanup(base, apply=True)
    assert unknown.is_dir() and indirect.is_symlink()
    assert [i for i, path in enumerate(releases) if not path.exists()] == [2]
    assert [i for i, path in enumerate(builds) if not path.exists()] == [2, 9]


@pytest.mark.parametrize("problem", ["lock", "pending", "wsgi", "stage", "previous", "redirect"])
def test_cleanup_stops_before_removing_anything(deployment, problem):
    base, releases, builds = deployment
    root = builds[0].parent
    if problem == "lock":
        (base / ".deploy-lock").mkdir()
    elif problem == "pending":
        (base / ".activation-pending").touch()
    elif problem == "wsgi":
        (root.parent / "index.wsgi").write_text(f"BASE_DIR = {str(releases[2])!r}")
    elif problem == "stage":
        (root / "stage").unlink()
        (root / "stage").symlink_to("unknown")
    elif problem == "previous":
        (base / "current.previous").unlink()
    else:
        root.rename(root.parent / "moved")
        root.symlink_to("moved")
    with pytest.raises((OSError, ValueError)):
        cleanup(base, apply=True)
    assert releases[2].is_dir() and builds[9].is_dir()
    assert (base / ".deploy-lock").exists() == (problem == "lock")
