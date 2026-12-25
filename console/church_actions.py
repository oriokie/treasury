"""The changes staff make from a church's console page. Each handler takes
(request, church), returns a message (or a response), and raises ActionError
with a message for staff. Licence changes go through tenants.licensing, so
each is in the licence history with its reason; all are in the audit log."""
import datetime as dt
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator, validate_email
from django.db import IntegrityError, transaction
from django.shortcuts import redirect
from django.utils import timezone

from console import inputs
from console.auth import audit


class ActionError(Exception):
    pass


HANDLERS = {}


def handler(name, owner_only=False):
    def wrap(fn):
        fn.owner_only = owner_only
        HANDLERS[name] = fn
        return fn
    return wrap


def _reason(request, required=True):
    reason = (request.POST.get("reason") or "").strip()
    if required and not reason:
        raise ActionError("Give a reason: it goes into the history.")
    return reason


def _licence(church):
    from tenants import licensing
    return licensing.ensure_licence(church)


def _date(text, label):
    try:
        return dt.date.fromisoformat((text or "").strip())
    except ValueError as exc:
        raise ActionError(f"Give {label} as a date.") from exc


def _price(request):
    text = request.POST.get("price", "").strip()
    return inputs.amount(text) if text else None


def _int_or_none(text, label):
    if not (text or "").strip():
        return None
    return inputs.count(text, label.capitalize(), maximum=32767 if "days" in label else 2147483647)


def _active_plan(request):
    from tenants.models import Plan
    pk = request.POST.get("plan")
    if pk and pk.isascii() and pk.isdigit() and len(pk) <= 18:
        plan = Plan.objects.using("control").filter(pk=pk, active=True).first()
        if plan:
            return plan
    raise ActionError("Choose a plan currently offered to churches.")


def _domain(host):
    from tenants.models import normalise_host
    host = normalise_host(host)
    try:
        DomainNameValidator()(host)
    except ValidationError as exc:
        raise ActionError("Give a full address, such as kws.example.org.") from exc
    if host in {normalise_host(h) for h in settings.TREASURY_PLATFORM_HOSTS}:
        raise ActionError("That address belongs to the platform.")
    return host


def _by(request):
    return request.staff.username


def _done(fn):
    from tenants import licensing, lookup
    licensing.clear()
    lookup.clear()
    return fn


# ---------------------------------------------------------------- details

@handler("contact")
def contact(request, church):
    from billing.models import ChurchBilling
    name = request.POST.get("name", church.name).strip()
    if not name or len(name) > 200:
        raise ActionError("Enter a church name of up to 200 characters. Nothing was saved.")
    b = ChurchBilling.for_church(church)
    for field in ("contact_name", "email", "phone", "address", "kra_pin"):
        if field in request.POST:
            setattr(b, field, request.POST.get(field, "").strip())
    b.email = ",".join(e.strip() for e in b.email.replace(";", ",").split(",") if e.strip())
    try:
        for email in b.email.split(","):
            if email:
                validate_email(email)
        b.full_clean(validate_unique=False, exclude=["church"])
    except ValidationError as exc:
        raise ActionError(" ".join(exc.messages)) from exc
    b.save(using="control")
    if name != church.name:
        church.name = name
        church.save(using="control", update_fields=["name"])
    audit(request, "church.contact", church, "Billing contact updated.")
    return "Saved."


@handler("domain_add")
def domain_add(request, church):
    from tenants.models import ChurchDomain
    host = _domain(request.POST.get("host", ""))
    if ChurchDomain.objects.using("control").filter(host=host).exists():
        raise ActionError("That address is in use.")
    primary = request.POST.get("primary") == "1"
    if primary:
        church.domains.using("control").update(is_primary=False)
    try:
        ChurchDomain(church=church, host=host, is_primary=primary
                     or not church.domains.using("control").exists()).save(using="control")
    except IntegrityError as exc:
        raise ActionError("That address is in use.") from exc
    audit(request, "church.domain_add", church, host)
    _done(None)
    return f"Added {host}. It needs its subdomain and Apache include on the server."


