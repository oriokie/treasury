"""Self-service signup: a church fills in the form, confirms its email, and
staff approve it (or it is set up at once, with auto-approve on). The
church then gets its setup email from provisioning."""
import datetime as dt
import logging

from django.conf import settings
from django.core import signing
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from tenants.letter import Button, Letter, Quote
from tenants.models import LicenceSettings

logger = logging.getLogger(__name__)

SALT = "console.signup"
CONFIRM_DAYS = 3
#: signups from one address in a day
PER_IP_PER_DAY = 5


class SignupError(Exception):
    pass


def _money(plan, value):
    return f"{plan.currency} {value:,.0f}" if value == value.to_integral_value() \
        else f"{plan.currency} {value:,.2f}"


def offers(plans, trial_days):
    """Each plan as the signup page shows it: its price, who it is for, and
    what it adds to the plan before it."""
    from core.modules import OPTIONAL
    out, before = [], None
    for plan in plans:
        mine = set(plan.modules or ())
        builds_on = before if before and before.modules and set(before.modules) < mine else None
        added = mine - set(builds_on.modules) if builds_on else mine
        price, per, other = "", "", ""
        if plan.annual_price > 0:
            price, per = _money(plan, plan.annual_price), "a year"
            if plan.monthly_price > 0:
                other = f"or {_money(plan, plan.monthly_price)} a month"
        elif plan.monthly_price > 0:
            price, per = _money(plan, plan.monthly_price), "a month"
        then = f"{price} {per}" if price else ""
        free = f"Free for {trial_days} days" if trial_days else ""
        out.append({
            "plan": plan, "price": price, "per": per, "other": other,
            "builds_on": builds_on, "adds": [m for m in OPTIONAL if m.key in added],
            "terms": f"{free}, then {then}." if free and then else f"{free or then}."
            if free or then else ""})
        before = plan
    return out


def vat_note():
    """How the prices shown treat VAT, or "" when none is charged."""
    from billing.models import BillingSettings
    # Public page views can arrive together on a new platform. Reading
    # the price note must not create the billing singleton or its token.
    s = BillingSettings.objects.using("control").filter(pk=1).first()
    if not s or not s.vat_enabled or not s.vat_rate:
        return ""
    rate = f"{s.vat_rate.normalize():f}% {s.vat_label or 'VAT'}"
    return f"Prices include {rate}." if s.prices_include_vat else f"{rate} is added to these prices."


def too_many(ip):
    from console.models import Signup
    if not ip:
        return False
    return Signup.objects.using("control").filter(
        ip=ip, created_at__gte=timezone.now() - dt.timedelta(days=1)).count() >= PER_IP_PER_DAY


def confirm_token(signup):
    return signing.dumps({"s": signup.pk, "e": signup.email}, salt=SALT)


def send_confirmation(signup, base_url):
    from console.provision import mail_available
    if not mail_available():
        return False
    link = f"{base_url.rstrip('/')}/signup/confirm/{confirm_token(signup)}/"
    letter = Letter("Confirm your email", f"Dear {signup.contact_name}", [
        f"Thank you for signing {signup.church_name} up for Treasury. Confirm your email "
        f"address, and we set your church up.",
        Button("Confirm my email", link, f"the link works for {CONFIRM_DAYS} days"),
        "If you didn't ask for this, ignore this email."])
    try:
        return bool(letter.send("Confirm your email for Treasury", [signup.email]))
    except Exception:  # noqa: BLE001
        logger.exception("Signup confirmation to %s failed", signup.email)
        return False


def confirm(token):
    """The signup the token confirms, now waiting for staff (or being set up)."""
    from console.models import PlatformSettings, Signup
    try:
        data = signing.loads(token, salt=SALT, max_age=CONFIRM_DAYS * 86400)
    except signing.BadSignature as exc:
        raise SignupError("This link has expired or is not valid. Please sign up again.") from exc
    s = Signup.objects.using("control").filter(pk=data.get("s"), email=data.get("e")).first()
    if s is None:
        raise SignupError("This signup was not found.")
    if s.status != Signup.EMAIL:
        return s
    s.status = Signup.PENDING
    s.email_confirmed_at = timezone.now()
    s.save(using="control", update_fields=["status", "email_confirmed_at"])
    ps = PlatformSettings.get()
    from console.auth import audit
    audit("signup", "signup.confirmed", None, f"{s.church_name} ({s.code}), {s.email}")
    if ps.auto_approve:
        try:
            job = approve(s, None)
            from console import provision
            provision.start_in_background(job)
        except SignupError:
            logger.exception("Auto-approve of signup %s failed", s.pk)
    else:
        _tell_staff(s, ps)
    return s


