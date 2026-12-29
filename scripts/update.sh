#!/usr/bin/env bash
# App refresh for boundary update. Remote cwd is the github-clone workdir.
#
# The VPS is too small to build the images, so the deploy's update steps build
# the deployed commit's images locally and ship them first (ship-image), and mark
# that commit prebuilt. The build is skipped when that mark matches HEAD after
# the checkout, or with SKIP_BUILD=1; anything else still builds here.
#
#   update.sh                 deploy $BOUNDARY_DEPLOY_SHA
#   update.sh --health-only   check the services of the running stack and change nothing
set -euo pipefail

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.production.yml}"
# The deploy passes the domain; otherwise keep what the last update wrote.
if [[ -z "${PERMAPRESS_DOMAIN:-}" && -f .env ]]; then
  PERMAPRESS_DOMAIN="$(sed -n 's/^PERMAPRESS_DOMAIN=//p' .env)"
fi
if [[ -z "${PERMAPRESS_DOMAIN:-}" ]]; then
  echo "PERMAPRESS_DOMAIN is unset (the deploy's update step should pass it)."
  exit 1
fi
# Must match production ALLOWED_HOSTS / Traefik Host rule (127.0.0.1 → Django 400).
HEALTH_HOST="${HEALTH_HOST:-api.${PERMAPRESS_DOMAIN}}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:5000/health}"
HEALTH_ATTEMPTS="${HEALTH_ATTEMPTS:-12}"
HEALTH_SLEEP_SECS="${HEALTH_SLEEP_SECS:-5}"
# The Node services docker-compose.production.yml runs and their ports; tests/test_update_script.py
# compares them.
SIDECARS=(feed-ingest:1986 feed-publish:1987 feed-fixture:1988 seed-gateway-proxy:1985)
# Inside .git so it is never tracked; holds the sha whose images were shipped.
PREBUILT_MARK=".git/prebuilt-images"

# One check of one service, a name or a sidecar's name:port.
probe() {
  local run=(docker-compose -f "${COMPOSE_FILE}" exec -T "${1%:*}")
  case "$1" in
    # In a deploy, passes only once /health reports the commit being deployed, not the old one.
    django)
      "${run[@]}" python -c "import json, urllib.request; req=urllib.request.Request('${HEALTH_URL}', headers={'Host': '${HEALTH_HOST}'}); r=urllib.request.urlopen(req, timeout=10); body=r.read(); assert r.status == 200, r.status; print(body.decode()); sha=json.loads(body).get('sha'); assert '${BOUNDARY_DEPLOY_SHA:-}' in ('', sha), f'serving {sha}'"
      ;;
    # Node rather than curl, which the slim images lack. /health answers once the service
    # listens; it doesn't test what the service calls.
    *:*)
      "${run[@]}" node -e "fetch('http://127.0.0.1:${1#*:}/health', { signal: AbortSignal.timeout(10000) }).then((r) => { if (!r.ok) throw new Error('/health answered ' + r.status) }).catch((err) => { console.error(String(err.cause ?? err)); process.exit(1) })"
      ;;
    celeryworker) ping_worker celery "${run[@]}" ;;
    celerypublishworker) ping_worker feed_publish "${run[@]}" ;;
    # Beat answers nothing, but `exec` fails unless its container is running.
    celerybeat) "${run[@]}" true ;;
  esac
}

# Pings the one node in this container, since any worker answers a ping sent to all. A worker
# whose processes are all busy still answers: its parent process does, not the pool.
ping_worker() {
  local node="$1"
  shift
  "$@" bash -c "timeout 60 celery -A config.celery_app inspect ping -t 10 -d \"${node}@\$HOSTNAME\""
}

# Exits 1, naming what is down, unless every service passes its probe. A deploy has already
# replaced the old containers, so this reports a broken service and doesn't prevent one. `exec`
# rather than `up --wait` or `ps` flags, which older Compose versions lack.
check_health() {
  local attempt pending failed service names
  echo "=== health (in-container) ==="
  # Beat last: by then the worker pings have each loaded the app, so a beat that fails as it
  # starts has had time to exit.
  pending=(django "${SIDECARS[@]}" celeryworker celerypublishworker celerybeat)
  for (( attempt = 1; ; attempt++ )); do
    failed=()
    for service in "${pending[@]}"; do
      if probe "${service}"; then
        echo "  ${service%:*}: ok"
      else
        failed+=("${service}")
      fi
    done
    if (( ${#failed[@]} == 0 )); then
      break
    fi
    names="${failed[*]%:*}"
    if (( attempt >= HEALTH_ATTEMPTS )); then
      echo "Health check failed after ${HEALTH_ATTEMPTS} attempts: ${names}"
      echo "See: docker-compose -f ${COMPOSE_FILE} logs --tail 50 ${names}"
      exit 1
    fi
    echo "  attempt ${attempt}/${HEALTH_ATTEMPTS} failed for ${names}; retrying in ${HEALTH_SLEEP_SECS}s..."
    sleep "${HEALTH_SLEEP_SECS}"
    pending=("${failed[@]}")
  done
}

case "${1:-}" in
  '') ;;
  # The boot script's check: no deploy, so no commit to compare.
  --health-only) check_health; exit 0 ;;
  *) echo "usage: update.sh [--health-only]"; exit 1 ;;
