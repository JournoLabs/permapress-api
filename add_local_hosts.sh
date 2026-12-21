#!/bin/bash

# Add local PermaPress hostnames to /etc/hosts (127.0.0.1).
# Used for Traefik subdomain routing; run manually with sudo.

set -e  # Exit on any error

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

print_status() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

if [[ $EUID -ne 0 ]]; then
   print_error "This script must be run as root (use sudo)"
   exit 1
fi

HOSTS_FILE="/etc/hosts"
BACKUP_FILE="/etc/hosts.backup.$(date +%Y%m%d_%H%M%S)"

# Every local host either repo serves, so one run covers both (keep in sync with the other
# repo's add_local_hosts.sh). permapress (`bun dev:web`): the site and the SPA.
# permapress-api (Traefik): the API (also billing and Path B), Flower, the dashboard, the feed fixture.
DOMAINS=(
    "local.permapress.xyz"
    "app.local.permapress.xyz"
    "api.local.permapress.xyz"
    "flower.local.permapress.xyz"
    "traefik.local.permapress.xyz"
    "fixtures.local.permapress.xyz"
    "ghost.fixtures.local.permapress.xyz"
    "substack.fixtures.local.permapress.xyz"
    "wordpress.fixtures.local.permapress.xyz"
    "plain.fixtures.local.permapress.xyz"
)

# Whole hostname on a 127.0.0.1 line: local.permapress.xyz must not match app.local.permapress.xyz.
has_domain() {
    awk -v d="$1" '$1 == "127.0.0.1" { for (i = 2; i <= NF && $i !~ /^#/; i++) if ($i == d) found = 1 } END { exit !found }' "$HOSTS_FILE"
}

print_status "Starting hosts file modification..."

print_status "Creating backup of current hosts file: $BACKUP_FILE"
cp "$HOSTS_FILE" "$BACKUP_FILE"

if [[ ! -f "$BACKUP_FILE" ]]; then
    print_error "Failed to create backup file"
    exit 1
fi

print_status "Backup created successfully"

if ! grep -q "# PermaPress local domains" "$HOSTS_FILE"; then
    echo "" >> "$HOSTS_FILE"
    echo "# PermaPress local domains" >> "$HOSTS_FILE"
    print_status "Added comment section for PermaPress domains"
fi

# Earlier hosts used local.<service>.permapress.xyz (and local.billing / local.feeds, now served
# by the API and the fixture). Drop those lines; the backup above keeps them.
stale_re='^[[:space:]]*127\.0\.0\.1[[:space:]]+local\.[a-z0-9-]+\.permapress\.xyz[[:space:]]*$'
stale_count=$(grep -cE "$stale_re" "$HOSTS_FILE" || true)
if [[ "$stale_count" -gt 0 ]]; then
    kept="$(grep -vE "$stale_re" "$HOSTS_FILE")"
    printf '%s\n' "$kept" > "$HOSTS_FILE"
    print_status "Removed $stale_count old local.<service>.permapress.xyz entries"
fi

added_count=0
already_exists_count=0

for domain in "${DOMAINS[@]}"; do
    if has_domain "$domain"; then
        print_warning "Domain $domain already exists in hosts file, skipping..."
        already_exists_count=$((already_exists_count + 1))
    else
        echo "127.0.0.1 $domain" >> "$HOSTS_FILE"
        print_status "Added: $domain"
        added_count=$((added_count + 1))
    fi
done

print_status "Modification complete!"
print_status "Added $added_count new domains"
print_status "Skipped $already_exists_count existing domains"
print_status "Backup saved to: $BACKUP_FILE"

echo ""
print_status "Current PermaPress entries in hosts file:"
grep "127.0.0.1.*permapress.xyz" "$HOSTS_FILE" || print_warning "No PermaPress entries found"

echo ""
print_status "You can test the domains with: ping app.local.permapress.xyz"
print_status "To restore the original hosts file, run: sudo cp $BACKUP_FILE $HOSTS_FILE"