@handler("domain_remove")
def domain_remove(request, church):
    host = request.POST.get("host", "")
    d = church.domains.using("control").filter(host=host).first()
    if d is None:
        raise ActionError("No such address.")
    if church.domains.using("control").count() == 1:
        raise ActionError("A church needs at least one address.")
    d.delete()
    if not church.domains.using("control").filter(is_primary=True).exists():
        church.domains.using("control").filter().order_by("host").update(is_primary=False)
        first = church.domains.using("control").order_by("host").first()
        first.is_primary = True
        first.save(using="control")
    audit(request, "church.domain_remove", church, host)
    _done(None)
    return f"Removed {host}."


# ---------------------------------------------------------------- licence

def _send_after_commit(invoice):
    """An audit failure must never leave a church with a cancelled invoice in its inbox."""
    if invoice is not None:
        from billing.services import invoices
        transaction.on_commit(lambda: invoices.send_issued(invoice), using="control", robust=True)


@handler("plan")
def plan(request, church):
    from tenants import licensing
    p = _active_plan(request)
    term = request.POST.get("term") or None
    if term not in (None, "monthly", "annual"):
        raise ActionError("Choose a monthly or annual term.")
    price = _price(request)
    licensing.change_plan(_licence(church), p, by=_by(request), reason=_reason(request),
                          term=term, price=price)
    _done(None)
    msg = f"Moved to {p.name}."
    if request.POST.get("invoice") == "1":
        from billing.services import invoices
        lic = _licence(church)
        inv = invoices.open_renewal(lic)
        if inv is None:
            inv = invoices.raise_renewal(lic, by=_by(request), send=False)
            _send_after_commit(inv)
        msg += f" Invoice {inv.number} raised." if inv else " Nothing to invoice."
    return msg


@handler("modules")
def modules(request, church):
    from tenants import licensing
    from core.modules import BY_KEY
    add = [k for k in request.POST.getlist("add") if k in BY_KEY]
    remove = [k for k in request.POST.getlist("remove") if k in BY_KEY]
    if not add and not remove:
        raise ActionError("Choose modules to add or remove.")
    lic = _licence(church)
    new = [k for k in add if k not in (lic.modules or ())]
    licensing.set_modules(lic, add=add, remove=remove, by=_by(request), reason=_reason(request),
                          at_renewal=request.POST.get("when") == "renewal")
    _done(None)
    msg = "Modules changed."
    if new and request.POST.get("invoice") == "1":
        from billing.services import invoices
        inv = invoices.raise_change(lic, modules=new, by=_by(request), reason=_reason(request),
                                    send=False)
        _send_after_commit(inv)
        msg += f" Invoice {inv.number} raised for the rest of the term." if inv \
            else " Nothing to invoice (no price, or no end date)."
    return msg


@handler("limits")
def limits(request, church):
    from tenants import licensing
    fields = {
        "staff_user_limit": _int_or_none(request.POST.get("staff_user_limit"), "the user limit"),
        "member_limit": _int_or_none(request.POST.get("member_limit"), "the member limit"),
        "includes_training": request.POST.get("includes_training") == "1",
        "grace_days": _int_or_none(request.POST.get("grace_days"), "the grace days"),
        "readonly_until_day": _int_or_none(request.POST.get("readonly_until_day"),
                                           "the read-only days"),
    }
    price = _price(request)
    if price is not None:
        fields["price"] = price
    lic = _licence(church)
    if fields["grace_days"] is not None and fields["readonly_until_day"] is not None \
            and fields["grace_days"] > fields["readonly_until_day"]:
        raise ActionError("The read-only cutoff must be on or after the last grace day.")
    # taken before the update changes them
    extra_before = (lic.staff_user_limit or 0)
    had_training = bool(lic.includes_training)
    licensing.update(lic, by=_by(request), reason=_reason(request), **fields)
    _done(None)
    msg = "Licence updated."
    extra = (fields["staff_user_limit"] or 0) - extra_before
    training_added = fields["includes_training"] and not had_training
    if request.POST.get("invoice") == "1" and (extra > 0 or training_added):
        from billing.services import invoices
        inv = invoices.raise_change(lic, staff=max(extra, 0), by=_by(request),
                                    training=training_added,
                                    reason=_reason(request), send=False)
        _send_after_commit(inv)
        if inv:
            msg += f" Invoice {inv.number} raised for the rest of the term."
    return msg


