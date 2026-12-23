from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

fcntl = pytest.importorskip("fcntl")
pytestmark = pytest.mark.skipif(not shutil.which("flock") or not shutil.which("bash"), reason="Release launchers target Linux")


def release_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    repository = Path(__file__).resolve().parents[3]
    base = tmp_path / "account" / "tickets with spaces"
    public = base.parent / "public_html"
    public.mkdir(parents=True)
    (base / "storage").mkdir(parents=True)
    for script in ("worker.sh", "rollback.sh"):
        shutil.copyfile(repository / script, base / script)
    old = base / "releases" / "old"
    new = base / "releases" / "new"
    for release in (old, new):
        (release / "venv" / "bin").mkdir(parents=True)
        (release / "main.py").write_text("", encoding="utf-8")
        (release / "scripts").mkdir()
        (release / "scripts" / "sales_worker.py").write_text("", encoding="utf-8")
        python = release / "venv" / "bin" / "python"
        python.write_text(
            '#!/usr/bin/env bash\n'
            f'if [[ "${{1:-}}" == - ]]; then exec {shlex.quote(sys.executable)} "$@"; fi\n'
            'printf "%s\\n" "$PWD" "$TICKETSYSTEM_STORAGE_DIR" "$@"\n',
            encoding="utf-8",
        )
        python.chmod(0o700)
    (base / "current").symlink_to(new)
    (base / "current.previous").symlink_to(old)
    write_wsgi(base / "index.wsgi.previous", old)
    write_wsgi(public / "index.wsgi", new)
    return base, old, new


def write_wsgi(path: Path, release: Path) -> None:
    path.write_text(f"BASE_DIR = {str(release)!r}\nAPPLICATION_LABEL = {release.name!r}\n", encoding="utf-8")


def run_script(base: Path, script: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(base / script), *args], capture_output=True, text=True, timeout=10, env=env)


def failing_mv_environment(base: Path, *, fail_restoration: bool) -> tuple[dict[str, str], Path]:
    real_mv = shutil.which("mv")
    assert real_mv is not None
    directory = base / "fault-bin"
    directory.mkdir()
    wrapper = directory / "mv"
    wrapper.write_text(
        '#!/usr/bin/env bash\n'
        'set -euo pipefail\n'
        'if [[ "${@: -1}" == "$FAIL_WSGI_DEST" ]]; then\n'
        '    printf "wsgi\\n" > "$FAIL_MV_STATE"\n'
        '    exit 73\n'
        'fi\n'
        'if [[ "$FAIL_RESTORATION" == 1 && -f "$FAIL_MV_STATE" && "${@: -1}" == "$FAIL_CURRENT_DEST" ]]; then\n'
        '    printf "restoration\\n" >> "$FAIL_MV_STATE"\n'
        '    exit 74\n'
        'fi\n'
        f'exec {shlex.quote(real_mv)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    state = base / "mv-fault-state"
    environment = dict(os.environ)
    environment.update({
        "PATH": str(directory) + os.pathsep + environment.get("PATH", ""),
        "FAIL_WSGI_DEST": str(base.parent / "public_html" / "index.wsgi"),
        "FAIL_CURRENT_DEST": str(base / "current"),
        "FAIL_MV_STATE": str(state),
        "FAIL_RESTORATION": "1" if fail_restoration else "0",
    })
    return environment, state


def prepare_deploy_activation(base: Path, release: Path) -> str:
    # Run the production switch block, without download/setup/network activity.
    source = (Path(__file__).resolve().parents[3] / "deploy.sh").read_text(encoding="utf-8")
    begin = source.index('echo "Activating $VERSION"\n')
    end = source.index("\nNEXT_WRITTEN=0", begin) + len("\nNEXT_WRITTEN=0")
    script = "activate-release.sh"
    (base / script).write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\n'
        f'BASE={shlex.quote(str(base))}\n'
        f'PUBLIC={shlex.quote(str(base.parent / "public_html"))}\n'
        f'RELEASE={shlex.quote(str(release))}\n'
        'VERSION=test\nNEXT_WRITTEN=1\n'
        'fail() { echo "ERROR: $*" >&2; exit 1; }\n'
        'exec 9>"$BASE/.release-switch.lock"\nflock -x 9\n'
        + source[begin:end] + "\n",
        encoding="utf-8",
    )
    return script