def _tell_staff(s, ps):
    if not ps.alert_email:
        return
    link = f"{ps.console_url.rstrip('/')}/console/signups/" if ps.console_url else ""
    try:
        send_mail(f"New Treasury signup: {s.church_name}",
                  f"{s.church_name} ({s.code}) asked to join on the "
                  f"{s.plan.name if s.plan_id else 'no'} plan.\n"
                  f"Contact: {s.contact_name}, {s.email}, {s.phone}\n"
                  f"Field: {s.field_name}  Location: {s.location}\n\n{link}\n",
                  getattr(settings, "DEFAULT_FROM_EMAIL", None), [ps.alert_email])
    except Exception:  # noqa: BLE001
        logger.exception("Signup alert failed")


@transaction.atomic(using="control")
def approve(s, staff):
    """Queue the church's setup. Returns the ProvisionJob."""
    from console.auth import audit
    from console.forms import check_code
    from console.models import PlatformSettings, ProvisionJob, Signup
    from django import forms
    # Concurrent approval clicks must see the latest decision, and the job
    # and the approval must either both commit or both roll back.
    s.refresh_from_db(from_queryset=Signup.objects.using("control").select_for_update())
    if s.status not in (Signup.PENDING, Signup.FAILED):
        raise SignupError(f"This signup is {s.get_status_display().lower()}.")
    if s.plan is None or not s.plan.active:
        raise SignupError("The requested trial plan is unavailable. Review the plan first.")
    if s.status == Signup.FAILED:
        failed = s.jobs.using("control").filter(status=ProvisionJob.FAILED).first()
        if failed is not None:
            from console.church_actions import ActionError, reset_failed_job
            try:
                reset_failed_job(failed, staff or "auto-approve")
            except ActionError as exc:
                raise SignupError(str(exc)) from exc
            s.status = Signup.APPROVED
            s.save(using="control", update_fields=["status"])
            return failed
    ps = PlatformSettings.get()
    host = ps.host_for(s.code)
    if not host:
        raise SignupError("Set the product domain in Settings first.")
    if ps.provision_backend == ps.BACKEND_MANUAL:
        raise SignupError("Signups need cPanel to create databases (Settings). With "
                          "databases created by hand, use New church instead.")
    try:
        check_code(s.code, host, exclude_signup=s)
    except forms.ValidationError as exc:
        raise SignupError(" ".join(exc.messages)) from exc
    s.status = Signup.APPROVED
    s.decided_by = staff.username if staff else "auto-approve"
    s.decided_at = timezone.now()
    s.save(using="control", update_fields=["status", "decided_by", "decided_at"])
    job = ProvisionJob.objects.using("control").create(
        code=s.code, church_name=s.church_name, field_name=s.field_name, host=host,
        plan=s.plan, licence="trial",
        treasurer_name=s.contact_name, treasurer_email=s.email, treasurer_phone=s.phone,
        signup=s, requested_by=s.decided_by)
    audit(staff or "auto-approve", "signup.approved", None, f"{s.church_name} ({s.code})")
    return job


def reject(s, staff, reason):
    from console.auth import audit
    from console.models import Signup
    if not reason:
        raise SignupError("Give a reason. It is sent to the church.")
    if s.status not in (Signup.EMAIL, Signup.PENDING, Signup.FAILED):
        raise SignupError(f"This signup is {s.get_status_display().lower()}.")
    s.status = Signup.REJECTED
    s.reason = reason
    s.decided_by = staff.username
    s.decided_at = timezone.now()
    s.save(using="control", update_fields=["status", "reason", "decided_by", "decided_at"])
    audit(staff, "signup.rejected", None, f"{s.church_name} ({s.code}): {reason}")
    try:
        support = LicenceSettings.get().support_contact
        Letter("About your signup", f"Dear {s.contact_name}", [
            f"We could not set Treasury up for {s.church_name}.", Quote(reason)],
            footer=f"Questions? {support}" if support else "",
        ).send("Your Treasury signup", [s.email])
    except Exception:  # noqa: BLE001
        logger.exception("Rejection email failed")
