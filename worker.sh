#!/usr/bin/env bash
set -euo pipefail

# Installed beside deploy.sh. Cron and manual commands use the same release lock.
BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
# Rotate only the combined cron output redirected by the hosting panel.
LOG="$BASE/storage/logs/worker.log"
if [[ "${1:-run}" == run && -f "$LOG" && /dev/stdout -ef "$LOG" && /dev/stderr -ef "$LOG" ]] &&
    size=$(stat -c %s -- "$LOG") && (( size >= 5 * 1024 * 1024 )); then
    # Another invocation may have renamed the file while we were checking its size.
    if flock -n 1 && [[ /dev/stdout -ef "$LOG" ]] && mv -f -- "$LOG" "$LOG.1"; then
        exec >> "$LOG" 2>&1
    fi
fi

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
if [[ "${1:-}" == manage ]] && ! cmp -s -- "$BASE/.env" "$RELEASE/.env"; then
    echo 'Внимание! ~/ticketsystem/.env отличается от настроек активного релиза или недоступен.' >&2
    echo 'Меню использует настройки релиза. Чтобы применить изменения, выйдите из меню и выполните bash ~/ticketsystem/deploy.sh.' >&2
fi
export TICKETSYSTEM_STORAGE_DIR="$BASE/storage"
cd -- "$RELEASE"
if [[ "$#" == 0 ]]; then set -- run; fi
exec "$RELEASE/venv/bin/python" -m scripts.sales_worker "$@"