@handler("extend")
def extend(request, church):
    from tenants import licensing
    until = _date(request.POST.get("until"), "the new date")
    if until <= timezone.localdate():
        raise ActionError("Extend to a date in the future.")
    lic = _licence(church)
    end = licensing.info_from_licence(lic).end
    if end is None:
        raise ActionError("This licence has no end date to extend.")
    if until <= end:
        raise ActionError(f"Choose a date after the current end date of {end:%-d %b %Y}.")
    licensing.extend(lic, until, by=_by(request), reason=_reason(request))
    _done(None)
    return f"Extended to {until:%-d %b %Y}."


@handler("renew")
def renew(request, church):
    """A renewal without an invoice (paid some other way, or a gift)."""
    from tenants import licensing
    term = request.POST.get("term") or None
    licensing.renew(_licence(church), by=_by(request), reason=_reason(request), term=term)
    _done(None)
    lic = _licence(church)
    return f"Renewed to {lic.ends_on:%-d %b %Y}."


@handler("trial")
def trial(request, church):
    from tenants import licensing
    p = _active_plan(request)
    licensing.start_trial(church, p, by=_by(request), reason=_reason(request))
    _done(None)
    return f"Trial of {p.name} started."


@handler("unlimited", owner_only=True)
def unlimited(request, church):
    from tenants import licensing
    licensing.make_unlimited(_licence(church), by=_by(request), reason=_reason(request))
    _done(None)
    return "Every module, no end date."


# ---------------------------------------------------------------- billing

@handler("invoice_renewal")
def invoice_renewal(request, church):
    from billing.services import invoices
    send = request.POST.get("send") == "1"
    lic = _licence(church)
    existing = invoices.open_renewal(lic)
    if existing:
        raise ActionError(f"Renewal invoice {existing.number} already exists. "
                          "Open it from Billing to email it.")
    inv = invoices.raise_renewal(lic, by=_by(request), send=send)
    if inv is None:
        raise ActionError("Nothing to invoice: no end date, or the total is 0.")
    audit(request, "billing.invoice_renewal", church, inv.number or "")
    if send and not inv.sent_at:
        from console.views import done
        return done(f"/console/billing/invoices/{inv.pk}/",
                    f"Issued {inv.number}. Email was not sent. Check the billing contact and mail settings.",
                    "error")
    return f"Renewal invoice {inv.number}."


@handler("pause")
def pause(request, church):
    from billing.models import ChurchBilling
    until = _date(request.POST.get("until"), "the date")
    if until < timezone.localdate():
        raise ActionError("Choose today or a later date to pause reminders.")
    b = ChurchBilling.for_church(church)
    b.reminders_paused_until = until
    b.pause_reason = _reason(request)
    b.save(using="control")
    audit(request, "billing.pause", church, f"Until {until}: {b.pause_reason}")
    return f"Reminders paused until {until:%-d %b %Y}."


@handler("resume")
def resume(request, church):
    from billing.models import ChurchBilling
    b = ChurchBilling.for_church(church)
    b.reminders_paused_until = None
    b.pause_reason = ""
    b.save(using="control")
    audit(request, "billing.resume", church)
    return "Reminders back on."


# ---------------------------------------------------------------- support

@handler("support")
def support_start(request, church):
    from console import support
    try:
        session, url = support.start(request.staff, church, request.POST.get("mode", "view"),
                                      request.POST.get("reason", ""))
    except support.SupportError as exc:
        raise ActionError(str(exc)) from exc
    # opened from a case: the visit shows in its conversation
    case_id = request.POST.get("case", "")
    if case_id.isdecimal():
        from console import cases
        from console.models import SupportCase
        case = SupportCase.objects.using("control").filter(pk=int(case_id),
                                                           church=church).first()
        if case is not None:
            cases.event(case, request.staff, "Opened your church, "
                        + session.get_mode_display().lower() + ".")
    return redirect(url)