def test_retry_preserves_the_last_verified_wsgi_and_release(tmp_path: Path):
    base, old, new = release_tree(tmp_path)
    public = base.parent / "public_html"
    source = (Path(__file__).resolve().parents[3] / "deploy.sh").read_text(encoding="utf-8")
    backup = source[source.index('if [[ ! -e "$BASE/.activation-pending"'):source.index('cp -- "$ADMIN_BUILD"')]
    (base / "backup.sh").write_text(
        f"set -euo pipefail\nBASE={shlex.quote(str(base))}\nPUBLIC={shlex.quote(str(public))}\n" + backup, encoding="utf-8",
    )
    marker = base / ".activation-pending"
    marker.touch()
    assert run_script(base, "backup.sh").returncode == 0
    assert (base / "current.previous").resolve() == old
    assert str(old) in (base / "index.wsgi.previous").read_text(encoding="utf-8")
    marker.unlink()
    assert run_script(base, "backup.sh").returncode == 0
    assert (base / "current.previous").resolve() == new
    assert str(new) in (base / "index.wsgi.previous").read_text(encoding="utf-8")


@pytest.mark.parametrize("url", ["", "http://admin.example.org/", "https://admin.example.org/events"])
def test_deploy_requires_admin_url_before_any_release_changes(tmp_path: Path, url: str):
    base, _, _ = release_tree(tmp_path)
    shutil.copyfile(Path(__file__).resolve().parents[3] / "deploy.sh", base / "deploy.sh")
    result = run_script(base, "deploy.sh", env={**os.environ, "DEPLOY_HEALTH_URL": url})
    assert result.returncode == 1 and "DEPLOY_HEALTH_URL" in result.stderr
    assert not (base / ".deploy-lock").exists()


def test_worker_selects_venv_cwd_storage_and_preserves_arguments(tmp_path: Path):
    base, _, new = release_tree(tmp_path)
    result = run_script(base, "worker.sh", "order", "17", "--history")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [str(new), str(base / "storage"), "-m", "scripts.sales_worker", "order", "17", "--history"]
    (base / "current").unlink()
    (base / "current").symlink_to(tmp_path)
    assert run_script(base, "worker.sh").returncode == 1


def test_worker_warns_only_the_console_about_unapplied_settings(tmp_path: Path):
    base, _, new = release_tree(tmp_path)
    (base / ".env").write_text("EXAMPLE=private", encoding="utf-8")
    (new / ".env").write_text("EXAMPLE=old", encoding="utf-8")
    result = run_script(base, "worker.sh", "manage", "--utc")
    assert result.returncode == 0 and "deploy.sh" in result.stderr and "private" not in result.stderr
    assert result.stdout.splitlines()[0] == str(new)
    assert not run_script(base, "worker.sh", "run").stderr
    shutil.copyfile(base / ".env", new / ".env")
    assert not run_script(base, "worker.sh", "manage").stderr


def test_worker_rotates_only_redirected_cron_output(tmp_path: Path):
    base, _, new = release_tree(tmp_path)
    log = base / "storage" / "logs" / "worker.log"
    log.parent.mkdir()
    log.write_bytes(b"x" * (5 * 1024 * 1024))
    assert run_script(base, "worker.sh", "run").stdout.splitlines()[0] == str(new)
    assert not log.with_name("worker.log.1").exists()
    for _ in range(2):
        with log.open("ab") as output:
            subprocess.run(["bash", str(base / "worker.sh"), "run"], stdout=output, stderr=subprocess.STDOUT, timeout=10, check=True)
    assert log.with_name("worker.log.1").stat().st_size == 5 * 1024 * 1024
    assert log.read_text(encoding="utf-8").splitlines().count(str(new)) == 2


