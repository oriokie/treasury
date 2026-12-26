#!/usr/bin/env bash
# Prepare this server once, so the Treasury console can add churches by itself:
# their databases, subdomains, web server settings and certificates all here.
# No cPanel or Cloudflare token is needed. Run it from the folder of the copy
# of Treasury whose console adds the churches:
#
#   sudo bash deploy/setup_same_server.sh <domain> <cpanel user> <gunicorn port>
#   sudo bash deploy/setup_same_server.sh oriokie.com tutoress 8000
#
# It changes only this copy's .env (a copy is kept) and its database user's
# rights, and creates this copy's backup folder if it is missing. The new rights cover new databases named
# <cpanel user>_ch<port>_..., so no existing database, and no other copy of
# Treasury, is within reach. Safe to run again.
set -euo pipefail
DOMAIN="${1:?domain, e.g. oriokie.com}"
CPUSER="${2:?cPanel user, e.g. tutoress}"
PORT="${3:?the port in GUNICORN_BIND of this copy of the app, e.g. 8000}"
[[ "$(id -u)" == 0 ]] || { echo "Run as root (sudo)." >&2; exit 2; }
[[ "$DOMAIN" =~ ^[a-z0-9.-]+\.[a-z]+$ ]] || { echo "Bad domain: $DOMAIN" >&2; exit 2; }
[[ "$CPUSER" =~ ^[a-z][a-z0-9_-]*$ ]] || { echo "Bad cPanel user: $CPUSER" >&2; exit 2; }
[[ "$PORT" =~ ^[0-9]{2,5}$ ]] || { echo "Bad port: $PORT" >&2; exit 2; }

APP="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${APP}/.env"
[[ -f "$ENV_FILE" && ! -L "$ENV_FILE" ]] || { echo "No .env in ${APP}." >&2; exit 2; }
APP_USER="$(stat -c %U "$ENV_FILE")"
[[ "$APP_USER" != root ]] || { echo "${ENV_FILE} belongs to root. Give it to the app's own user first." >&2; exit 2; }
as_app() { (cd "$APP" && runuser -u "$APP_USER" -- "$@"); }
setting() { as_app sed -nE "s/^[[:space:]]*$1=//p" .env | tail -n 1 | tr -d "\"'\r" | xargs; }

[[ "$(setting TREASURY_MULTI_CHURCH | tr '[:upper:]' '[:lower:]')" =~ ^(1|true|yes|on)$ ]] || {
  echo "This copy runs a single church (TREASURY_MULTI_CHURCH is off in ${ENV_FILE}). Nothing was changed." >&2; exit 3; }
BIND="$(setting GUNICORN_BIND)"
[[ "${BIND##*:}" == "$PORT" || ( -z "$BIND" && "$PORT" == 8000 ) ]] || {
  echo "This copy listens on '${BIND:-port 8000}', not port ${PORT}. Nothing was changed." >&2; exit 3; }
DB_USER="$(setting MYSQL_USER)"
[[ "$DB_USER" =~ ^[A-Za-z0-9_]{1,80}$ && "$DB_USER" != root ]] || {
  echo "MYSQL_USER in ${ENV_FILE} isn't a user this script can give rights to." >&2; exit 3; }

echo "== 1/5 Database rights for ${DB_USER}"
PREFIX="${CPUSER//-/_}_ch${PORT}_"
HOSTS="$(mysql -N -B -e "SELECT Host FROM mysql.user WHERE User='${DB_USER}'")"
[[ -n "$HOSTS" ]] || { echo "MySQL has no user ${DB_USER}." >&2; exit 3; }
while read -r h; do
  [[ "$h" =~ ^[A-Za-z0-9.%:_-]+$ ]] || continue
  # \_ is a plain underscore in a grant; a bare _ would match any character
  mysql -e "GRANT ALL PRIVILEGES ON \`${PREFIX//_/\\_}%\`.* TO '${DB_USER}'@'${h}'"
done <<<"$HOSTS"
echo "   new databases named ${PREFIX}... only"

echo "== 2/5 Console settings"
IP="$(cat "${TREASURY_MAINIP:-/var/cpanel/mainip}" 2>/dev/null || true)"
PY="${APP}/.venv/bin/python"; [[ -x "$PY" ]] || PY=python3
as_app "$PY" manage.py platform same-server --domain "$DOMAIN" --db-prefix "$PREFIX" \
  --cpanel-user "$CPUSER" --server-ip "$IP"

echo "== 3/5 Addresses the app accepts"
NOW="$(setting DJANGO_ALLOWED_HOSTS)"
RESTART=0
if [[ -z "$NOW" || ",$NOW," == *",*,"* || ",${NOW// /}," == *",.${DOMAIN},"* ]]; then
  echo "   covers .${DOMAIN} already"
else
  as_app cp -p .env ".env.before-same-server"
  as_app sed -i -E "s/^([[:space:]]*DJANGO_ALLOWED_HOSTS=).*/\1${NOW// /},.${DOMAIN}/" .env
  RESTART=1
  echo "   added .${DOMAIN} (the old file is .env.before-same-server)"
fi

echo "== 4/5 Backup folder"
bash "${APP}/deploy/backup_folder.sh" "$APP_USER" | sed 's/^/   /'

echo "== 5/5 Server helper"
bash "${APP}/deploy/install_site_helper.sh" "$DOMAIN" "$CPUSER" "$PORT"

echo
echo "Done. What is left, once:"
SERVICE="$(bash "${APP}/deploy/app_service.sh" "$APP" | paste -sd' ')"
[[ $RESTART == 0 ]] || echo "- Restart this copy of the app, so it reads .env again: systemctl restart ${SERVICE:-<its service>}"
echo "- In Cloudflare, under ${DOMAIN}, DNS, Records, add:"
echo "    Type A   Name *   IPv4 ${IP:-<this server>}   Proxy on"
echo "  It covers every new church. Addresses that have their own record keep it."