@handler("support_end")
def support_end(request, church):
    from console import support
    from console.models import SupportSession
    s = SupportSession.objects.using("control").filter(
        pk=request.POST.get("session"), church=church).first()
    if s is None:
        raise ActionError("No such session.")
    support.end(s, request.staff.username)
    return "Session ended. The support browser is signed out on its next page."


# ---------------------------------------------------------------- operations

@handler("usage")
def usage(request, church):
    from console import ops
    u = ops.measure(church)
    if not u.reachable:
        raise ActionError("Could not refresh usage. Check the church on Health.")
    if u.pending_migrations:
        raise ActionError("Update this church on Releases before refreshing usage.")
    return "Figures refreshed."


@handler("migrate")
def migrate(request, church):
    from console import ops
    if church.status == church.ARCHIVED:
        raise ActionError("Archived churches cannot be updated.")
    run = ops.migrate_church(church, by=_by(request))
    if not run.ok:
        raise ActionError("The update failed again: see Releases for the output. The "
                          "church stays read-only.")
    return f"Updated ({run.applied} migration(s)). The update hold is cleared."


@handler("resend_setup")
def resend_setup(request, church):
    from console import provision
    try:
        email = provision.resend_setup(church)
    except provision.ProvisionError as exc:
        raise ActionError(str(exc)) from exc
    audit(request, "church.setup_resent", church, email)
    return f"Setup email sent to {email}."


@handler("platform_email")
def platform_email(request, church):
    """Whether the church's emails go through Treasury's own email until it
    sets up its own."""
    on = request.POST.get("on") == "1"
    if church.platform_email != on:
        church.platform_email = on
        church.save(using="control", update_fields=["platform_email"])
        _done(None)
        audit(request, "church.platform_email", church, "on" if on else "off")
    return ("Its emails go through Treasury's email until it sets up its own." if on else
            "It sends email only through its own settings now.")


@handler("suspend")
def suspend(request, church):
    from tenants.models import Church
    if church.status != Church.ACTIVE:
        raise ActionError("The church is not active.")
    reason = _reason(request)
    church.status = Church.SUSPENDED
    church.save(using="control", update_fields=["status"])
    audit(request, "church.suspended", church, reason)
    _done(None)
    return "Closed: the church's address now says the account is not active."


def unfinished_setup(church):
    from console.models import ProvisionJob
    return (ProvisionJob.objects.using("control").filter(church=church)
            .exclude(status=ProvisionJob.DONE).order_by("-pk").first())


@handler("reactivate")
def reactivate(request, church):
    from tenants.models import Church
    if church.status == Church.ACTIVE:
        raise ActionError("The church is active already.")
    if church.db_name.startswith("erased:"):
        raise ActionError("This church's data was deleted.")
    # A suspended copy may have stopped between loading and anonymising
    # the data. Only a successful reset can establish that it is ready.
    if church.is_training:
        raise ActionError("Use Training copy to reset the copy before opening it.")
    if unfinished_setup(church):
        raise ActionError("Finish the church's setup before opening it.")
    reason = _reason(request)
    church.status = Church.ACTIVE
    church.save(using="control", update_fields=["status"])
    audit(request, "church.reactivated", church, reason)
    _done(None)
    return "The church is open again."


def _final_backup(church):
    """Take the church's last backup and make sure it was written: backup_db
    reports a failed dump on stderr and returns normally (so a church's
    nightly cron is not broken by it), so its output is checked here."""
    import io
    import os
    from django.core.management import call_command
    from tenants import context
    out, err = io.StringIO(), io.StringIO()
    try:
        with context.use(church):
            call_command("backup_db", stdout=out, stderr=err)
    except Exception as exc:  # noqa: BLE001
        raise ActionError(f"The last backup failed, so nothing changed: {exc}") from exc
    import re
    written = ""
    for line in re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue()).splitlines():
        if line.startswith("Wrote "):
            written = line[len("Wrote "):].rsplit(" (", 1)[0]
    if not written or not os.path.isfile(written) or os.path.getsize(written) == 0:
        problem = err.getvalue().strip() or "no backup file was written"
        raise ActionError(f"The last backup failed, so nothing changed: {problem}")
    return written


