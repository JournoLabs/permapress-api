#!/bin/sh
# Local-only Stripe CLI listen sidecar. Soft-fails when API key is missing.
# Writes ephemeral whsec_… to /run/stripe/webhook_secret for Django to read.

set -eu

SECRET_PATH="${STRIPE_WEBHOOK_SECRET_FILE:-/run/stripe/webhook_secret}"
FORWARD_TO="${STRIPE_LISTEN_FORWARD_TO:-http://django:8000/api/webhooks/stripe}"
EVENTS="${STRIPE_LISTEN_EVENTS:-checkout.session.completed,customer.subscription.updated,customer.subscription.deleted,charge.refunded,charge.dispute.closed}"
SECRET_TIMEOUT_SECS="${STRIPE_LISTEN_SECRET_TIMEOUT_SECS:-45}"
# Prefer a CLI-capable key (needs stripecli_session_write). Falls back to STRIPE_API_KEY.
CLI_KEY="${STRIPE_CLI_API_KEY:-${STRIPE_API_KEY:-}}"

log() {
  echo "[stripe-listen] $*" >&2
}

if [ -z "$CLI_KEY" ]; then
  log "No STRIPE_CLI_API_KEY or STRIPE_API_KEY — skipping listen. Checkout return + status pull still work without webhooks."
  exit 0
fi

mkdir -p "$(dirname "$SECRET_PATH")"

write_secret() {
  secret="$1"
  tmp="${SECRET_PATH}.tmp.$$"
  printf '%s\n' "$secret" >"$tmp"
  mv "$tmp" "$SECRET_PATH"
  log "Captured webhook signing secret (wrote ${SECRET_PATH})"
}

key_prefix=$(printf '%s' "$CLI_KEY" | cut -c1-7)
log "Starting stripe listen → ${FORWARD_TO}"
log "Events: ${EVENTS}"
log "Using key prefix ${key_prefix}… (set STRIPE_CLI_API_KEY if rk_test_* lacks stripecli_session_write)"

if command -v stripe >/dev/null 2>&1; then
  STRIPE_BIN=$(command -v stripe)
elif [ -x /bin/stripe ]; then
  STRIPE_BIN=/bin/stripe
else
  log "stripe CLI binary not found in image — skipping listen."
  exit 0
fi

# Stripe CLI prefers env STRIPE_API_KEY over --api-key. Compose env_file sets
# STRIPE_API_KEY to the restricted rk_test_… used by Django; force the CLI key.
export STRIPE_API_KEY="$CLI_KEY"

# Pipe CLI output to container logs and scrape whsec_ from the same stream.
secret_seen=0
last_written=""
deadline=$(($(date +%s) + SECRET_TIMEOUT_SECS))

# shellcheck disable=SC2094
"$STRIPE_BIN" listen \
  --api-key "$CLI_KEY" \
  --forward-to "$FORWARD_TO" \
  --events "$EVENTS" \
  2>&1 | while IFS= read -r line || [ -n "$line" ]; do
  echo "$line"

  case "$line" in
    *whsec_*)
      match=$(printf '%s\n' "$line" | sed -n 's/.*\(whsec_[A-Za-z0-9][A-Za-z0-9]*\).*/\1/p' | head -n 1)
      if [ -n "$match" ] && [ "$match" != "$last_written" ]; then
        write_secret "$match"
        last_written=$match
        secret_seen=1
      fi
      ;;
  esac

  # BusyBox ash rejects spaces in unquoted case patterns — use grep instead.
  if printf '%s' "$line" | grep -q 'more_permissions_required\|Authorization failed\|Permission denied'; then
    log "Stripe CLI auth failed. Restricted keys need Debugging Tools Write (stripecli_session_write), or set STRIPE_CLI_API_KEY to a sk_test_… / capable key."
  fi

  if [ "$secret_seen" -eq 0 ] && [ "$(date +%s)" -ge "$deadline" ]; then
    log "Timed out waiting for signing secret after ${SECRET_TIMEOUT_SECS}s — continuing to listen"
    secret_seen=1
  fi
done

status=$?
log "stripe listen exited (code=${status})"
# Soft-fail: keep Compose from flapping when listen dies.
exit 0
