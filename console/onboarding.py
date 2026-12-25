"""Opening a new church to the web, after its database is ready.

``console.provision`` builds the church. What is left is what used to be done
by hand on the server for each one: a DNS record, the subdomain and its web
server settings, a first backup, and telling the treasurer. Each is a SetupStep
the set-up page shows. ``advance`` does whatever can be done now, and is
called when the church is built, by run_jobs, and from the page's buttons.

The console never runs anything as root. For the web server it leaves a
request in a folder, and a small root-owned helper installed once on the
server (deploy/install_site_helper.sh) picks it up. Without the helper, the
page shows the one command to run.
"""
import datetime as dt
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from console.provision import CpanelAPI, ProvisionError, _cpanel_names, mail_available

logger = logging.getLogger(__name__)

USER_AGENT = "Treasury-console/1.0"
#: the helper runs every minute: older than this, it has stopped
HELPER_ALIVE_SECONDS = 300
#: a step still running after this was cut off by a restart
STUCK = dt.timedelta(minutes=10)
#: how long run_jobs keeps checking a new church by itself
WATCH_DAYS = 14


# ---------------------------------------------------------------- database

def database_names(ps, code):
    """The names to give the church's database and user, cPanel's prefix
    included."""
    return _cpanel_names(ps, code)


def _friendly(exc):
    text = str(exc)
    for code, words in (
            ("1045", "The user name or password was refused."),
            ("1044", "That user has no rights on this database. In cPanel, add the user to "
                     "the database with ALL PRIVILEGES."),
            ("1049", "There is no database with that name."),
            ("2003", "The database server didn't answer."),
            ("2005", "The database server's name wasn't found.")):
        if re.search(rf"\b{code}\b", text):
            return words
    return f"It could not be opened: {text[:200]}"


def check_database(ps, name, user="", password="", host=None, *, retry=False):
    """A database made by hand is safe to build a church in: it opens, it is
    empty, and it belongs to nothing else. Raises ProvisionError otherwise.

    This is what stops a mistyped name from building a new church on top of
    another church's books. On a retry the job may have left its own tables,
    but must still check ownership before writing to the database."""
    from django.db import connection, connections
    from tenants import context
    from tenants.models import Church
    name = (name or "").strip()
    if not name:
        raise ProvisionError("Give the name of the database.")
    other = Church.objects.using("control").filter(db_name__iexact=name).first()
    if other is not None:
        raise ProvisionError(f"{name} is the database of {other.name}.")
    own = {str(connections.settings[a]["NAME"]).lower()
           for a in ("default", "control") if a in connections.settings}
    if name.lower() in own:
        raise ProvisionError(f"{name} is one of the platform's own databases.")
    if connections["control"].vendor == "sqlite" and not os.path.isfile(name):
        raise ProvisionError("There is no database with that name.")
    trial = Church(code="database-check", name="database check", db_name=name,
                   db_user=user or "", db_password=password or "",
                   db_host=(ps.db_host if host is None else host) if user else "")
    try:
        with context.use(trial):
            with connection.cursor() as cur:
                tables = connection.introspection.table_names(cur)
    except Exception as exc:  # noqa: BLE001 - said in plain words
        raise ProvisionError(_friendly(exc)) from exc
    if tables and not retry:
        raise ProvisionError(f"{name} already has {len(tables)} table(s) in it. "
                             f"Create a new, empty database for this church.")


# ---------------------------------------------------------------- Cloudflare

