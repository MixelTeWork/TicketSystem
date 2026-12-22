#!/usr/bin/env bash
set -euo pipefail
umask 077
BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PYTHON_BIN="${PYTHON_BIN:-python3.10}"

if [[ "${1:-}" == prepare ]]; then
    [[ "$BASE/" != */public_html/* ]] || { echo "Keep the package outside public_html." >&2; exit 1; }
    "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 10) else "Python 3.10 is required")'
    mkdir -p -- "$BASE/storage/logs" "$BASE/storage/sales" "$BASE/catalog"
    if [[ ! -x "$BASE/venv/bin/python" ]] || ! "$BASE/venv/bin/python" -m pip --version >/dev/null 2>&1; then
        if [[ -n "${VIRTUALENV_PYZ:-}" ]]; then
            "$PYTHON_BIN" "$VIRTUALENV_PYZ" "$BASE/venv"
        else
            "$PYTHON_BIN" -m venv "$BASE/venv"
        fi
    fi
    version="$(sed -n 's/^bafser==\([0-9.]*\)[[:space:]]*$/\1/p' "$BASE/release/requirements.txt")"
    [[ -n "$version" ]] || { echo "Missing pinned bafser version" >&2; exit 1; }
    wheel="$BASE/wheels/bafser-$version-py3-none-any.whl"
    extra=()
    if [[ -f "$wheel" ]]; then extra+=("$wheel"); fi
    "$BASE/venv/bin/python" -m pip install --disable-pip-version-check "${extra[@]}" -r "$BASE/release/requirements.txt"
    "$BASE/venv/bin/python" -m pip check
    if [[ ! -e "$BASE/stage.env" && ! -L "$BASE/stage.env" ]]; then
        "$PYTHON_BIN" - "$BASE" <<'PY'
import sys
from pathlib import Path

base = Path(sys.argv[1])
template = (base / "stage.env.example").read_text(encoding="utf-8")
with (base / "stage.env").open("x", encoding="utf-8") as file:
    file.write(template.replace("@PACKAGE_DIR@", str(base)))
PY
    fi
    link="$BASE/release/.timeweb-stage.env"
    if [[ ! -e "$link" && ! -L "$link" ]]; then
        ln -s -- ../stage.env "$link"
    fi
    echo "Edit $BASE/stage.env, then run: bash stage.sh check"
    exit 0
fi

if [[ ! -x "$BASE/venv/bin/python" ]]; then
    echo "Run: bash stage.sh prepare" >&2
    exit 1
fi
cd -- "$BASE/release"
exec "$BASE/venv/bin/python" "$BASE/stage.py" "$@"