esac

# boundary resolves vars.ref (or --var ref=<sha>) once, records it as a GitHub
# Deployment and passes the SHA, so the images, this checkout and the record agree.
if [[ -z "${BOUNDARY_DEPLOY_SHA:-}" ]]; then
  echo "BOUNDARY_DEPLOY_SHA is unset (run this through boundary update)."
  exit 1
fi
echo "=== git: check out ${BOUNDARY_DEPLOY_SHA} ==="
# github-clone clones --single-branch, so fetch the commit itself: a promoted
# commit may only be on staging, which a plain fetch here never brings in.
git fetch origin "${BOUNDARY_DEPLOY_SHA}"
git checkout --detach "${BOUNDARY_DEPLOY_SHA}"

# The version is the commit's ancestor count plus the offset it carries
# (permapress 0260, 0312), so it rises with every commit and a commit keeps its
# number from staging to production. The services pin one Seed version;
# feed-publish stands for them.
DEPLOY_VERSION="$(scripts/version HEAD)"
SEED_SDK_VERSION="$(sed -n 's/.*"@seedprotocol\/sdk": "\(.*\)".*/\1/p' services/feed-publish/package.json)"

# The deploy passes the environment; unset is production, which shows no dark
# features (permapress 0291).
PERMAPRESS_ENV="${PERMAPRESS_ENV:-production}"

# Compose reads .env for the Traefik Host rules and what /health reports, so
# manual compose runs agree.
printf 'PERMAPRESS_DOMAIN=%s\nDEPLOY_SHA=%s\nDEPLOY_VERSION=%s\nSEED_SDK_VERSION=%s\nPERMAPRESS_ENV=%s\n' \
  "${PERMAPRESS_DOMAIN}" "${BOUNDARY_DEPLOY_SHA}" "${DEPLOY_VERSION}" "${SEED_SDK_VERSION}" "${PERMAPRESS_ENV}" > .env

DJANGO_ENV=".envs/.production/.django"
POSTGRES_ENV=".envs/.production/.postgres"
if [[ ! -f "${DJANGO_ENV}" || ! -f "${POSTGRES_ENV}" ]]; then
  echo "Missing production env files (sync-files should have pushed them)."
  echo "  ${DJANGO_ENV}"
  echo "  ${POSTGRES_ENV}"
  exit 1
fi
chmod 600 "${DJANGO_ENV}" "${POSTGRES_ENV}"

echo "=== env: required variables ==="
# Before compose up, so a missing secret fails the deploy while the old containers keep serving.
scripts/check-required-env.sh "${DJANGO_ENV}"
scripts/check-required-env.sh "${POSTGRES_ENV}"

if [[ "${SKIP_BUILD:-}" == 1 || "$(cat "${PREBUILT_MARK}" 2>/dev/null)" == "$(git rev-parse HEAD)" ]]; then
  echo "=== compose: images prebuilt for $(git rev-parse --short HEAD); no build ==="
else
  echo "=== compose: build ==="
  docker-compose -f "${COMPOSE_FILE}" build
fi

echo "=== compose: postgres ==="
# Postgres first, on its own. When its image changed, one `up` for everything removes the old
# Postgres, then recreates every other container before it starts the new one. The old workers
# keep running meanwhile, and a task that starts then waits 10 s for a connection and fails.
docker-compose -f "${COMPOSE_FILE}" up -d --no-build postgres

echo "=== migrate ==="
# Before the app containers are replaced (permapress 0171), in a one-off container of the new
# image: a failed migration stops the deploy here with the old containers still serving. The old
# code runs on the new schema until the swap, so migrations only add (AGENTS.md). The image's
# entrypoint waits for Postgres. --no-deps, because `run` would otherwise recreate a Redis whose
# config changed, under the old workers.
docker-compose -f "${COMPOSE_FILE}" run --rm --no-deps django \
  python manage.py migrate --noinput

echo "=== compose: up ==="
docker-compose -f "${COMPOSE_FILE}" up -d --no-build --remove-orphans

echo "=== deploy_setup ==="
# Idempotent setup a feature needs (beat schedules and the like); see the command. After the
# swap, so beat never sends the old workers a task they don't have.
docker-compose -f "${COMPOSE_FILE}" run --rm django \
  python manage.py deploy_setup

check_health

echo "✅ update ok @ $(git rev-parse --short HEAD)"
