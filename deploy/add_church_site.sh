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

SUB="${1:?subdomain, e.g. training-kws}"
ROOT="${2:?root domain, e.g. oriokie.com}"
CPUSER="${3:-tutoress}"
PORT="${4:-8000}"
FQDN="${SUB}.${ROOT}"

[[ "$SUB" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || { echo "Bad subdomain: $SUB" >&2; exit 2; }
[[ "$(id -u)" == 0 ]] || { echo "Run as root (sudo)." >&2; exit 2; }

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
  d="/etc/apache2/conf.d/userdata/${kind}/2_4/${CPUSER}/${FQDN}"
  mkdir -p "$d"
  {
    echo "ProxyPreserveHost On"
    [[ "$kind" == ssl ]] && echo 'RequestHeader set X-Forwarded-Proto "https"'
    echo "ProxyPass /.well-known !"
    echo "ProxyPass / http://127.0.0.1:${PORT}/"
    echo "ProxyPassReverse / http://127.0.0.1:${PORT}/"
  } > "${d}/treasury.conf"
done
/usr/local/cpanel/scripts/ensure_vhost_includes --user="$CPUSER" >/dev/null
/usr/local/cpanel/scripts/rebuildhttpdconf >/dev/null
systemctl restart httpd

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