def test_exclusive_release_switch_blocks_cron_and_manual_commands(tmp_path: Path):
    base, _, _ = release_tree(tmp_path)
    with (base / ".release-switch.lock").open("w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        cron = run_script(base, "worker.sh", "run")
        manual = run_script(base, "worker.sh", "order", "17")
    assert cron.returncode == 0 and not cron.stdout
    assert manual.returncode == 75 and not manual.stdout
    assert run_script(base, "worker.sh", "order", "17").returncode == 0


def test_rollback_switches_wsgi_and_worker_without_touching_storage(tmp_path: Path):
    base, old, new = release_tree(tmp_path)
    marker = base / "storage" / "database-marker"
    marker.write_bytes(b"unchanged data")
    rejected = run_script(base, "rollback.sh")
    assert rejected.returncode == 2
    assert (base / "current").resolve() == new
    result = run_script(base, "rollback.sh", "--schema-compatible")
    assert result.returncode == 0, result.stderr
    assert (base / "current").resolve() == old
    assert (base.parent / "public_html" / "index.wsgi").read_bytes() == (base / "index.wsgi.previous").read_bytes()
    assert run_script(base, "worker.sh", "list").stdout.splitlines()[0] == str(old)
    assert marker.read_bytes() == b"unchanged data"
    assert not (base / ".deploy-lock").exists()


def test_rollback_restores_public_build_and_keeps_stage(tmp_path: Path):
    from scripts import admin_build

    base, old, new = release_tree(tmp_path)
    public = base.parent / "public_html"
    shutil.copyfile(admin_build.__file__, base / "admin_build.py")
    versions = ["a" * 16, "b" * 16]
    for release, version in zip((old, new), versions):
        (release / "scripts" / "admin_build.py").touch()
        (release / "build" / "static").mkdir(parents=True)
        (release / "build" / "index.html").write_text(f'<script src="/build/{version}/static/script.js"></script>', encoding="utf-8")
        (release / "build" / "static" / "script.js").write_text(version, encoding="utf-8")
        assert admin_build.prepare(release, public) == version
    python = old / "venv" / "bin" / "python"
    python.unlink()
    python.symlink_to(sys.executable)
    admin_build.activate(public, "prod", versions[1])
    admin_build.activate(public, "stage", versions[1])
    result = run_script(base, "rollback.sh", "--schema-compatible")
    assert result.returncode == 0, result.stderr
    assert (public / "build" / "prod").resolve().name == versions[0]
    assert (public / "build" / "stage").resolve().name == versions[1]


def test_legacy_rollback_requires_no_sales_and_does_not_run_a_missing_module(tmp_path: Path):
    base, old, new = release_tree(tmp_path)
    (old / "scripts" / "sales_worker.py").unlink()
    python = old / "venv" / "bin" / "python"
    python.unlink()
    python.symlink_to(sys.executable)
    rejected = run_script(base, "rollback.sh", "--schema-compatible")
    assert rejected.returncode == 2 and "--no-sales" in rejected.stderr
    assert (base / "current").resolve() == new
    legacy = run_script(base, "rollback.sh", "--schema-compatible", "--no-sales")
    assert legacy.returncode == 0 and "__deploy_check" in legacy.stdout and "/api/health" not in legacy.stdout
    assert (base / "current").resolve() == old
    result = run_script(base, "worker.sh", "run")
    assert result.returncode == 75 and "no sales worker" in result.stderr


def test_maintenance_stops_the_worker(tmp_path: Path):
    base, _, _ = release_tree(tmp_path)
    (base / "storage" / ".maintenance").write_text("", encoding="utf-8")
    result = run_script(base, "worker.sh", "run")
    assert result.returncode == 75 and not result.stdout


def test_interrupted_deployment_blocks_worker_until_entrypoints_are_checked(tmp_path: Path):
    base, _, _ = release_tree(tmp_path)
    (base / ".deploy-lock").mkdir()
    cron = run_script(base, "worker.sh", "run")
    manual = run_script(base, "worker.sh", "order", "17")
    assert cron.returncode == 0 and not cron.stdout
    assert manual.returncode == 75 and not manual.stdout
    marker = base / ".activation-pending"
    marker.touch()
    (base / ".deploy-lock").rmdir()
    for command in ("run", "manage"):
        blocked = run_script(base, "worker.sh", command)
        assert blocked.returncode == 75 and not blocked.stdout and "activation is incomplete" in blocked.stderr
    assert run_script(base, "rollback.sh", "--schema-compatible").returncode == 0
    assert not marker.exists()
    assert run_script(base, "worker.sh", "order", "17").returncode == 0


@pytest.mark.parametrize("operation", ["deploy", "rollback"])
@pytest.mark.parametrize("fail_restoration", [False, True])
@pytest.mark.parametrize("pending_before", [False, True])
def test_wsgi_rename_failure_restores_worker_or_stops_it(tmp_path: Path, operation: str, fail_restoration: bool, pending_before: bool):
    base, old, new = release_tree(tmp_path)
    marker = base / ".activation-pending"
    if pending_before:
        marker.touch()
    public = base.parent / "public_html"
    if operation == "deploy":
        initial, target = old, new
        (base / "current").unlink()
        (base / "current").symlink_to(initial)
        write_wsgi(public / "index.wsgi", initial)
        write_wsgi(public / "index.wsgi.next", target)
        script = prepare_deploy_activation(base, target)
        arguments = ()
    else:
        initial, target = new, old
        script = "rollback.sh"
        arguments = ("--schema-compatible",)
    original_wsgi = (public / "index.wsgi").read_bytes()
    environment, state = failing_mv_environment(base, fail_restoration=fail_restoration)

    result = run_script(base, script, *arguments, env=environment)

    assert result.returncode != 0
    assert state.read_text(encoding="utf-8").splitlines() == (["wsgi", "restoration"] if fail_restoration else ["wsgi"])
    assert (public / "index.wsgi").read_bytes() == original_wsgi
    assert not (base / ".deploy-lock").exists()
    assert marker.exists() == (pending_before or fail_restoration)
    if fail_restoration:
        assert (base / "current").resolve() == target
        assert (base / "storage" / ".maintenance").is_file()
        assert "maintenance" in result.stderr
        worker = run_script(base, "worker.sh", "run")
        assert worker.returncode == 75 and not worker.stdout
    else:
        assert (base / "current").resolve() == initial
        assert not (base / "storage" / ".maintenance").exists()
        worker = run_script(base, "worker.sh", "list")
        if pending_before:
            assert worker.returncode == 75 and not worker.stdout
        else:
            assert worker.returncode == 0, worker.stderr
            assert worker.stdout.splitlines()[0] == str(initial)


def test_rollback_rejects_a_wsgi_backup_for_another_release(tmp_path: Path):
    base, _, new = release_tree(tmp_path)
    public_wsgi = base.parent / "public_html" / "index.wsgi"
    write_wsgi(base / "index.wsgi.previous", new)
    original_wsgi = public_wsgi.read_bytes()

    result = run_script(base, "rollback.sh", "--schema-compatible")

    assert result.returncode != 0
    assert "WSGI backup does not match" in result.stderr
    assert (base / "current").resolve() == new
    assert public_wsgi.read_bytes() == original_wsgi
    assert not (base / ".deploy-lock").exists()
    assert not (base / "storage" / ".maintenance").exists()
    worker = run_script(base, "worker.sh", "list")
    assert worker.returncode == 0, worker.stderr
    assert worker.stdout.splitlines()[0] == str(new)
