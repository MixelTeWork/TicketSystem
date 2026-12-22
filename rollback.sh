#!/usr/bin/env bash
set -euo pipefail

# Reverts application code and its worker, never the database or storage.
BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PUBLIC="$(dirname -- "$BASE")/public_html"
[[ "${1:-}" == --schema-compatible && "$#" -le 2 && ( "$#" == 1 || "${2:-}" == --no-sales ) ]] || {
    echo 'Usage: bash rollback.sh --schema-compatible [--no-sales]' >&2
    echo 'Confirm that the previous application supports the current database schema.' >&2
    exit 2
}
LOCK="$BASE/.deploy-lock"
mkdir -- "$LOCK" 2>/dev/null || { echo 'Another deployment is running.' >&2; exit 1; }
cleanup() {
    rm -f -- "$BASE/current.next" "$PUBLIC/index.wsgi.next"
    rmdir -- "$LOCK"
}
trap cleanup EXIT
exec 9>"$BASE/.release-switch.lock"
flock -xw 180 9 || { echo 'A worker is still running; rollback was not started.' >&2; exit 1; }
PREVIOUS="$(readlink -f -- "$BASE/current.previous")"
case "$PREVIOUS" in
    "$BASE/releases/"*) ;;
    *) echo 'Previous release is outside releases/.' >&2; exit 1 ;;
esac
[[ -f "$PREVIOUS/main.py" && -x "$PREVIOUS/venv/bin/python" && -f "$BASE/index.wsgi.previous" ]] || {
    echo 'The previous release or WSGI backup is missing.' >&2
    exit 1
}
if [[ ! -f "$PREVIOUS/scripts/sales_worker.py" && "${2:-}" != --no-sales ]]; then
    echo 'The previous release has no sales worker. Use --no-sales only with the sales cron stopped, no outstanding orders and no live payment history.' >&2
    exit 2
fi

# A failed earlier deployment may have updated only one of the backup files.
"$PREVIOUS/venv/bin/python" - "$BASE/index.wsgi.previous" "$PREVIOUS" <<'PY'
import ast
import os
import sys

with open(sys.argv[1], encoding="utf-8") as stream:
    tree = ast.parse(stream.read())
for statement in tree.body:
    if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "BASE_DIR" for target in statement.targets):
        if isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            if os.path.realpath(statement.value.value) == os.path.realpath(sys.argv[2]):
                break
else:
    raise SystemExit("WSGI backup does not match the previous release")
PY
cp -p -- "$BASE/index.wsgi.previous" "$PUBLIC/index.wsgi.next"
ln -s -- "$PREVIOUS" "$BASE/current.next"
CURRENT_BEFORE=""
if [[ -L "$BASE/current" ]]; then CURRENT_BEFORE="$(readlink -f -- "$BASE/current")"; fi
# A retry must preserve the marker if the previous switch was interrupted.
PENDING_BEFORE=0
if [[ -e "$BASE/.activation-pending" ]]; then PENDING_BEFORE=1; fi
touch -- "$BASE/.activation-pending"
mv -Tf -- "$BASE/current.next" "$BASE/current"
if ! mv -f -- "$PUBLIC/index.wsgi.next" "$PUBLIC/index.wsgi"; then
    if [[ -n "$CURRENT_BEFORE" ]]; then
        if ! { ln -s -- "$CURRENT_BEFORE" "$BASE/current.next" && mv -Tf -- "$BASE/current.next" "$BASE/current"; }; then
            touch -- "$BASE/storage/.maintenance"
            echo 'WSGI rollback and worker restoration failed; maintenance is enabled.' >&2
            exit 1
        fi
    elif ! rm -f -- "$BASE/current"; then
        touch -- "$BASE/storage/.maintenance"
        echo 'WSGI rollback and worker restoration failed; maintenance is enabled.' >&2
        exit 1
    fi
    if [[ "$PENDING_BEFORE" == 0 ]]; then rm -f -- "$BASE/.activation-pending"; fi
    echo 'WSGI rollback failed; the worker pointer was restored.' >&2
    exit 1
fi
if [[ -L "$PUBLIC/build/prod" || -f "$PREVIOUS/scripts/admin_build.py" ]]; then
    if ! "$PREVIOUS/venv/bin/python" "$BASE/admin_build.py" rollback "$PREVIOUS" "$PUBLIC"; then
        touch -- "$BASE/storage/.maintenance"
        echo 'Admin rollback failed. Maintenance enabled. Restore the matching public build.' >&2
        exit 1
    fi
fi
rm -f -- "$BASE/.activation-pending"
echo "Code reverted to $PREVIOUS"
if [[ -f "$PREVIOUS/scripts/sales_worker.py" ]]; then
    echo 'Check /api/health and the active release over HTTP before resuming sales.'
else
    echo 'Keep sales cron stopped. Verify /?__deploy_check=<SHA> and admin sign-in.'
fi
