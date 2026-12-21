#!/usr/bin/env bash
# Ensure mkcert TLS certs for local Traefik hosts (same pattern as ../permapress .local-ssl).
# Writes .local-ssl/cert.pem + key.pem; regenerates if a required SAN is missing.
# Also writes rootCA.pem and ca-bundle.pem (public roots + mkcert root) so containers
# can fetch *.local.permapress.xyz over HTTPS (Django: SSL_CERT_FILE; Node:
# NODE_EXTRA_CA_CERTS).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SSL_DIR="$ROOT/.local-ssl"
SSL_CERT="$SSL_DIR/cert.pem"
SSL_KEY="$SSL_DIR/key.pem"
SSL_ROOT_CA="$SSL_DIR/rootCA.pem"
SSL_CA_BUNDLE="$SSL_DIR/ca-bundle.pem"

REQUIRED_HOSTS=(
  "api.local.permapress.xyz"
  "flower.local.permapress.xyz"
  "traefik.local.permapress.xyz"
  "fixtures.local.permapress.xyz"
  "ghost.fixtures.local.permapress.xyz"
  "substack.fixtures.local.permapress.xyz"
  "wordpress.fixtures.local.permapress.xyz"
  "plain.fixtures.local.permapress.xyz"
)

cert_covers_required_hosts() {
  local text
  text="$(openssl x509 -noout -text -in "$SSL_CERT" 2>/dev/null || true)"
  local host
  for host in "${REQUIRED_HOSTS[@]}"; do
    if [[ "$text" != *"$host"* ]]; then
      return 1
    fi
  done
  return 0
}

# Public roots + the mkcert root, for containers that fetch local hosts over HTTPS.
# SSL_CERT_FILE replaces httpx's default bundle, so the public roots must be in it too.
ensure_ca_bundle() {
  if [[ -f "$SSL_ROOT_CA" && -f "$SSL_CA_BUNDLE" ]]; then
    return 0
  fi
  if ! command -v mkcert >/dev/null 2>&1; then
    echo "[local-ssl] mkcert is required to write $SSL_CA_BUNDLE" >&2
    exit 1
  fi
  local public_roots
  public_roots="$(python3 -m certifi 2>/dev/null || true)"
  if [[ -z "$public_roots" || ! -f "$public_roots" ]]; then
    public_roots="/etc/ssl/cert.pem"
  fi
  if [[ ! -f "$public_roots" ]]; then
    echo "[local-ssl] No public CA bundle found (certifi or /etc/ssl/cert.pem)" >&2
    exit 1
  fi
  cp "$(mkcert -CAROOT)/rootCA.pem" "$SSL_ROOT_CA"
  cat "$public_roots" "$SSL_ROOT_CA" >"$SSL_CA_BUNDLE"
  echo "[local-ssl] Wrote $SSL_CA_BUNDLE"
}

if [[ -f "$SSL_CERT" && -f "$SSL_KEY" ]] && cert_covers_required_hosts; then
  ensure_ca_bundle
  echo "[local-ssl] TLS certs OK: $SSL_DIR"
  exit 0
fi

if [[ -f "$SSL_CERT" || -f "$SSL_KEY" ]]; then
  echo "[local-ssl] Cert missing SAN(s) for ${REQUIRED_HOSTS[*]}; regenerating (or: rm -rf .local-ssl)"
  rm -rf "$SSL_DIR"
fi

if ! command -v mkcert >/dev/null 2>&1; then
  echo "[local-ssl] mkcert is required for local HTTPS." >&2
  echo "  Install: https://github.com/FiloSottile/mkcert" >&2
  echo "  macOS:   brew install mkcert nss && mkcert -install" >&2
  exit 1
fi

mkdir -p "$SSL_DIR"
echo "[local-ssl] Generating local TLS certs with mkcert…"
# Install local CA if needed (no-op when already trusted).
mkcert -install
mkcert -cert-file "$SSL_CERT" -key-file "$SSL_KEY" "${REQUIRED_HOSTS[@]}"

if [[ ! -f "$SSL_CERT" || ! -f "$SSL_KEY" ]]; then
  echo "[local-ssl] mkcert failed to create cert.pem / key.pem" >&2
  exit 1
fi

echo "[local-ssl] Wrote $SSL_CERT"
ensure_ca_bundle
