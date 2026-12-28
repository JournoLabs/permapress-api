export COMPOSE_FILE := "docker-compose.local.yml"
# Every recipe sees the opt-out profiles (down, logs, exec); `just up` narrows this to what it starts.
export COMPOSE_PROFILES := "billing,fixtures,gateway"

## Just does not yet manage signals for subprocesses reliably, which can lead to unexpected behavior.
## Exercise caution before expanding its usage in production environments.
## For more information, see https://github.com/casey/just/issues/2473 .


# Default command to list all available commands.
default:
    @just --list

# build: Build python image.
build *args: lock
    @echo "Building python image..."
    @docker compose build {{args}}

# ensure-local-ssl: Generate mkcert certs for local Traefik HTTPS (.local-ssl/).
ensure-local-ssl:
    @./scripts/ensure_local_ssl.sh

# Billing (stripe-listen) and fixtures (feed-fixture) are on by default; flags compose in any order.
#   --no-billing             skip, and stop, the stripe listen sidecar
#   --no-fixtures            skip, and stop, the local RSS feed
#   --twin                   point the stack at seed-protocol's running twin (chain 31337): run
#                            `bun run twin:up` there first, and this again after every one
# Path B (the Seed gateway the app and feed-publish upload through) reaches the remote
# seed-protocol-server operator with SEED_GATEWAY_HYPER_KEY. On macOS `just up` starts a bridge in
# the background that dials it from the Mac (Docker Desktop drops the HyperDHT holepunch from
# containers) and points the container at it; elsewhere the container dials it itself. With no key,
# seed-gateway-proxy isn't started.
#   --hyper-key=Z32          use this operator key instead of .envs/.local/.django's (bridge only)
#   --gateway-port=N         run the bridge on N instead of 1986
#   --container-gateway      no bridge: the container dials HyperDHT itself
#   --local-gateway          no bridge: forward to ../seed-protocol-server's operator on this Mac
#                            (:1980; run its `bun run dev:hyper` first)
#   --gateway-upstream=URL   no bridge: forward to any other Path B upstream
# up: Start up containers, e.g. `just up --no-billing --twin`.
up *flags: ensure-local-ssl lock
    #!/usr/bin/env bash
    set -euo pipefail
    billing=1 fixtures=1 twin=0
    gateway=container upstream="" gateway_port=1986 hyper_key="" gateway_choices=0
    [[ "$(uname)" == Darwin ]] && gateway=bridge
    for flag in {{flags}}; do
      case "$flag" in
        --no-billing) billing=0 ;;
        --no-fixtures) fixtures=0 ;;
        --twin) twin=1 ;;
        --hyper-key=*) hyper_key="${flag#*=}" ;;
        --gateway-port=*) gateway_port="${flag#*=}" ;;
        --container-gateway) gateway=container; gateway_choices=$((gateway_choices + 1)) ;;
        --local-gateway) gateway=upstream upstream=http://host.docker.internal:1980; gateway_choices=$((gateway_choices + 1)) ;;
        --gateway-upstream=*) gateway=upstream upstream="${flag#*=}"; gateway_choices=$((gateway_choices + 1)) ;;
        *) echo "just up: unknown flag $flag (--no-billing, --no-fixtures, --twin, --hyper-key=Z32, --gateway-port=N, --container-gateway, --local-gateway, --gateway-upstream=URL)" >&2; exit 2 ;;
      esac
    done
    if (( gateway_choices > 1 )); then
      echo "just up: --container-gateway, --local-gateway and --gateway-upstream each choose Path B's route; pick one" >&2; exit 2
    fi
    if [[ -n $hyper_key && $gateway != bridge ]]; then
      echo "just up: --hyper-key is for the bridge; with $gateway the container reads .envs/.local/.django" >&2; exit 2
    fi
    # Recipes that rebuild sidecars run `up` again with these (up-again). umask: it may hold a key.
    (umask 077; printf '%s\n' {{flags}} >.just-up)
    files=(-f docker-compose.local.yml)
    if [[ $twin == 1 ]]; then
      node scripts/twin-env.mjs
      files+=(-f docker-compose.twin.yml)
    fi
    profiles=() off=()
    if [[ $billing == 1 ]]; then profiles+=(billing); else off+=(stripe-listen); fi
    if [[ $fixtures == 1 ]]; then profiles+=(fixtures); else off+=(feed-fixture); fi
    if [[ $gateway == bridge ]]; then
      status=0
      upstream="$(scripts/gateway-bridge.sh start "$gateway_port" "$hyper_key")" || status=$?
      if (( status == 3 )); then
        gateway=off upstream=""
      elif (( status != 0 )); then
        exit "$status"
      fi
    else
      scripts/gateway-bridge.sh stop
      if [[ $gateway == container ]] && ! scripts/gateway-bridge.sh has-key; then gateway=off; fi
    fi
    if [[ $gateway == off ]]; then
      echo "just up: no operator key, so Path B is off: set SEED_GATEWAY_HYPER_KEY in .envs/.local/.django or, on macOS, pass --hyper-key=Z32" >&2
      off+=(seed-gateway-proxy)
    else
      profiles+=(gateway)
    fi
    # Empty means the container dials HyperDHT itself.
    export SEED_GATEWAY_LOCAL_UPSTREAM="$upstream"
    echo "Starting up containers: billing=$billing fixtures=$fixtures twin=$twin gateway=$gateway${upstream:+ → $upstream}"
    # --remove-orphans leaves services of profiles not started this time: stop those explicitly.
    if (( ${#off[@]} )); then
      docker compose "${files[@]}" rm -sf "${off[@]}" >/dev/null 2>&1 || true
    fi
    COMPOSE_PROFILES="$(IFS=,; echo "${profiles[*]}")" docker compose "${files[@]}" up -d --remove-orphans

# feed-item: Add an item to a fixture feed. Presets: complete no-body image link-only no-guid; overrides as key=value.
feed-item feed="demo" *args:
    @docker compose --profile fixtures exec feed-fixture node src/cli.js item {{feed}} {{args}}

# feed-edit: Change a fixture item in place (same guid), e.g. `just feed-edit demo 4 title=Changed`.
feed-edit feed id +changes:
    @docker compose --profile fixtures exec feed-fixture node src/cli.js edit {{feed}} {{id}} {{changes}}

# feed-fail: Make a fixture feed fail: 500, timeout, garbage, or off.
feed-fail feed="demo" mode="500":
    @docker compose --profile fixtures exec feed-fixture node src/cli.js fail {{feed}} {{mode}}

# fixture-site: Set an archive-migration fixture site, e.g. `just fixture-site substack posts=120 paywalled=0.1`, or `reset`.
fixture-site profile *args:
    @docker compose --profile fixtures exec feed-fixture node src/cli.js site {{profile}} {{args}}

# feed-reset: Put a fixture feed back to three items with new guids.
feed-reset feed="demo":
    @docker compose --profile fixtures exec feed-fixture node src/cli.js reset {{feed}}

# feed-show: List a fixture feed's items.
feed-show feed="demo":
    @docker compose --profile fixtures exec feed-fixture node src/cli.js show {{feed}}

# feeds-poll: Poll enabled pipelines now instead of waiting for beat (optionally one id).
feeds-poll *args:
    @docker compose exec django python ./manage.py poll_feed_pipelines {{args}}

# feeds-runs: Show a pipeline's runs; re-prints when they change (Ctrl-C to stop).
feeds-runs id:
    @docker compose exec django python ./manage.py feed_runs {{id}} --follow

# gateway-bridge: Path B's background bridge on this Mac (`just up` starts it): status, logs, stop, or run (foreground).
gateway-bridge cmd="status":
    @scripts/gateway-bridge.sh {{cmd}}

# grant-premium: Make a wallet premium without Stripe (local only). `--revoke` undoes it.
grant-premium wallet *args:
    @docker compose exec django python ./manage.py grant_premium {{wallet}} {{args}}

# lock: Regenerate sidecar lockfiles that no longer match package.json. Pass --all to regenerate every one.
lock *args:
    @node scripts/sidecar-locks.mjs sync {{args}}

# lock-check: Fail while any sidecar lockfile would make `npm ci` refuse (run before committing).
lock-check:
    @node scripts/sidecar-locks.mjs check

# seed-sdk-link: Run sidecars on ../seed-protocol-sdk (build, pack into vendor/, rebuild). Pass --skip-build if it's built.
seed-sdk-link *args:
    @node scripts/seed-sdk-local.mjs link {{args}}
    @docker compose build feed-ingest feed-publish seed-gateway-proxy
    @just up-again

# seed-sdk-unlink: Pin sidecars to one npm Seed SDK version and rebuild. Pass a version, or pick previous / latest.
seed-sdk-unlink *args:
    @node scripts/seed-sdk-local.mjs unlink {{args}}
    @docker compose build feed-ingest feed-publish seed-gateway-proxy
    @just up-again

# Run `just up` with the flags it last ran with. Compose recreates the rebuilt sidecars, and they
# keep the twin overlay and the bridge's upstream: a bare `docker compose up` drops both, and
# seed-gateway-proxy then dials HyperDHT from Docker Desktop and times out. The bridge restarts
# too, which it needs, since it loaded the SDK from services/seed-gateway-proxy/node_modules.
[private]
up-again:
    #!/usr/bin/env bash
    set -euo pipefail -f
    if [[ ! -f .just-up ]]; then
      echo "just: no record of how \`just up\` last ran, so running it with no flags; run \`just up\` again with yours if you used any" >&2
    fi
    flags="$(cat .just-up 2>/dev/null || true)"
    # Unquoted: one flag per line, none with spaces.
    exec "{{just_executable()}}" up $flags

# seed-sdk-check: Fail while any sidecar is on the local Seed SDK (run before committing).
seed-sdk-check:
    @node scripts/seed-sdk-local.mjs check

# down: Stop containers, and Path B's bridge if `just up` started one.
down:
    @echo "Stopping containers..."
    @docker compose down
    @scripts/gateway-bridge.sh stop

# prune: Remove containers and their volumes.
prune *args:
    @echo "Killing containers and removing volumes..."
    @docker compose down -v {{args}}

# logs: View container logs
logs *args:
    @docker compose logs -f {{args}}

# manage: Executes `manage.py` command.
manage +args:
    @docker compose run --rm django python ./manage.py {{args}}

# pytest: Run tests with pytest.
pytest *args:
    @docker compose run --rm django pytest {{args}}

# test-postgres: Run the tests that need Postgres's locks, which `just pytest` skips. Needs the stack up.
test-postgres:
    @scripts/test-postgres

# emails-install: Install Maizzle deps (host Node 22.12+).
emails-install:
    @cd services/emails && npm install

# emails: Maizzle preview server at http://localhost:3000 (host Node; not Compose).
emails: emails-install
    @cd services/emails && npm run dev

# emails-build: Compile Maizzle → Django templates under permapress_api/emails/templates/emails/.
emails-build: emails-install
    @cd services/emails && npm run build
