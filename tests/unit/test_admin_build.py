from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import admin_build
from scripts.admin_build import activate, prepare


def test_windows_build_lock_excludes_a_second_operation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    public = tmp_path / "public_html"
    public.mkdir()
    monkeypatch.setattr(admin_build, "os", SimpleNamespace(name="nt"))
    with admin_build.build_lock(public):
        with pytest.raises(BlockingIOError), admin_build.build_lock(public):
            pytest.fail("The second operation must not enter the critical section")
    with admin_build.build_lock(public):
        assert not list(public.iterdir())


def test_publish_is_immutable_and_never_follows_private_links(tmp_path: Path):
    public = tmp_path / "public"
    public.mkdir()
    build = tmp_path / "build"
    (build / "static").mkdir(parents=True)
    (build / "index.html").write_text('<script src="/build/1234567890abcdef/static/app.js"></script>', encoding="utf-8")
    bundle = build / "static" / "app.js"
    bundle.write_text("ready", encoding="utf-8")
    version = prepare(tmp_path, public)
    assert prepare(tmp_path, public) == version
    activate(public, "stage", version)
    bundle.write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        prepare(tmp_path, public)
    assert (public / "build" / "stage" / "static" / "app.js").read_text(encoding="utf-8") == "ready"
    (build / ".env").touch()
    with pytest.raises(ValueError, match="Unexpected"):
        prepare(tmp_path, public)
    (build / ".env").unlink()
    (build / "assets").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="Unexpected"):
        prepare(tmp_path, public)
    activate(public, "prod", version)
    activate(public, "prod", None)
    assert not (public / "build" / "prod").is_symlink()
    assert (public / "build" / "stage").is_dir()
