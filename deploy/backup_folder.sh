#!/usr/bin/env bash
# Make sure this copy of Treasury has a folder for its local backups that the
# app's user can write to: TREASURY_BACKUP_DIR in .env, or <app folder>_backups
# beside the app. Used by install.sh and setup_same_server.sh, and safe to run
# by hand and to run again:
#
#   sudo bash deploy/backup_folder.sh
#
# A folder that already exists is never changed: it may hold another copy's
# backups.
set -euo pipefail
APP="$(cd "$(dirname "$0")/.." && pwd -P)"
OWNER_OF="${APP}/.env"; [[ -e "$OWNER_OF" ]] || OWNER_OF="$APP"
APP_USER="${1:-$(stat -c %U "$OWNER_OF")}"
as_app() {
  if [[ "$(id -u)" == 0 ]]; then runuser -u "$APP_USER" -- "$@"; else "$@"; fi
}

DIR="$(sed -nE 's/^[[:space:]]*TREASURY_BACKUP_DIR=//p' "${APP}/.env" 2>/dev/null | tail -n 1 | tr -d "\"'\r" | xargs || true)"
CHOSEN=1; [[ -n "$DIR" ]] || { CHOSEN=0; DIR="${APP}_backups"; }
[[ "$DIR" == /* ]] || { echo "TREASURY_BACKUP_DIR must be a full path, not ${DIR}." >&2; exit 2; }

if ! as_app test -e "$DIR" && ! as_app mkdir -m 700 "$DIR" 2>/dev/null; then
  # .env belongs to the app's user, so root doesn't create a folder it names:
  # only the usual one, and only where that user couldn't
  if [[ "$(id -u)" == 0 && $CHOSEN == 0 && ! -e "$DIR" && ! -L "$DIR" ]]; then
    mkdir -m 700 "$DIR"
    chown -h "${APP_USER}:" "$DIR"
  fi
fi
if as_app test -d "$DIR" && as_app test -w "$DIR" && as_app test -x "$DIR"; then
  echo "Backups are kept in ${DIR}."
else
  echo "Treasury can't write to its backup folder ${DIR}, so backups and updates will stop." >&2
  if [[ -e "$DIR" || -L "$DIR" ]]; then
    echo "Let the user ${APP_USER} write to it, or set TREASURY_BACKUP_DIR in .env to a folder of this copy's own." >&2
  else
    echo "As root, run: install -d -o ${APP_USER} -m 700 $(printf %q "$DIR")" >&2
  fi
  exit 1
fi
