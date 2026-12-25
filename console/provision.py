"""Setting up a new church in one go: its database, schema, starter data,
licence, first treasurer and setup email.

The database comes from one of four places (PlatformSettings.provision_backend):

* server: Treasury creates it here, next to its own (deploy/setup_same_server.sh
  gives it the right to, for names with its own prefix only)
* manual: you created it in cPanel and typed its name, user and password
* cpanel: the cPanel API creates the database and its own user
* sqlite: a file in a folder (testing only)

Each step is written to the job's log, so a failure says how far it got.
"""
import datetime as dt
import json
import logging
import re
import secrets
import string
import time
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


class ProvisionError(Exception):
    pass


# ---------------------------------------------------------------- databases

def _password(n=24):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


class CpanelAPI:
    """The few cPanel UAPI calls provisioning needs, with an API token
    (cPanel, Security, Manage API Tokens)."""

    def __init__(self, ps):
        if not (ps.cpanel_host and ps.cpanel_user and ps.cpanel_token):
            raise ProvisionError("Set the cPanel host, user and API token first.")
        host = ps.cpanel_host.strip().rstrip("/")
        if "://" not in host:
            host = f"https://{host}"
        if host.count(":") < 2:
            host = f"{host}:2083"
        self.base = host
        self.auth = f"cpanel {ps.cpanel_user}:{ps.cpanel_token}"

    def call(self, module, function, **params):
        url = f"{self.base}/execute/{module}/{function}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": self.auth})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed host
                data = json.loads(resp.read().decode() or "{}")
        except Exception as exc:  # noqa: BLE001
            raise ProvisionError(f"cPanel {module}::{function} failed: {exc}") from exc
        if not data.get("status"):
            errors = "; ".join(data.get("errors") or []) or "no reason given"
            raise ProvisionError(f"cPanel {module}::{function}: {errors}")
        return data.get("data")


def _server_sql(sql):
    """Run a CREATE or DROP DATABASE with the app's own database user."""
    from django.db import connection
    from tenants import context
    if connection.vendor != "mysql":
        raise ProvisionError("Creating databases on this server needs MySQL or MariaDB.")
    with context.home_database():
        try:
            with connection.cursor() as cur:
                cur.execute(sql)
        except Exception as exc:  # noqa: BLE001 - said in plain words
            text = str(exc)
            if "1044" in text or "1045" in text:
                text = ("Treasury may not create databases here yet. Run "
                        "deploy/setup_same_server.sh once on the server.")
            elif "1007" in text:
                text = "A database with that name exists already. It was left alone."
            raise ProvisionError(text) from exc
        finally:
            connection.close()


def _server_name(ps, name):
    """``name`` if it is one Treasury may create and delete here: under its
    own prefix, so never the live site's or another program's."""
    prefix = ps.db_prefix or ""
    if len(prefix) < 4 or not name.startswith(prefix) \
            or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name) or name == prefix:
        raise ProvisionError(f"{name} isn't under this server's prefix for churches. Run "
                             f"deploy/setup_same_server.sh once on the server.")
    return name


