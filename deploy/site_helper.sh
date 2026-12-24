#!/usr/bin/env bash
# Runs as root every minute (cron, see install_site_helper.sh). Takes the
# addresses the Treasury console has asked for and gives each one its web
# server settings with add_church_site.sh.
#
#   site_helper.sh <config file>
#
# The queue folder belongs to the app's user, so nothing in it is trusted: the
# folder is only read and written as that user, and a request is used only if
# it is exactly one plain name under the configured domain.
set -uo pipefail
PATH=/usr/sbin:/usr/bin:/sbin:/bin
HERE="$(cd "$(dirname "$0")" && pwd)"
# root-owned: QUEUE, APP_USER, CPANEL_USER, ROOT_DOMAIN, PORT
# shellcheck disable=SC1090
source "${1:?config file}"

exec 9>"${TREASURY_LOCK_DIR:-/run}/treasury-site-helper-${PORT}.lock"
flock -n 9 || exit 0

as_app() { runuser -u "$APP_USER" -- "$@"; }
answer() {   # <id> <ok|err> <text>
  printf '%s\n' "$3" | tail -c 1400 | as_app tee "${QUEUE}/$1.$2" >/dev/null
  as_app rm -f "${QUEUE}/$1.req"
}

as_app mkdir -p -m 700 "$QUEUE" || exit 1
as_app touch "${QUEUE}/alive"

for id in $(as_app ls "$QUEUE" | sed -nE 's/^([0-9]{1,12})\.req$/\1/p' | sort -n | head -5); do
  host="$(as_app head -c 300 "${QUEUE}/${id}.req" | head -n 1)"
  sub="${host%".${ROOT_DOMAIN}"}"
  if [[ "$host" != "${sub}.${ROOT_DOMAIN}" || ! "$sub" =~ ^[a-z][a-z0-9-]{0,61}[a-z0-9]$ ]]; then
    answer "$id" err "The server helper only adds addresses directly under ${ROOT_DOMAIN}. Add this one by hand."
    continue
  fi
  if out="$(timeout 600 bash "${HERE}/add_church_site.sh" "$sub" "$ROOT_DOMAIN" "$CPANEL_USER" "$PORT" 2>&1 9>&-)"; then
    answer "$id" ok "$out"
  else
    answer "$id" err "$(tail -n 3 <<<"$out")"
  fi
done
