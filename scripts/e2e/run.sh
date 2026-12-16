#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash scripts/e2e/run.sh [admin|checkout|all] [--smoke]
  admin       Real TicketSystem browser scenarios, no sibling shop required.
  checkout    Real indiecon checkout with isolated HTTP bank and SMTP servers.
  all         Both suites in a fresh disposable database (default).
  --smoke     Only the small mandatory E1 admin smoke; requires suite admin.

Optional environment: E2E_WORK_DIR (output parent), E2E_SHOP_SOURCE,
E2E_LOCAL_BAFSER=0|1, E2E_NPMRC, E2E_PYTHON_BASE, E2E_NODE_BASE.
Python3.10+, Bash and Docker Compose v2 are required. Nothing is installed on the host.
EOF
}

suite=all
smoke=0
if [[ "${1:-}" == -h || "${1:-}" == --help ]]; then usage; exit 0; fi
if [[ $# -gt 0 && "$1" != --smoke ]]; then suite="$1"; shift; fi
if [[ "${1:-}" == --smoke ]]; then smoke=1; shift; fi
if [[ $# -gt 0 || ! "$suite" =~ ^(admin|checkout|all)$ || ( "$smoke" == 1 && "$suite" != admin ) ]]; then
  usage >&2; exit 2
fi

for command in docker python3 git; do
  if ! command -v "$command" >/dev/null; then printf 'Missing required command: %s\n' "$command" >&2; exit 2; fi
done
python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python3.10+ is required"'
docker compose version >/dev/null
docker info >/dev/null

repository="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
work_parent="${E2E_WORK_DIR:-$repository/../_tmp/ticketsystem-browser-e2e}"
mkdir -p -- "$work_parent"
work_parent="$(cd -- "$work_parent" && pwd -P)"
project="tse2e-$(date -u +%Y%m%dt%H%M%S)-$RANDOM-$RANDOM"
work="$(mktemp -d "$work_parent/$project.XXXXXX")"
local_bafser="${E2E_LOCAL_BAFSER:-0}"
if [[ ! "$local_bafser" =~ ^[01]$ ]]; then printf 'E2E_LOCAL_BAFSER must be 0 or 1.\n' >&2; exit 2; fi
prepare=(python3 "$repository/scripts/e2e/prepare.py" --repository "$repository" --output "$work" --suite "$suite")
if [[ "$local_bafser" == 1 ]]; then prepare+=(--local-bafser); fi
if [[ -n "${E2E_SHOP_SOURCE:-}" ]]; then prepare+=(--shop "$E2E_SHOP_SOURCE"); fi
"${prepare[@]}"

export E2E_WORK_DIR="$work"
export E2E_SOURCE_DIR="$work/context/scripts/e2e"
export E2E_FONT_PATH="$work/context/backend/resources/fonts/PTSans-Regular.ttf"
export E2E_BACKEND_IMAGE="ticketsystem-e2e-backend:$project"
export E2E_BROWSER_IMAGE="ticketsystem-e2e-browser:$project"
admin_image="ticketsystem-e2e-admin:$project"
shop_image="ticketsystem-e2e-shop:$project"
compose=(docker compose --project-name "$project" -f "$E2E_SOURCE_DIR/compose.yml")
resources_started=0
printf '%s\n' "$project" >"$work/results/compose-project.txt"
printf '%s\n' "$work" >"$work/results/work-directory.txt"

owned_resources() {
  local id expected actual ids
  ids="$(docker ps -aq --filter "label=com.docker.compose.project=$project")" || return 1
  while IFS= read -r id; do
    [[ -z "$id" ]] && continue
    actual="$(docker inspect --format '{{index .Config.Labels "codex.task"}}' "$id")" || return 1
    expected="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$id")" || return 1
    [[ "$actual" == ticketsystem-browser-e2e && "$expected" == "$project" ]] || return 1
  done <<<"$ids"
  ids="$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" || return 1
  while IFS= read -r id; do
    [[ -z "$id" ]] && continue
    actual="$(docker volume inspect --format '{{index .Labels "codex.task"}}' "$id")" || return 1
    expected="$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$id")" || return 1
    [[ "$actual" == ticketsystem-browser-e2e && "$expected" == "$project" ]] || return 1
  done <<<"$ids"
}

cleanup() {
  local status=$? cleanup_status=0 id ids
  trap - EXIT INT TERM
  set +e
  if [[ "$resources_started" == 1 ]]; then
    if ! { exec 3>"$work/results/cleanup.log"; } 2>/dev/null; then
      exec 3>&2
      printf 'Cleanup log is unavailable; cleanup diagnostics follow on stderr.\n' >&3
      cleanup_status=1
    fi
    "${compose[@]}" logs --no-color >"$work/results/compose.log" 2>&1
    "${compose[@]}" ps --all >"$work/results/compose-status.txt" 2>&1
    if owned_resources; then
      "${compose[@]}" down --volumes --remove-orphans >&3 2>&1 || cleanup_status=1
      ids="$(docker ps -aq --filter "label=com.docker.compose.project=$project")" || cleanup_status=1
      if [[ -n "$ids" ]]; then
        if owned_resources; then
          while IFS= read -r id; do
            [[ -z "$id" ]] && continue
            docker stop --time 5 "$id" >&3 2>&1
            docker rm "$id" >&3 2>&1
          done <<<"$ids"
        else cleanup_status=1; fi
      fi
      ids="$(docker ps -aq --filter "label=com.docker.compose.project=$project")" || cleanup_status=1
      [[ -z "$ids" ]] || cleanup_status=1
      ids="$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" || cleanup_status=1
      [[ -z "$ids" ]] || cleanup_status=1
    else
      printf 'Cleanup refused: project resource ownership labels did not match.\n' >&3
      cleanup_status=1
    fi
    exec 3>&-
  fi
  [[ "$status" == 0 && "$cleanup_status" != 0 ]] && status=1
  printf '%s\n' "$status" >"$work/results/exit-code.txt"
  printf 'E2E exit: %s\nArtifacts: %s/results\n' "$status" "$work"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n "$(docker ps -aq --filter "label=com.docker.compose.project=$project")" || -n "$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" ]]; then
  printf 'Refusing to reuse an existing Compose project.\n' >&2; exit 2
fi

secret=()
if [[ -n "${E2E_NPMRC:-}" ]]; then
  [[ -f "$E2E_NPMRC" ]] || { printf 'E2E_NPMRC must name an existing npm configuration.\n' >&2; exit 2; }
  secret=(--secret "id=npmrc,src=$E2E_NPMRC")
fi
build() {
  local name="$1"; shift
  printf 'Building %s...\n' "$name"
  if ! docker build "$@" "$work/context" >"$work/results/build-$name.log" 2>&1; then
    tail -n 60 "$work/results/build-$name.log" >&2
    return 1
  fi
}

build backend --build-arg "E2E_PYTHON_BASE=${E2E_PYTHON_BASE:-python:3.10-slim}" \
  --build-arg "E2E_LOCAL_BAFSER=$local_bafser" -f "$E2E_SOURCE_DIR/Dockerfile.backend" -t "$E2E_BACKEND_IMAGE"
build browser "${secret[@]}" -f "$E2E_SOURCE_DIR/Dockerfile.browser" -t "$E2E_BROWSER_IMAGE"
revision="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["ticketSystem"]["revision"] or "")' "$work/results/provenance.json")"
build admin "${secret[@]}" --build-arg "E2E_NODE_BASE=${E2E_NODE_BASE:-node:24-bookworm-slim}" \
  --build-arg "BUILD_COMMIT=$revision" --target admin -f "$E2E_SOURCE_DIR/Dockerfile.frontend" -t "$admin_image"
resources_started=1
docker run --rm --network none --label codex.task=ticketsystem-browser-e2e --label "com.docker.compose.project=$project" \
  --mount "type=bind,src=$work/admin,dst=/output" \
  --mount "type=bind,src=$work/results/scanner,dst=/scanner" "$admin_image"
docker run --rm --network none --label codex.task=ticketsystem-browser-e2e --label "com.docker.compose.project=$project" \
  --mount "type=bind,src=$work/certs,dst=/certs" "$E2E_BACKEND_IMAGE" python /e2e/certificates.py
E2E_CERT_SPKI="$(cat "$work/certs/spki.txt")"
export E2E_CERT_SPKI
printf 'Checking isolated source snapshots and provider protocols...\n'
docker run --rm --network none --label codex.task=ticketsystem-browser-e2e --label "com.docker.compose.project=$project" \
  --cpus 2 --memory 512m --tmpfs /tmp:exec,size=64m \
  --mount "type=bind,src=$work/certs,dst=/certs,readonly" -e E2E_TEST_CERT_DIR=/certs \
  "$E2E_BACKEND_IMAGE" python -m unittest discover -s /e2e/tests \
  >"$work/results/isolated-unit-tests.log" 2>&1 || {
  tail -n 80 "$work/results/isolated-unit-tests.log" >&2
  exit 1
}
docker run --rm --network none --label codex.task=ticketsystem-browser-e2e --label "com.docker.compose.project=$project" "$E2E_BACKEND_IMAGE" \
  python -c 'import importlib.metadata as m, importlib.util, json; print(json.dumps({"bafserImport": importlib.util.find_spec("bafser").origin, "packages": {name: m.version(name) for name in ("bafser", "Flask", "SQLAlchemy", "Pillow", "fonttools", "tzdata", "qrcode", "PyMySQL")}}, indent=2))' \
  >"$work/results/python-dependencies.json"
docker image inspect --format '{{.Id}}' "$E2E_BACKEND_IMAGE" "$E2E_BROWSER_IMAGE" "$admin_image" >"$work/results/image-ids.txt"

printf 'Starting disposable MySQL and setup...\n'
"${compose[@]}" up -d setup
setup_id="$("${compose[@]}" ps --all -q setup)"
for (( attempt=0; attempt<180; attempt++ )); do
  status="$(docker inspect --format '{{.State.Status}}' "$setup_id")"
  if [[ "$status" == exited ]]; then
    [[ "$(docker inspect --format '{{.State.ExitCode}}' "$setup_id")" == 0 ]] || { printf 'Setup failed.\n' >&2; exit 1; }
    break
  fi
  [[ "$status" == running || "$status" == created ]] || { printf 'Unexpected setup status: %s\n' "$status" >&2; exit 1; }
  [[ "$attempt" -lt 179 ]] || { printf 'Setup timed out.\n' >&2; exit 1; }
  sleep 1
done
[[ -s "$work/results/fixture.json" ]] || { printf 'Setup did not produce the fixture manifest.\n' >&2; exit 1; }

if [[ "$suite" != admin ]]; then
  sale_key="$(python3 -c 'import json,re,sys; v=json.load(open(sys.argv[1]))["saleKey"]; assert re.fullmatch("[0-9a-f]{32}",v); print(v)' "$work/results/fixture.json")"
  event_id="$(python3 -c 'import json,sys; v=json.load(open(sys.argv[1]))["event"]["id"]; assert type(v) is int and v>0; print(v)' "$work/results/fixture.json")"
  build shop "${secret[@]}" --build-arg "E2E_NODE_BASE=${E2E_NODE_BASE:-node:24-bookworm-slim}" \
    --build-arg "PUBLIC_SALES_KEY=$sale_key" --build-arg "PUBLIC_SALES_EVENT_ID=$event_id" \
    --target shop -f "$E2E_SOURCE_DIR/Dockerfile.frontend" -t "$shop_image"
  docker run --rm --network none --label codex.task=ticketsystem-browser-e2e --label "com.docker.compose.project=$project" \
    --mount "type=bind,src=$work/shop,dst=/output" "$shop_image"
  docker image inspect --format '{{.Id}}' "$shop_image" >>"$work/results/image-ids.txt"
fi

"${compose[@]}" up -d --no-deps app control providers proxy
network="${project}_isolated"
[[ "$(docker network inspect --format '{{.Internal}}' "$network")" == true ]] || { printf 'Runtime network is not internal.\n' >&2; exit 1; }
owned_resources || { printf 'Runtime ownership check failed.\n' >&2; exit 1; }
runtime_containers="$("${compose[@]}" ps -q)"
: >"$work/results/runtime-image-map.jsonl"
while IFS= read -r container; do
  [[ -z "$container" ]] && continue
  [[ "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$container")" == 0 ]] || { printf 'A runtime port is published.\n' >&2; exit 1; }
  docker inspect --format \
    '{"service":{{json (index .Config.Labels "com.docker.compose.service")}},"configuredImage":{{json .Config.Image}},"imageId":{{json .Image}}}' \
    "$container" >>"$work/results/runtime-image-map.jsonl"
done <<<"$runtime_containers"

printf 'Waiting for real HTTPS application...\n'
"${compose[@]}" run --rm --no-deps browser node --input-type=module -e '
  const until=Date.now()+60000;
  for (;;) {
    try { const a=await fetch("https://admin.test/api/user", {signal:AbortSignal.timeout(3000)}); if(a.status===401) break; } catch {}
    if(Date.now()>until) throw new Error("The real admin HTTP application did not become ready");
    await new Promise(resolve=>setTimeout(resolve,500));
  }
' >"$work/results/readiness.log" 2>&1

tests=()
if [[ "$suite" == admin ]]; then tests=(admin.spec.mjs); fi
if [[ "$suite" == checkout ]]; then tests=(checkout.spec.mjs); fi
if [[ "$smoke" == 1 ]]; then tests+=(--grep 'E1 smoke'); fi
printf 'Running real browser suite: %s\n' "$suite"
"${compose[@]}" run --rm --no-deps browser npm test -- "${tests[@]}" >"$work/results/browser.log" 2>&1 || {
  tail -n 100 "$work/results/browser.log" >&2
  exit 1
}
tail -n 45 "$work/results/browser.log"
