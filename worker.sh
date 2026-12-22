#!/usr/bin/env bash
set -euo pipefail

# Installed beside deploy.sh. Cron and manual commands use the same release lock.
BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec 9>"$BASE/.release-switch.lock"
if ! flock -sn 9 || [[ -d "$BASE/.deploy-lock" ]]; then
    [[ "${1:-run}" == run ]] && exit 0
    echo 'Deployment is switching releases; retry this command afterwards.' >&2
    exit 75
fi

if [[ -e "$BASE/.activation-pending" ]]; then
    echo 'Release activation is incomplete. Finish deployment or rollback before starting the worker.' >&2
    exit 75
fi

RELEASE="$(readlink -f -- "$BASE/current")"
case "$RELEASE" in
    "$BASE/releases/"*) ;;
    *) echo 'The current release must be inside releases/.' >&2; exit 1 ;;
esac
[[ -f "$RELEASE/main.py" && -x "$RELEASE/venv/bin/python" ]] || {
    echo 'The selected release is incomplete.' >&2
    exit 1
}
if [[ ! -f "$RELEASE/scripts/sales_worker.py" ]]; then
    echo 'The active release has no sales worker. Disable the sales cron job.' >&2
    exit 75
fi
if [[ -f "$BASE/storage/.maintenance" ]]; then
    echo 'Maintenance is active; the sales worker was not started.' >&2
    exit 75
fi
export TICKETSYSTEM_STORAGE_DIR="$BASE/storage"
cd -- "$RELEASE"
if [[ "$#" == 0 ]]; then set -- run; fi
exec "$RELEASE/venv/bin/python" -m scripts.sales_worker "$@"
