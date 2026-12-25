#!/usr/bin/env bash
# Give a church its web address on this cPanel/WHM server (SaaS plan, phase 3).
#
#   sudo bash deploy/add_church_site.sh <subdomain> <root domain> [cpanel user] [gunicorn port]
#   sudo bash deploy/add_church_site.sh training-kws oriokie.com tutoress 8000
#
# Creates the cPanel subdomain, points it at the Treasury app the same way
# kws.oriokie.com is (Apache proxy includes, nginx rebuild) and asks AutoSSL
# for its certificate. Safe to run again. Needs root.
# Register the church afterwards: manage.py church_add (or training_add).
set -euo pipefail

# cPanel's own commands (uapi) aren't on the path of cron or sudo everywhere
PATH="${PATH}:/usr/local/cpanel/bin"

SUB="${1:?subdomain, e.g. training-kws}"
ROOT="${2:?root domain, e.g. oriokie.com}"
CPUSER="${3:-tutoress}"
PORT="${4:-8000}"
FQDN="${SUB}.${ROOT}"

[[ "$SUB" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || { echo "Bad subdomain: $SUB" >&2; exit 2; }
[[ "$(id -u)" == 0 ]] || { echo "Run as root (sudo)." >&2; exit 2; }

[[ "$PORT" =~ ^[0-9]{2,5}$ ]] || { echo "Bad port: $PORT" >&2; exit 2; }
USERDATA="${TREASURY_USERDATA:-/etc/apache2/conf.d/userdata}"

# Never take over an address that is in use. One that already goes to another
# port is another copy of Treasury (the live site, seen from a test copy), and
# a subdomain with a page of its own is another website.
CONFIGURED=0
for kind in ssl std; do
  d="${USERDATA}/${kind}/2_4/${CPUSER}/${FQDN}"
  [[ -d "$d" ]] || continue
  while read -r target; do
    if [[ "$target" == "http://127.0.0.1:${PORT}/" ]]; then
      CONFIGURED=1
    else
      echo "${FQDN} already goes to ${target}. Nothing was changed." >&2
      exit 3
    fi
  done < <(cat "$d"/*.conf 2>/dev/null | awk 'tolower($1)=="proxypass" && $2=="/" {print $3}')
done
if [[ $CONFIGURED == 0 ]]; then
  HOME_DIR="$(getent passwd "$CPUSER" | cut -d: -f6 || true)"
  for f in "${HOME_DIR}/public_html/${SUB}"/index.* "${HOME_DIR}/${FQDN}"/index.*; do
    if [[ -n "$HOME_DIR" && -e "$f" ]]; then
      echo "${FQDN} is another website (${f}). Nothing was changed." >&2
      exit 3
    fi
  done
fi

echo "== 1/5 cPanel subdomain ${FQDN} (account ${CPUSER})"
if uapi --user="$CPUSER" DomainInfo list_domains --output=json | grep -q "\"${FQDN}\""; then
  echo "   already exists"
else
  uapi --user="$CPUSER" SubDomain addsubdomain domain="$SUB" rootdomain="$ROOT" \
       dir="public_html/${SUB}" disallowdot=1 >/dev/null
  echo "   created"
fi

echo "== 2/5 Apache proxy includes"
for kind in ssl std; do
  d="${USERDATA}/${kind}/2_4/${CPUSER}/${FQDN}"
  mkdir -p "$d"
  {
    echo "ProxyPreserveHost On"
    [[ "$kind" == ssl ]] && echo 'RequestHeader set X-Forwarded-Proto "https"'
    echo "ProxyPass /.well-known !"
    echo "ProxyPass / http://127.0.0.1:${PORT}/"
    echo "ProxyPassReverse / http://127.0.0.1:${PORT}/"
  } > "${d}/treasury.conf"
done
# not ensure_vhost_includes: it restarts Apache by itself, before the test below
/usr/local/cpanel/scripts/rebuildhttpdconf >/dev/null
# A test first, then a graceful reload: the other sites on the server are not
# interrupted, and a bad file is taken out again instead of stopping Apache.
if ! CHECK="$(httpd -t 2>&1)"; then
  if [[ $CONFIGURED == 0 ]]; then
    rm -f "${USERDATA}"/{ssl,std}/2_4/"${CPUSER}/${FQDN}/treasury.conf"
    /usr/local/cpanel/scripts/rebuildhttpdconf >/dev/null || true
  fi
  echo "Apache refused the new settings, so it was not reloaded: ${CHECK}" >&2
  exit 4
fi
# cPanel's own script, because "systemctl reload httpd" is a full restart there
if ! OUT="$(/usr/local/cpanel/scripts/restartsrv_httpd --graceful 2>&1)"; then
  echo "Apache did not reload: ${OUT}" >&2
  exit 5
fi
if ! grep -qsE "^[^#]*userdata/(ssl|std)/2_4/${CPUSER}/${FQDN}/" "${TREASURY_HTTPD_CONF:-/etc/apache2/conf/httpd.conf}"; then
  echo "   note: Apache's httpd.conf doesn't name this address's settings. If it doesn't open, run"
  echo "   /usr/local/cpanel/scripts/ensure_vhost_includes --user=${CPUSER} --no-restart"
  echo "   and then this command again"
fi

echo "== 3/5 nginx"
/usr/local/cpanel/scripts/ea-nginx config --all >/dev/null 2>&1 || true
systemctl reload nginx 2>/dev/null || true

echo "== 4/5 AutoSSL (certificate usually within the hour)"
/usr/local/cpanel/bin/autossl_check --user="$CPUSER" >/dev/null 2>&1 &

echo "== 5/5 check"
if curl -fsS -H "Host: ${FQDN}" "http://127.0.0.1:${PORT}/healthz/" >/dev/null; then
  echo "   app answers for ${FQDN}"
else
  echo "   app does not answer yet: add ${FQDN} to the church (church_add / training_add)"
  echo "   and make sure DJANGO_ALLOWED_HOSTS covers it (for example .${ROOT})"
fi
echo "Done: https://${FQDN}/"
