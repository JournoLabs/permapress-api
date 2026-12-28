#!/usr/bin/env bash
# Path B's HyperDHT hop, run on this Mac in the background.
#
# Docker Desktop drops the HyperDHT holepunch to the remote seed-protocol-server operator
# (HOLEPUNCH_ABORTED from any container, host networking included) while macOS connects in under a
# second. So on macOS `just up` runs services/seed-gateway-proxy here, in hyper-dht mode on
# 127.0.0.1, and the container forwards to it through host.docker.internal.
#
#   scripts/gateway-bridge.sh start [port] [hyper-key]   (re)start in the background; prints the upstream
#   scripts/gateway-bridge.sh stop                        stop it, if this script started it
#   scripts/gateway-bridge.sh status                      running? connected to the operator?
#   scripts/gateway-bridge.sh logs                        follow its log
#   scripts/gateway-bridge.sh has-key                     does .envs/.local/.django name an operator key?
#   scripts/gateway-bridge.sh run [port] [hyper-key]      run in the foreground (debugging)
#
# The key and CORS allowlist come from .envs/.local/.django, like the container's. A key given as
# an argument wins over the file's.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
state="$root/.gateway-bridge"
pidfile="$state/bridge.pid"
logfile="$state/bridge.log"
envfile="$root/.envs/.local/.django"
proxy_dir="$root/services/seed-gateway-proxy"
entry="$proxy_dir/src/index.js"

cmd="${1:-status}"
port="${2:-1986}"
key_arg="${3:-}"

say() { echo "gateway-bridge: $*" >&2; }

# The pid is ours only while it still runs this proxy: never kill a recycled pid.
running_pid() {
  [[ -f $pidfile ]] || return 1
  local pid
  pid="$(cat "$pidfile")"
  [[ -n $pid ]] && ps -p "$pid" -o command= 2>/dev/null | grep -q "seed-gateway-proxy/src/index.js" && echo "$pid"
}

file_key() {
  [[ -f $envfile ]] || return 0
  grep -E '^SEED_GATEWAY_HYPER_KEY=' "$envfile" | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r'
}

# Before anything else `start` checks: with no key there is nothing to run, so node, its modules and
# the port don't matter.
require_key() {
  [[ -f $envfile ]] || { say "$envfile is missing; copy compose/local/django.env.example to it"; exit 1; }
  [[ -n "${key_arg:-$(file_key)}" ]] || { say "no SEED_GATEWAY_HYPER_KEY in $envfile and none given"; exit 3; }
}

prepare() {
  command -v node >/dev/null || { say "node is not installed; use \`just up --container-gateway\`"; exit 1; }
  local major minor
  IFS=. read -r major minor _ <<<"$(node -p 'process.versions.node')"
  if (( major < 20 || (major == 20 && minor < 6) )); then
    say "node $(node -v) is too old (needs 20.6+ for --env-file)"; exit 1
  fi
  # Native Holepunch addons for macOS: the container's node_modules are Linux builds.
  if [[ ! -d $proxy_dir/node_modules/@seedprotocol/gateway-hyper ]]; then
    say "installing the proxy's node_modules for macOS (first run)"
    (cd "$proxy_dir" && npm ci --omit=dev --no-audit --no-fund >&2)
  fi
}

launch_env() {
  local key="${key_arg:-$(file_key)}"
  # This process makes the DHT connection itself, so it must not forward anywhere.
  export SEED_GATEWAY_HYPER_KEY="$key" SEED_GATEWAY_LOCAL_UPSTREAM= \
    SEED_GATEWAY_PROXY_HOST=127.0.0.1 SEED_GATEWAY_PROXY_PORT="$port"
  unset SEED_GATEWAY_STORE_PATH
}

stop() {
  local pid
  if pid="$(running_pid)"; then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 30); do ps -p "$pid" >/dev/null 2>&1 || break; sleep 0.1; done
    ps -p "$pid" >/dev/null 2>&1 && kill -9 "$pid" 2>/dev/null || true
    say "stopped (pid $pid)"
  fi
  rm -f "$pidfile"
}

case "$cmd" in
  start)
    # First, so a bridge whose key was taken away doesn't keep running.
    stop
    require_key
    prepare
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
      say "port $port is taken by another process; pass --gateway-port=N to just up"; exit 1
    fi
    launch_env
    mkdir -p "$state"
    : >"$logfile"
    # nohup and disown: it keeps running after `just up` returns and the terminal closes.
    nohup node --env-file="$envfile" "$entry" >>"$logfile" 2>&1 </dev/null &
    echo $! >"$pidfile"
    disown || true
    for _ in $(seq 1 50); do
      curl -sf --max-time 1 "http://127.0.0.1:$port/health" >/dev/null 2>&1 && break
      running_pid >/dev/null || { say "exited on start:"; tail -5 "$logfile" >&2; exit 1; }
      sleep 0.2
    done
    if curl -sf --max-time 15 "http://127.0.0.1:$port/api/seed-gateway/info" >/dev/null 2>&1; then
      say "running on :$port (pid $(cat "$pidfile")), connected to the operator"
    else
      say "running on :$port (pid $(cat "$pidfile")), but the operator didn't answer /info yet; see \`just gateway-bridge logs\`"
    fi
    # The container's upstream, for `just up`.
    echo "http://host.docker.internal:$port/api/seed-gateway"
    ;;
  stop)
    stop
    ;;
  status)
    if pid="$(running_pid)"; then
      say "running (pid $pid), log $logfile"
      lsof -nP -a -p "$pid" -iTCP -sTCP:LISTEN 2>/dev/null | tail -n +2 | awk '{print "  listening " $9}' >&2
    else
      say "not running"
    fi
    ;;
  logs)
    [[ -f $logfile ]] || { say "no log yet"; exit 0; }
    tail -f "$logfile"
    ;;
  has-key)
    [[ -n "$(file_key)" ]]
    ;;
  run)
    require_key
    prepare
    stop
    launch_env
    exec node --env-file="$envfile" "$entry"
    ;;
  *)
    say "unknown command $cmd (start, stop, status, logs, has-key, run)"; exit 2
    ;;
esac
