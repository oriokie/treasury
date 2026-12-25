#!/usr/bin/env bash
# Release a new version to every church (multi-church mode, SaaS phase 6).
#
#   cd /home/oriokie/apps/treasury && bash deploy/release.sh
#
# 1. backs up every church and the control database
# 2. pulls the code and installs packages
# 3. updates the control database, then each church's database one at a time
#    (a church whose update fails is held read-only; see the console's Releases)
# 4. collects static files and restarts this copy of the app, and no other
#
# Safe to run again. Stops before touching any database if the pull fails.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=".venv/bin/python"; [[ -x "$PY" ]] || PY="python"

echo "== 1/6 Backups"
$PY manage.py each_church backup_db --pre-release --keep 30
$PY manage.py backup_control --keep 72

echo "== 2/6 Code"
git fetch --tags origin
git pull --ff-only
echo "   now at $(cat VERSION) ($(git rev-parse --short HEAD))"

echo "== 3/6 Packages"
$PY -m pip install -r requirements.txt --quiet

echo "== 4/6 Control database"
$PY manage.py migrate --database control --noinput

echo "== 5/6 Each church, one at a time"
FAILED=0
$PY manage.py platform migrate-all || FAILED=1

echo "== 6/6 Static files and restart"
$PY manage.py collectstatic --noinput >/dev/null
# only the service that runs from this folder: another copy of Treasury on the
# same server (the live site, seen from a test copy) must not be touched
SERVICES="$(bash deploy/app_service.sh)"
if [[ -n "$SERVICES" ]]; then
  while read -r unit; do
    sudo systemctl restart "$unit" </dev/null && echo "   restarted ${unit}"
  done <<<"$SERVICES"
else
  echo "   No systemd service runs from $(pwd), so nothing was restarted."
  echo "   Restart the app now (gunicorn: kill -HUP <master PID>; Passenger: touch tmp/restart.txt)."
fi

if [[ $FAILED == 1 ]]; then
  echo "!! Some churches failed to update and are read-only. Open the console's Releases page." >&2
  exit 1
fi
echo "Done."