def create_server_database(ps, code):
    name = _server_name(ps, f"{ps.db_prefix}{code.replace('-', '_')}")
    _server_sql(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
    return name


def drop_server_database(ps, name):
    _server_sql(f"DROP DATABASE `{_server_name(ps, name)}`")


def _cpanel_names(ps, code):
    prefix = ps.db_prefix or ""
    name = f"{prefix}{code.replace('-', '_')}"
    # MySQL user names in cPanel are limited (47 with the prefix on recent versions)
    return name[:64], name[:47]


def create_database(ps, job, log):
    """Settings for the new church's database: dict(name, user, password, host)."""
    backend = ps.provision_backend
    if backend == ps.BACKEND_SERVER:
        name = create_server_database(ps, job.code)
        log(f"Created the database {name} on this server.")
        return {"name": name, "user": "", "password": "", "host": ""}
    if backend == ps.BACKEND_MANUAL:
        if not job.db_name:
            raise ProvisionError("Give the name of the database you created in cPanel.")
        from console.models import ProvisionJob
        from console.onboarding import check_database
        # Training copies use a plain spec. Only a job that found this database
        # empty on its first attempt may continue with partially created tables.
        retry = isinstance(job, ProvisionJob) and job.db_checked
        check_database(ps, job.db_name, job.db_user, job.db_password, retry=retry)
        if isinstance(job, ProvisionJob) and not retry:
            job.db_checked = True
            job.save(using="control", update_fields=["db_checked"])
        log(f"Using the database {job.db_name} created by hand.")
        return {"name": job.db_name, "user": job.db_user, "password": job.db_password,
                "host": ps.db_host if job.db_user else ""}
    if backend == ps.BACKEND_SQLITE:
        import os
        folder = ps.sqlite_dir or "."
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{job.code}.sqlite3")
        if os.path.exists(path):
            raise ProvisionError(f"{path} already exists.")
        log(f"SQLite file {path}.")
        return {"name": path, "user": "", "password": "", "host": ""}
    if backend == ps.BACKEND_CPANEL:
        api = CpanelAPI(ps)
        db, user = _cpanel_names(ps, job.code)
        password = _password()
        made = {"name": "", "user": ""}
        try:
            api.call("Mysql", "create_database", name=db)
            made["name"] = db
            log(f"cPanel: created the database {db}.")
            api.call("Mysql", "create_user", name=user, password=password)
            made["user"] = user
            log(f"cPanel: created the database user {user}.")
            api.call("Mysql", "set_privileges_on_database", user=user, database=db,
                     privileges="ALL PRIVILEGES")
            log("cPanel: gave the user its database (and no other).")
        except ProvisionError:
            # leave nothing behind, so Try again starts from a clean slate
            discard_database(ps, made, log)
            raise
        return {"name": db, "user": user, "password": password, "host": ps.db_host}
    raise ProvisionError(f"Unknown provisioning backend {backend!r}.")


def discard_database(ps, db, log=lambda m: None):
    """Remove a database (and user) that a failed set-up made before the
    church was registered. Best effort: what can't be removed is logged."""
    if ps.provision_backend == ps.BACKEND_SQLITE:
        import os
        if db.get("name") and os.path.exists(db["name"]):
            os.remove(db["name"])
            log(f"Removed {db['name']} from the failed attempt.")
        return
    if ps.provision_backend == ps.BACKEND_SERVER:
        try:
            drop_server_database(ps, db["name"])
            log(f"Removed the database {db['name']} from the failed attempt.")
        except ProvisionError as exc:
            log(f"Could not remove the database {db['name']}: {exc}")
        return
    if ps.provision_backend != ps.BACKEND_CPANEL:
        return                          # a database made by hand is yours to keep
    try:
        api = CpanelAPI(ps)
    except ProvisionError as exc:
        log(f"Could not clean up: {exc}")
        return
    for function, key, label in (("delete_user", "user", "user"),
                                 ("delete_database", "name", "database")):
        if not db.get(key):
            continue
        try:
            api.call("Mysql", function, name=db[key])
            log(f"cPanel: removed the {label} {db[key]} from the failed attempt.")
        except ProvisionError as exc:
            log(f"cPanel: could not remove the {label} {db[key]}: {exc}")


def leftover_database(ps, job):
    """What a failed set-up made, by its own log, and never registered (the
    process stopped before it could clean up), for Try again to remove. Only
    what this job's log says it created: never a database that was there
    before."""
    text = job.log or ""
    if ps.provision_backend == ps.BACKEND_SERVER:
        name = f"{ps.db_prefix}{job.code.replace('-', '_')}"
        if f"Created the database {name} on this server." in text \
                and f"Removed the database {name}" not in text:
            return {"name": name, "user": ""}
        return None
    if ps.provision_backend == ps.BACKEND_CPANEL:
        name, user = _cpanel_names(ps, job.code)
        made = {"name": name if f"cPanel: created the database {name}." in text else "",
                "user": user if f"cPanel: created the database user {user}." in text else ""}
        for key, label in (("name", "database"), ("user", "user")):
            if made[key] and f"removed the {label} {made[key]}" in text:
                made[key] = ""
        return made if (made["name"] or made["user"]) else None
    if ps.provision_backend == ps.BACKEND_SQLITE:
        import os
        path = os.path.join(ps.sqlite_dir or ".", f"{job.code}.sqlite3")
        if f"SQLite file {path}." in text and f"Removed {path}" not in text:
            return {"name": path, "user": ""}
    return None


def drop_database(ps, church, log=lambda m: None):
    """Delete a church's database for good (an archived church that left)."""
    backend = ps.provision_backend
    if church.db_name.endswith(".sqlite3"):
        import os
        if os.path.exists(church.db_name):
            os.remove(church.db_name)
            log(f"Deleted {church.db_name}.")
        return
    if backend == ps.BACKEND_SERVER:
        if not church.db_name.startswith(ps.db_prefix or " "):
            raise ProvisionError("Treasury didn't create this database. Delete it in cPanel "
                                 "yourself, then remove the church.")
        drop_server_database(ps, church.db_name)
        log(f"Deleted the database {church.db_name}.")
        return
    if backend == ps.BACKEND_CPANEL:
        api = CpanelAPI(ps)
        api.call("Mysql", "delete_database", name=church.db_name)
        log(f"cPanel: deleted the database {church.db_name}.")
        if church.db_user:
            api.call("Mysql", "delete_user", name=church.db_user)
            log(f"cPanel: deleted the user {church.db_user}.")
        return
    raise ProvisionError("Delete the database in cPanel yourself, then remove the church.")


# ---------------------------------------------------------------- the job

def claim(job_id):
    """Mark a waiting job as running. Only one caller wins."""
    from console.models import ProvisionJob
    return ProvisionJob.objects.using("control").filter(
        pk=job_id, status=ProvisionJob.PENDING).update(
        status=ProvisionJob.RUNNING, started_at=timezone.now()) == 1


def run(job, by="system"):
    """Set the church up. The job must already be claimed (see claim)."""
    from console.auth import audit
    from console.models import PlatformSettings, ProvisionJob
    from console.seed import first_treasurer, starter_data
    from tenants import context, licensing, lookup
    from tenants.models import Church, ChurchDomain, Licence

    ps = PlatformSettings.get()
    lines = []

    def log(text):
        lines.append(f"{timezone.localtime():%H:%M:%S} {text}")
        job.log = "\n".join(lines)
        job.save(using="control", update_fields=["log"])

    start = time.monotonic()
    church = None
    db = None
    try:
        if Church.objects.using("control").filter(code=job.code).exists():
            raise ProvisionError(f"A church with the code {job.code} already exists.")
        if ChurchDomain.objects.using("control").filter(host=job.host).exists():
            raise ProvisionError(f"The address {job.host} is already in use.")
        if job.licence != "open" and (job.plan is None or not job.plan.active):
            raise ProvisionError("The selected trial plan is unavailable. Review the plan before retrying.")
        db = create_database(ps, job, log)
        pending = Church(code=job.code, name=job.church_name, db_name=db["name"],
                         db_user=db["user"], db_password=db["password"],
                         db_host=db["host"] or "", status=Church.SUSPENDED,
                         platform_email=True)
        pending.full_clean()
        with transaction.atomic(using="control"):
            pending.save(using="control")
            ChurchDomain(church=pending, host=job.host, is_primary=True).save(using="control")
            # Registration and the job's proof of ownership must commit together.
            ProvisionJob.objects.using("control").filter(pk=job.pk).update(church=pending)
        church = pending
        job.church = church
        log(f"Registered {church.code} at {job.host} (closed until it is ready).")

        with context.use(church):
            from console import schema_template
            from console.ops import pending_migrations
            used = schema_template.load_into_current(log)
            waiting = pending_migrations()
            call_command("migrate", interactive=False, verbosity=0)
            log(f"Built the database tables ({waiting} migration(s) run).")
            if waiting or not used:
                schema_template.capture_current(log)
            counts = starter_data(job.church_name, job.field_name, f"https://{job.host}")
            log(f"Added the starter data: {counts['funds']} funds, "
                f"{counts['split_funds']} split offerings, the chart of accounts.")
            user = first_treasurer(job.treasurer_name, job.treasurer_email,
                                   job.treasurer_phone)
            log(f"Created the first treasurer, {user.username}.")

        if job.licence == "open":
            licensing.ensure_licence(church, by=by)
            log("Licence: every module, no end date.")
        else:
            licensing.start_trial(church, job.plan, by=by,
                                  reason=f"New church: trial of {job.plan.name}.")
            log(f"Licence: a trial of {job.plan.name}.")
        _billing_contact(church, job)

        church.status = Church.ACTIVE
        church.save(using="control", update_fields=["status"])
        lookup.clear()
        licensing.clear()
        log("The church is built. The treasurer is emailed once its address opens.")
        job.status = ProvisionJob.DONE
        job.error = ""
        if job.signup_id:
            job.signup.status = job.signup.DONE
            job.signup.church = church
            job.signup.save(using="control", update_fields=["status", "church"])
        audit(by, "church.provisioned", church,
              f"Set up in {time.monotonic() - start:.0f} seconds.")
    except Exception as exc:  # noqa: BLE001 - recorded on the job for staff
        logger.exception("Provisioning %s failed", job.code)
        log(f"Stopped: {exc}")
        job.status = ProvisionJob.FAILED
        job.error = str(exc)[:2000]
        if church is not None and church.pk:
            church.status = Church.SUSPENDED
            church.save(using="control", update_fields=["status"])
        elif db is not None:
            # made but never registered: Try again could not find it to clear
            discard_database(ps, db, log)
        if job.signup_id:
            job.signup.status = job.signup.FAILED
            job.signup.save(using="control", update_fields=["status"])
        detail = str(exc) if church else f"Provisioning {job.code} failed. {exc}"
        audit(by, "church.provision_failed", church, detail[:500])
    job.finished_at = timezone.now()
    job.save(using="control")
    if job.status == ProvisionJob.DONE:
        from console import onboarding
        onboarding.after_setup(job, by=by)
    return job


def _billing_contact(church, job):
    from billing.models import ChurchBilling
    b = ChurchBilling.for_church(church)
    b.contact_name = b.contact_name or job.treasurer_name
    b.email = b.email or job.treasurer_email
    b.phone = b.phone or job.treasurer_phone
    b.save(using="control")


def mail_available():
    """Do not print one-time credentials to stdout or report a discarded send."""
    return settings.EMAIL_BACKEND not in {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.dummy.EmailBackend",
    }


def send_setup_email(church, email, name, username, link):
    if not mail_available():
        return False
    from tenants.letter import Button, Facts, Letter, church_url
    from tenants.models import LicenceSettings
    support = LicenceSettings.get().support_contact
    title = f"Treasury is ready for {church.name}"
    letter = Letter(title, f"Dear {name}", [
        "Choose your password to sign in for the first time. You are the church's treasurer "
        "in Treasury.",
        Facts([("Your username", username), ("Your church's address", church_url(church, ""))]),
        Button("Choose your password", link, "the link works once, for 3 days"),
        "After signing in, open Church setup under Administration. Its steps walk you through "
        "your church's details, bank accounts, funds and colleagues."],
        footer=f"Questions? {support}" if support else "")
    try:
        return bool(letter.send(title, [email]))
    except Exception:  # noqa: BLE001
        logger.exception("Setup email to %s failed", email)
        return False


def fresh_link(church):
    """(name, email, username, link) for the church's treasurer who hasn't
    signed in yet. The link lets them choose their password, once."""
    from django.contrib.auth.models import User
    from console.models import ProvisionJob
    from console.seed import setup_link
    from tenants import context
    from core.roles import TREASURER
    if not church.is_active:
        raise ProvisionError("This church is not active.")
    host = church.domains.using("control").order_by("-is_primary").first()
    if host is None:
        raise ProvisionError("The church has no address.")
    job = ProvisionJob.objects.using("control").filter(church=church).first()
    with context.use(church):
        # This is the original handoff, never a password reset for a colleague.
        user = (User.objects.filter(groups__name=TREASURER)
                .order_by("date_joined", "pk").first())
        if user is None or user.last_login is not None:
            raise ProvisionError("The first treasurer has signed in already or is no longer "
                                 "available. Use Forgot password on the sign-in page.")
        if (not user.is_active or not user.email or user.has_usable_password()
                or not job or job.treasurer_email.casefold() != user.email.casefold()):
            raise ProvisionError("The original invitation is no longer available. "
                                 "Use Forgot password on the sign-in page.")
        link = setup_link(user, host.host)
        return user.get_full_name() or user.username, user.email, user.username, link


def resend_setup(church):
    """Email the first treasurer a fresh link."""
    name, email, username, link = fresh_link(church)
    if not send_setup_email(church, email, name, username, link):
        raise ProvisionError("The email could not be sent. Check the email settings.")
    return email


def run_pending(limit=3):
    """For run_jobs: set up churches that are waiting (approved signups, or
    jobs whose console request ended early)."""
    from console.models import ProvisionJob
    # a set-up whose worker was stopped part way (a restart): failed, so staff
    # can retry it rather than wait forever
    stale = timezone.now() - dt.timedelta(minutes=20)
    ProvisionJob.objects.using("control").filter(
        status=ProvisionJob.RUNNING, started_at__lt=stale).update(
        status=ProvisionJob.FAILED, finished_at=timezone.now(),
        error="Stopped part way (the app restarted). Press Try again.")
    done = 0
    for job in ProvisionJob.objects.using("control").filter(
            status=ProvisionJob.PENDING).order_by("created_at")[:limit]:
        if claim(job.pk):
            job.refresh_from_db(using="control")
            run(job, by=job.requested_by or "system")
            done += 1
    return done


def start_in_background(job):
    """Start the job now in a thread, so the console page answers at once and
    the church is ready in a minute or two. run_jobs picks it up if the
    thread never starts."""
    import threading

    def go():
        from django.db import connections
        try:
            if claim(job.pk):
                job.refresh_from_db(using="control")
                run(job, by=job.requested_by)
        finally:
            connections.close_all()

    threading.Thread(target=go, name=f"provision-{job.code}", daemon=True).start()