@handler("archive")
def archive(request, church):
    """A church that left or lapsed: a last backup, then closed for good.
    Its data stays until it is deleted."""
    from tenants import context
    from tenants.models import Church
    reason = _reason(request)
    if church.status != Church.ARCHIVED and not church.is_training:
        if context.database_missing(church):
            raise ActionError("The church database is missing. Restore it before archiving.")
        _final_backup(church)
    church.status = Church.ARCHIVED
    church.save(using="control", update_fields=["status"])
    audit(request, "church.archived", church, reason)
    _done(None)
    if church.is_training:
        return "Training copy archived. No final backup was taken."
    return "Archived after a last backup. Its data stays until you delete it."


@handler("erase", owner_only=True)
def erase(request, church):
    """Delete an archived church's database (a church that asked to leave).
    Its support cases go too. Its invoices and history stay in the control
    database."""
    from console import provision
    from console.models import PlatformSettings
    from tenants.models import Church
    if church.status != Church.ARCHIVED:
        raise ActionError("Archive the church first.")
    if request.POST.get("confirm", "").strip() != church.code:
        raise ActionError(f"Type the church's code ({church.code}) to confirm.")
    reason = _reason(request)
    try:
        provision.drop_database(PlatformSettings.get(), church)
    except provision.ProvisionError as exc:
        raise ActionError(str(exc)) from exc
    church.db_name = f"erased:{church.db_name}"[:200]
    church.db_password = ""
    church.save(using="control", update_fields=["db_name", "db_password"])
    church.domains.using("control").all().delete()
    # its cases quote its records and carry its screenshots, so they go too
    from console.models import SupportCase
    SupportCase.objects.using("control").filter(church=church).delete()
    audit(request, "church.erased", church, reason)
    _done(None)
    return "The church's database is deleted. Invoices and history are kept."


# ---------------------------------------------------------------- training

@handler("training_create")
def training_create(request, church):
    from django.core.management import call_command
    from console import provision
    from console.models import PlatformSettings
    from tenants import context, licensing, lookup, training
    from tenants.models import Church, ChurchDomain
    if church.is_training:
        raise ActionError("A training copy can't have its own training copy.")
    if not licensing.for_church(church).includes_training \
            and request.POST.get("not_in_licence") != "1":
        raise ActionError("The licence doesn't include a training copy. Add it to the "
                          "licence, or tick 'not in the licence'.")
    code = f"training-{church.code}"[:30]
    if Church.objects.using("control").filter(code=code).exists():
        raise ActionError("This church has a training copy already.")
    ps = PlatformSettings.get()
    host = _domain((request.POST.get("host") or "").strip() or ps.host_for(code))
    if not host or ChurchDomain.objects.using("control").filter(host=host).exists():
        raise ActionError("Give a free address for the training copy.")

    class Spec:
        pass
    spec = Spec()
    spec.code = code
    spec.db_name = request.POST.get("db_name", "").strip()
    spec.db_user = request.POST.get("db_user", "").strip()
    spec.db_password = request.POST.get("db_password", "")
    try:
        db = provision.create_database(ps, spec, lambda m: None)
    except provision.ProvisionError as exc:
        raise ActionError(str(exc)) from exc
    copy = Church(code=code, name=f"{church.name[:189]} (training)", is_training=True,
                  status=Church.SUSPENDED, parent=church, db_name=db["name"],
                  db_user=db["user"], db_password=db["password"], db_host=db["host"] or "")
    if training.shares_database(copy, church):
        raise ActionError("The training copy needs a database of its own.")
    copy.save(using="control")
    ChurchDomain(church=copy, host=host, is_primary=True).save(using="control")
    lookup.clear()
    try:
        with context.use(copy):
            from console import schema_template
            schema_template.load_into_current()
            call_command("migrate", interactive=False, verbosity=0)
        training.reset(copy)
    except Exception as exc:  # noqa: BLE001
        audit(request, "training.create_failed", church, type(exc).__name__)
        raise ActionError("The copy was registered but filling it failed. "
                          "Check its database and reset it from the training page.") from exc
    audit(request, "training.created", church, host)
    return f"Training copy ready at {host}."


