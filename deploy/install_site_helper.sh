#!/usr/bin/env bash
# Install the helper that opens new churches' addresses (docs/CONSOLE.md).
# Run once for each copy of the app, from that copy's folder:
#
#   sudo bash deploy/install_site_helper.sh <root domain> <cpanel user> <gunicorn port>
#   sudo bash deploy/install_site_helper.sh oriokie.com tutoress 8000
#
# It changes nothing on the web server itself. Safe to run again.
set -euo pipefail
DOMAIN="${1:?root domain, e.g. oriokie.com}"
CPUSER="${2:?cPanel user, e.g. tutoress}"
PORT="${3:?the port in GUNICORN_BIND of this copy of the app, e.g. 8000}"
[[ "$(id -u)" == 0 ]] || { echo "Run as root (sudo)." >&2; exit 2; }
[[ "$DOMAIN" =~ ^[a-z0-9.-]+\.[a-z]+$ ]] || { echo "Bad domain: $DOMAIN" >&2; exit 2; }
[[ "$CPUSER" =~ ^[a-z][a-z0-9_-]*$ ]] || { echo "Bad cPanel user: $CPUSER" >&2; exit 2; }
[[ "$PORT" =~ ^[0-9]{2,5}$ ]] || { echo "Bad port: $PORT" >&2; exit 2; }

APP="$(cd "$(dirname "$0")/.." && pwd)"
# the user the app runs as owns .env
OWNER_OF="${APP}/.env"; [[ -e "$OWNER_OF" ]] || OWNER_OF="$APP"
APP_USER="$(stat -c %U "$OWNER_OF")"
[[ "$APP_USER" != root ]] || { echo "${OWNER_OF} belongs to root. Give it to the app's own user first." >&2; exit 2; }

# root's own copies: the app's user must not be able to change what root runs
LIB=/usr/local/lib/treasury-site-helper/"$PORT"
install -d -o root -g root -m 755 "$LIB"
install -o root -g root -m 755 "$APP/deploy/site_helper.sh" "$APP/deploy/add_church_site.sh" "$LIB/"
{
  printf 'QUEUE=%q\n' "${APP}/site_queue"
  printf 'APP_USER=%q\nCPANEL_USER=%q\nROOT_DOMAIN=%q\nPORT=%q\n' "$APP_USER" "$CPUSER" "$DOMAIN" "$PORT"
} > "$LIB/config"
chmod 644 "$LIB/config"
echo "* * * * * root /bin/bash $LIB/site_helper.sh $LIB/config >/dev/null 2>&1" \
  > "/etc/cron.d/treasury-site-helper-${PORT}"
chmod 644 "/etc/cron.d/treasury-site-helper-${PORT}"
bash "$LIB/site_helper.sh" "$LIB/config"
echo "Installed for ${APP} (user ${APP_USER}, port ${PORT}, *.${DOMAIN})."
echo "The console's Settings page should now show the server helper as running."
