#!/usr/bin/env bash
# Print the systemd service that runs this copy of Treasury, one per line if
# there are several, and nothing if there is none.
#
# A server can hold more than one copy (the live site and a test copy), so a
# service is recognised by the folder it runs in, never by the name "treasury":
# that name belongs to whichever copy was installed first.
#
#   bash deploy/app_service.sh [folder of the copy]
set -uo pipefail
APP="$(realpath -e "${1:-$(dirname "$0")/..}")" || exit 1
command -v systemctl >/dev/null || exit 0

unit="" dir="" exec=""
flush() {
  # systemd puts "!" before a folder that is allowed to be missing
  dir="${dir#!}"
  if [[ -n "$dir" && "$exec" == *gunicorn* && "$(realpath -m "$dir")" == "$APP" ]]; then
    echo "$unit"
  fi
  unit="" dir="" exec=""
}
while IFS= read -r line; do
  case "$line" in
    Id=*) unit="${line#Id=}" ;;
    WorkingDirectory=*) dir="${line#WorkingDirectory=}" ;;
    ExecStart=*) exec+="${line#ExecStart=}" ;;
    "") flush ;;
  esac
done < <(systemctl show '*.service' -p Id -p WorkingDirectory -p ExecStart 2>/dev/null; echo)
exit 0