@handler("training_reset")
def training_reset(request, church):
    from tenants import training
    if not church.is_training:
        raise ActionError("This is not a training copy.")
    try:
        counts = training.reset(church)
    except Exception as exc:
        audit(request, "training.reset_failed", church, type(exc).__name__)
        raise ActionError("Reset failed. Check the source and training databases before retrying.") from exc
    audit(request, "training.reset", church, f"{sum(counts.values())} rows scrambled.")
    return "Reset from the real church and scrambled."


def reset_failed_job(job, staff):
    """Before a retry: remove what the failed attempt registered. Only a
    church that was never opened (still closed, no licence payments) goes."""
    from django.db import transaction
    with transaction.atomic(using="control"):
        _reset_failed_job(job, staff)


def _reset_failed_job(job, staff):
    from console.models import ProvisionJob
    from tenants import lookup
    from tenants.models import Church
    job.refresh_from_db(from_queryset=ProvisionJob.objects.using("control").select_for_update())
    if job.status != ProvisionJob.FAILED:
        raise ActionError("Only a failed set-up can be retried.")
    # A code can have been claimed by a different job. It never establishes
    # ownership of an existing church or permission to discard its books.
    churches = Church.objects.using("control").select_for_update()
    if not job.church_id and churches.filter(code=job.code).exists():
        raise ActionError("Another church uses this code. Its data was left untouched.")
    church = churches.get(pk=job.church_id) if job.church_id else None
    if church is not None:
        if (church.status != Church.SUSPENDED or church.code != job.code
                or church.invoices.using("control").exists()):
            raise ActionError("The church from the failed attempt is in use: fix it by hand.")
        from console import provision
        from console.models import PlatformSettings
        ps = PlatformSettings.get()
        if ps.provision_backend != ps.BACKEND_MANUAL:
            # a database the platform made: made again on the retry
            try:
                provision.drop_database(ps, church)
            except (provision.ProvisionError, OSError) as exc:
                raise ActionError(f"Could not clear the failed setup. {exc}") from exc
        church.delete(using="control")
        lookup.clear()
        job.steps.using("control").all().delete()
    else:
        # nothing registered, but a database may be left from an attempt that
        # stopped after making it
        from console import provision
        from console.models import PlatformSettings
        ps = PlatformSettings.get()
        left = provision.leftover_database(ps, job)
        if left and not Church.objects.using("control").filter(
                db_name=left["name"]).exists():
            provision.discard_database(ps, left)
    job.church = None
    job.status = ProvisionJob.PENDING
    job.error = ""
    job.log = ""
    job.started_at = job.finished_at = None
    job.save(using="control")
    audit(staff, "church.provision_retry", None, job.code)


@handler("training_delete", owner_only=True)
def training_delete(request, church):
    """Delete a training copy and its database. The real church is untouched."""
    from console import provision
    from console.models import PlatformSettings
    from tenants import lookup, training
    if not church.is_training or not church.parent_id:
        raise ActionError("Only a training copy can be deleted here.")
    if training.shares_database(church, church.parent):
        raise ActionError("This copy shares its parent's database: fix it by hand.")
    if request.POST.get("confirm", "").strip() != church.code:
        raise ActionError(f"Type {church.code} to confirm.")
    parent = church.parent
    try:
        provision.drop_database(PlatformSettings.get(), church)
    except provision.ProvisionError as exc:
        raise ActionError(f"{exc} Then delete the copy again.") from exc
    audit(request, "training.deleted", parent, church.code)
    church.delete(using="control")
    lookup.clear()
    return redirect(f"/console/churches/{parent.code}/#training")