class Cloudflare:
    """Adds one A record. Never changes or removes one that is there."""

    BASE = "https://api.cloudflare.com/client/v4"

    def __init__(self, ps):
        if not ps.cloudflare_token:
            raise ProvisionError("Set the Cloudflare API token first.")
        self.ps = ps

    def call(self, method, path, body=None, **params):
        url = self.BASE + path + (f"?{urllib.parse.urlencode(params)}" if params else "")
        req = urllib.request.Request(
            url, method=method, data=json.dumps(body).encode() if body else None,
            headers={"Authorization": f"Bearer {self.ps.cloudflare_token}",
                     "Content-Type": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - fixed host
                data = json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode() or "{}")
            except ValueError:
                data = {}
            data["success"] = False
            data.setdefault("errors", [{"message": f"HTTP {exc.code}"}])
        except Exception as exc:  # noqa: BLE001
            raise ProvisionError(f"Cloudflare didn't answer: {exc}") from exc
        if not data.get("success"):
            why = "; ".join(e.get("message", "") for e in data.get("errors") or []) \
                or "no reason given"
            raise ProvisionError(f"Cloudflare: {why}")
        return data.get("result")

    def zone(self, domain):
        """The zone that holds ``domain``: itself or a parent of it."""
        labels = domain.strip(".").lower().split(".")
        for i in range(len(labels) - 1):
            name = ".".join(labels[i:])
            for z in self.call("GET", "/zones", name=name) or []:
                if z.get("name", "").lower() == name:
                    return z["id"], name
        raise ProvisionError(f"This Cloudflare token can't see the domain {domain}.")

    def add_address(self, host, ip):
        zone, _ = self.zone(host)
        there = [r for r in self.call("GET", f"/zones/{zone}/dns_records",
                                      **{"name.exact": host}) or []
                 if r.get("name", "").lower() == host.lower()
                 and r.get("type") in ("A", "AAAA", "CNAME")]
        if there:
            if all(r["type"] == "A" and r.get("content") == ip for r in there):
                return f"The record for {host} was there already."
            now = ", ".join(f"{r['type']} {r.get('content')}" for r in there)
            raise ProvisionError(f"{host} already has a different record ({now}). It was left "
                                 f"alone: change it in Cloudflare if it is not in use.")
        self.call("POST", f"/zones/{zone}/dns_records", body={
            "type": "A", "name": host, "content": ip, "ttl": 1,
            "proxied": bool(self.ps.cloudflare_proxied),
            "comment": "Added by the Treasury console"})
        return f"Added {host}, pointing to {ip}."


def dns_ready(ps):
    return bool(ps.cloudflare_token and ps.server_ip)


def resolves(host):
    """Whether the address has a DNS record."""
    try:
        socket.getaddrinfo(host, 443)
        return True
    except OSError:
        return False


_wildcard = {}


def wildcard_dns(ps):
    """Whether every address under the product domain has a DNS record already
    (one record named *). Remembered for five minutes."""
    domain = ps.product_domain
    if not domain:
        return False
    at, found = _wildcard.get(domain, (0, False))
    if time.monotonic() - at > 300 or not at:
        found = resolves(f"any-new-church-{int(time.time())}.{domain}")
        _wildcard[domain] = (time.monotonic(), found)
    return found


# ---------------------------------------------------------------- web server helper

def queue_dir():
    return Path(getattr(settings, "TREASURY_SITE_QUEUE", "")
                or Path(settings.BASE_DIR) / "site_queue")


def helper_alive():
    """Whether the root helper has run in the last few minutes."""
    try:
        return time.time() - (queue_dir() / "alive").stat().st_mtime < HELPER_ALIVE_SECONDS
    except OSError:
        return False


def _ask_helper(step, host):
    folder = queue_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for ext in ("ok", "err"):
        (folder / f"{step.pk}.{ext}").unlink(missing_ok=True)
    tmp = folder / f"{step.pk}.tmp"
    tmp.write_text(host + "\n")
    os.replace(tmp, folder / f"{step.pk}.req")


def _helper_answer(step):
    """(ok, text) once the helper has answered, else None."""
    for ext in ("ok", "err"):
        path = queue_dir() / f"{step.pk}.{ext}"
        try:
            text = path.read_text(errors="replace").strip()
        except OSError:
            continue
        path.unlink(missing_ok=True)
        return ext == "ok", text[-1500:]
    return None


# ---------------------------------------------------------------- is it open?

def site_token(code):
    """What /healthz/ on a church's address answers with, so the console can
    tell its own church from another site, or another copy of the app."""
    from django.utils.crypto import salted_hmac
    return salted_hmac("treasury.site", code).hexdigest()[:32]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe(host, code):
    """Open the church's address from outside. Returns (ok, words)."""
    if not resolves(host):
        return False, "The address has no DNS record yet, or it hasn't spread."
    req = urllib.request.Request(f"https://{host}/healthz/",
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=12) as resp:
            status, token = resp.status, resp.headers.get("X-Treasury-Site", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            return False, ("The app refuses this address. Add it to DJANGO_ALLOWED_HOSTS in "
                           ".env and restart the app.")
        if 520 <= exc.code <= 527:
            return False, (f"Cloudflare answers, but can't reach the server for this address "
                           f"(error {exc.code}). The certificate may still be on its way.")
        return False, f"The address answers, but not with this church yet (HTTP {exc.code})."
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLError):
            return False, "The certificate isn't ready yet. AutoSSL adds it within the hour."
        return False, f"The address doesn't answer yet ({exc.reason})."
    except OSError as exc:
        return False, f"The address doesn't answer yet ({exc})."
    if token != site_token(code):
        return False, ("Another site, or another copy of Treasury, answers at this address. "
                       "The web server isn't sending it here yet.")
    return True, f"https://{host} opens with its certificate (HTTP {status})."


# ---------------------------------------------------------------- the steps

def plan(ps, job):
    """The step rows for a church that has just been built."""
    from console.models import SetupStep
    keys = [SetupStep.DNS]
    if ps.create_subdomain and ps.cpanel_token:
        keys.append(SetupStep.SUBDOMAIN)
    keys += [SetupStep.WEB, SetupStep.LIVE, SetupStep.BACKUP, SetupStep.EMAIL, SetupStep.LOGIN]
    for i, key in enumerate(keys):
        SetupStep.objects.using("control").get_or_create(
            job=job, key=key, defaults={"position": i})


def after_setup(job, by="system"):
    """Called once the church is built. Never raises: the church is ready
    whatever happens here."""
    from console.models import PlatformSettings
    try:
        plan(PlatformSettings.get(), job)
        advance(job, by=by)
    except Exception:  # noqa: BLE001
        logger.exception("Opening %s to the web failed", job.code)


def _claim(step):
    """Take a step to work on. Only one caller wins, so an email or a DNS
    record is never sent twice."""
    from console.models import SetupStep
    now = timezone.now()
    won = SetupStep.objects.using("control").filter(
        pk=step.pk, state=step.state).update(state=SetupStep.RUNNING, updated_at=now) == 1
    if won:
        step.state, step.updated_at = SetupStep.RUNNING, now
    return won


def _set(step, state, note=""):
    step.state, step.note, step.updated_at = state, note[:2000], timezone.now()
    step.save(using="control", update_fields=["state", "note", "updated_at"])


def _run(step, fn):
    """Claim ``step``, do ``fn`` and record what it says."""
    from console.models import SetupStep
    if not _claim(step):
        return
    try:
        _set(step, SetupStep.DONE, fn() or "")
    except Exception as exc:  # noqa: BLE001 - shown on the page, with Try again
        logger.warning("Set-up step %s of job %s failed: %s", step.key, step.job_id, exc)
        _set(step, SetupStep.FAILED, str(exc) or type(exc).__name__)


def advance(job, by="system", check=True):
    """Do every step that can be done now. Safe to call again at any time.
    ``check`` False leaves out opening the church's address."""
    from console.models import PlatformSettings, SetupStep
    from tenants.models import Church
    church = job.church
    if church is None or church.status != Church.ACTIVE:
        return
    ps = PlatformSettings.get()
    SetupStep.objects.using("control").filter(
        job=job, state=SetupStep.RUNNING, updated_at__lt=timezone.now() - STUCK).update(
        state=SetupStep.FAILED, note="Stopped part way (the app restarted). Press Try again.")
    steps = {s.key: s for s in SetupStep.objects.using("control").filter(job=job)}
    # Planning runs after the database job commits. A restarted worker may
    # have left no steps, or just a prefix (LOGIN is always inserted last).
    if SetupStep.LOGIN not in steps:
        plan(ps, job)
        steps = {s.key: s for s in SetupStep.objects.using("control").filter(job=job)}
    waiting = (SetupStep.WAITING, SetupStep.TODO)

    s = steps.get(SetupStep.DNS)
    if s and s.state in waiting:
        if job.host.endswith(f".{ps.product_domain}") and wildcard_dns(ps):
            _run(s, lambda: f"Covered by the record for every address under "
                            f"{ps.product_domain}.")
        elif dns_ready(ps):
            _run(s, lambda: Cloudflare(ps).add_address(job.host, ps.server_ip))
        elif s.state != SetupStep.TODO:
            _set(s, SetupStep.TODO)

    s = steps.get(SetupStep.SUBDOMAIN)
    if s and s.state in waiting:
        _run(s, lambda: create_subdomain(ps, job.host))

    s = steps.get(SetupStep.WEB)
    if s:
        _advance_web(s, job)

    s = steps.get(SetupStep.LIVE)
    if s and check and s.state in waiting and _claim(s):
        try:
            ok, words = probe(job.host, church.code)
        except Exception as exc:  # noqa: BLE001
            ok, words = False, f"The check failed: {exc}"
        _set(s, SetupStep.DONE if ok else SetupStep.WAITING, words)
        if ok:
            from console.auth import audit
            audit(by, "church.site_live", church, job.host)
    if s and s.state == SetupStep.DONE:
        # the address opens, so whoever did these did them
        for key in (SetupStep.DNS, SetupStep.SUBDOMAIN, SetupStep.WEB):
            before = steps.get(key)
            if before and before.state not in (SetupStep.DONE, SetupStep.RUNNING):
                _set(before, SetupStep.DONE, "The address opens.")

    s = steps.get(SetupStep.BACKUP)
    if s and s.state in waiting:
        _run(s, lambda: first_backup(church))

    s = steps.get(SetupStep.EMAIL)
    if s and s.state in waiting and steps[SetupStep.LIVE].state == SetupStep.DONE:
        _run(s, lambda: send_email(church))

    s = steps.get(SetupStep.LOGIN)
    if s and s.state in waiting:
        who = signed_in(church)
        if who:
            _set(s, SetupStep.DONE, f"{who} has signed in.")


def _advance_web(step, job):
    """Hand the address to the root helper, or say what to run."""
    from console.models import SetupStep
    if step.state == SetupStep.WAITING and step.note:
        answer = _helper_answer(step)       # asked before: has it answered?
        if answer:
            ok, text = answer
            _set(step, SetupStep.DONE if ok else SetupStep.FAILED,
                 "The web server sends the address to Treasury." if ok
                 else text or "The server helper gave no reason.")
        elif not helper_alive():
            _set(step, SetupStep.TODO)
        return
    if step.state not in (SetupStep.WAITING, SetupStep.TODO):
        return
    if not helper_alive():
        if step.state != SetupStep.TODO:
            _set(step, SetupStep.TODO)
        return
    try:
        _ask_helper(step, job.host)
    except OSError as exc:
        _set(step, SetupStep.FAILED, f"The request to the server helper wasn't saved: {exc}")
        return
    _set(step, SetupStep.WAITING, "The server helper has been asked. It runs every minute.")


def create_subdomain(ps, host):
    """The church's subdomain, through cPanel. One that exists is left alone."""
    if not ps.product_domain or not host.endswith("." + ps.product_domain):
        raise ProvisionError(f"{host} isn't under {ps.product_domain or 'the product domain'}: "
                             f"add it in cPanel.")
    api = CpanelAPI(ps)
    if host in _cpanel_domains(api):
        return f"{host} was in cPanel already."
    sub = host[: -len(ps.product_domain) - 1]
    root = (ps.subdomain_root or "public_html").strip("/")
    api.call("SubDomain", "addsubdomain", domain=sub, rootdomain=ps.product_domain,
             dir=f"{root}/{sub}")
    return f"Created {host} in cPanel."


def _cpanel_domains(api):
    data = api.call("DomainInfo", "list_domains") or {}
    names = [data.get("main_domain") or ""]
    for key in ("sub_domains", "addon_domains", "parked_domains"):
        names += data.get(key) or []
    return {n.lower() for n in names if n}


def first_backup(church):
    from console.church_actions import _final_backup
    path = _final_backup(church)
    return f"Saved {os.path.basename(path)}. The nightly backup takes over from here."


def send_email(church):
    from console import provision
    if signed_in(church):
        return "Not needed: the treasurer has signed in already."
    return f"Sent to {provision.resend_setup(church)}."


def signed_in(church):
    """The name of a treasurer who has signed in, or ""."""
    from django.contrib.auth.models import User
    from core.roles import TREASURER
    from tenants import context
    try:
        with context.use(church):
            u = User.objects.filter(groups__name=TREASURER, last_login__isnull=False).first()
            return (u.get_full_name() or u.username) if u else ""
    except Exception:  # noqa: BLE001 - shown as not yet
        logger.exception("Could not read the users of %s", church.code)
        return ""


def send_now(step, church):
    """Email the treasurer now, whether or not the address opens yet."""
    from console.models import SetupStep
    from console.provision import resend_setup
    if signed_in(church):
        raise ProvisionError("The treasurer has signed in already.")
    if step.state == SetupStep.RUNNING or not _claim(step):
        raise ProvisionError("Another operator or worker is already sending this invitation.")
    try:
        address = resend_setup(church)
    except ProvisionError as exc:
        _set(step, SetupStep.FAILED, str(exc))
        return None
    _set(step, SetupStep.DONE, f"Sent to {address}.")
    return address


def collect(job):
    """Read the server helper's answer, if it has given one."""
    from console.models import SetupStep
    step = job.steps.using("control").filter(key=SetupStep.WEB).first()
    if step is not None and job.church is not None:
        _advance_web(step, job)


def app_port():
    """The port this copy of the app listens on, for the command to run on
    the server. "" when it can't be told."""
    bind = os.environ.get("GUNICORN_BIND", "")
    port = bind.rpartition(":")[2]
    return port if port.isdigit() else ""


def same_server_command(ps):
    """The one command that prepares this server for new churches."""
    return (f"sudo bash deploy/setup_same_server.sh {ps.product_domain or '<domain>'} "
            f"{ps.cpanel_user or '<cpanel user>'} {app_port() or '<port>'}")


def retry(step):
    """Put a failed step back in the line."""
    from console.models import SetupStep
    if step.state == SetupStep.FAILED:
        _set(step, SetupStep.WAITING)


def tick(now=None):
    """For run_jobs: carry on with churches that aren't finished. A new one is
    looked at on every run, and after two hours, twice an hour."""
    from console.models import ProvisionJob, SetupStep
    now = now or timezone.now()
    from django.db.models import Exists, OuterRef
    steps = SetupStep.objects.using("control").filter(job_id=OuterRef("pk"))
    jobs = ProvisionJob.objects.using("control").select_related("church").filter(
        status=ProvisionJob.DONE, finished_at__gt=now - dt.timedelta(days=WATCH_DAYS)
    ).filter(~Exists(steps.filter(key=SetupStep.LOGIN)) | Exists(steps.filter(
        state__in=(SetupStep.WAITING, SetupStep.TODO, SetupStep.RUNNING))))
    n = 0
    for job in jobs:
        settled = now - job.finished_at > dt.timedelta(hours=2)
        if settled and timezone.localtime(now).minute % 30 >= 5:
            continue
        try:
            advance(job)
            n += 1
        except Exception:  # noqa: BLE001 - the other churches still go on
            logger.exception("Set-up of %s could not carry on", job.code)
    return n


def unfinished():
    """Churches that are built but not open yet, for the Overview."""
    from console.models import ProvisionJob, SetupStep
    from tenants.models import Church
    return list(ProvisionJob.objects.using("control").filter(
        status=ProvisionJob.DONE, church__status=Church.ACTIVE).filter(
        steps__in=SetupStep.objects.using("control").exclude(state=SetupStep.DONE)
        .exclude(key=SetupStep.LOGIN)).distinct().order_by("created_at"))


# ---------------------------------------------------------------- what is automatic

def readiness(ps):
    """What the wizard does by itself and what is left to a person:
    dict(key, title, auto, detail)."""
    from django.http.request import validate_host
    out = []

    def add(key, title, auto, yes, no):
        out.append({"key": key, "title": title, "auto": bool(auto),
                    "detail": yes if auto else no})

    add("database", "Database", ps.provision_backend != ps.BACKEND_MANUAL,
        "Created for you, for this church only.",
        "You create it in cPanel. Add a cPanel API token to have it done for you.")
    every = wildcard_dns(ps)
    add("dns", "DNS record", every or dns_ready(ps),
        "One record covers every church." if every else "Added in Cloudflare.",
        "You add it in Cloudflare. One record named * covers every church from then on.")
    add("web", "Subdomain and web server", helper_alive(), "Done by the server helper.",
        "You run one command on the server. Install the server helper to have it done for you.")
    domain = ps.product_domain
    if domain:
        add("hosts", "Addresses the app accepts",
            validate_host(f"new-church.{domain}", settings.ALLOWED_HOSTS),
            f"Every address under {domain}.",
            f"New addresses are refused. Add .{domain} (with the dot) to DJANGO_ALLOWED_HOSTS "
            f"in .env and restart the app, once.")
    fresh = ps.last_jobs_run and timezone.now() - ps.last_jobs_run < dt.timedelta(minutes=15)
    add("jobs", "Scheduled jobs", fresh, "Running. They follow the set-up and email the "
        "treasurer once the address opens.",
        "Not running, so nothing carries on by itself. Check the run_jobs cron line.")
    add("email", "Email", mail_available(), "Set up.",
        "No mail server in .env, so the treasurer's link can't be emailed. You can copy it "
        "from the set-up page instead.")
    return out


def test_connections(ps):
    """Try cPanel and Cloudflare with what is saved. (title, ok, words) each;
    nothing is changed on either. On this server, an empty database is created
    and removed again."""
    out = []

    def attempt(title, fn):
        try:
            out.append((title, True, fn()))
        except ProvisionError as exc:
            out.append((title, False, str(exc)))

    def cpanel():
        domains = _cpanel_domains(CpanelAPI(ps))
        if ps.product_domain and ps.product_domain.lower() not in domains:
            raise ProvisionError(f"It answers, but {ps.product_domain} isn't on this account.")
        return f"It answers, with {len(domains)} domain(s)."

    def cloudflare():
        if not ps.product_domain:
            raise ProvisionError("Set the product domain first.")
        if not ps.server_ip:
            raise ProvisionError("Give the server's IP address too.")
        _, zone = Cloudflare(ps).zone(ps.product_domain)
        return f"It answers, and can see {zone}."

    def server():
        from console import provision
        name = provision.create_server_database(ps, "connection_test")
        provision.drop_server_database(ps, name)
        return f"Treasury can create databases named {ps.db_prefix}…"

    if ps.provision_backend == ps.BACKEND_SERVER:
        attempt("Databases on this server", server)
    if ps.cpanel_token:
        attempt("cPanel", cpanel)
    if ps.cloudflare_token:
        attempt("Cloudflare", cloudflare)
    out.append(("Server helper", helper_alive(),
                "It ran in the last few minutes." if helper_alive() else
                "It isn't installed, or it has stopped."))
    return out


def clean_ip(text):
    """An IPv4 address, or "" for none. Raises ValueError otherwise."""
    text = (text or "").strip()
    return str(ipaddress.IPv4Address(text)) if text else ""
