"""The platform console: signing in, the dashboard, churches, signups,
provisioning and support login. Billing pages are in views_billing, and
releases, health, announcements, staff and settings in views_ops."""
import datetime as dt

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect

from console import auth
from console.auth import audit, staff_required
from console.models import (AuditEntry, ChurchUsage, MigrationRun, PlatformSettings,
                            ProvisionJob, Signup, SupportCase, SupportSession)

#: (group, [(key, label, address, icon)]). Staff is added for owners.
NAV = [("", [("dashboard", "Overview", "/console/", "home"),
             ("churches", "Churches", "/console/churches/", "church"),
             ("users", "Users", "/console/users/", "user"),
             ("cases", "Support cases", "/console/cases/", "lifebuoy"),
             ("signups", "Signups", "/console/signups/", "inbox")]),
       ("Money", [("billing", "Billing", "/console/billing/", "receipt"),
                  ("plans", "Plans", "/console/plans/", "tag")]),
       ("Running it", [("releases", "Releases", "/console/releases/", "release"),
                       ("health", "Health", "/console/health/", "pulse"),
                       ("announcements", "Announcements", "/console/announcements/",
                        "megaphone"),
                       ("audit", "Audit log", "/console/audit/", "list")]),
       ("Setup", [("settings", "Settings", "/console/settings/", "gear"),
                  ("staff", "Staff", "/console/staff/", "users")])]


def _nav(staff):
    """The menu, with a count beside each page that has something waiting."""
    from billing.services import payments
    from console import cases
    from tenants.models import Church
    waiting = {
        "cases": cases.counts()["open"],
        "signups": Signup.objects.using("control").filter(status=Signup.PENDING).count(),
        "billing": payments.unmatched().count(),
        "releases": Church.objects.using("control").filter(update_held=True)
            .exclude(status=Church.ARCHIVED).count()}
    return [(group, [{"key": key, "label": label, "url": url, "icon": icon,
                      "count": waiting.get(key, 0)}
                     for key, label, url, icon in items
                     if key != "staff" or staff.is_owner])
            for group, items in NAV]


def page(request, template, ctx=None, section="", status=200):
    """Render a console page with its menu and the one-off message. Rendered
    without the request, so none of the church context processors (which
    read a church's database) run on the platform's address."""
    from django.http import HttpResponse
    from django.middleware.csrf import get_token
    from django.template.loader import render_to_string
    ctx = dict(ctx or {})
    ctx["csrf_token"] = get_token(request)
    ctx.setdefault("staff", getattr(request, "staff", None))
    ctx["nav"] = _nav(ctx["staff"]) if ctx["staff"] else []
    ctx["section"] = section
    response = HttpResponse(status=status)
    ctx["flash"] = auth.take_flash(request, response)
    response.content = render_to_string(template, ctx)
    return response


def done(url, text, kind="ok"):
    return auth.flash(redirect(url), text, kind)


def post_only(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    return None


def church_or_404(code):
    from tenants.models import Church
    church = Church.objects.using("control").filter(code=code).first()
    if church is None:
        raise Http404
    return church


def reason_of(request):
    return (request.POST.get("reason") or "").strip()


# ---------------------------------------------------------------- sign in

@csrf_protect
def login_view(request):
    if auth.staff_for(request) is not None:
        return redirect(auth.safe_next(request))
    error = None
    needs_code = False
    if request.method == "POST":
        from console.models import StaffUser
        username = request.POST.get("username", "")
        staff, error = auth.check_login(username, request.POST.get("password", ""),
                                        request.POST.get("code", ""))
        u = StaffUser.objects.using("control").filter(username=username.strip()).first()
        needs_code = bool(u and u.totp_secret)
        if staff is not None:
            request.staff = staff
            audit(request, "staff.login")
            return auth.login(redirect(auth.safe_next(request)), staff)
    return page(request, "console/login.html", {"error": error, "needs_code": needs_code,
                                                "next": request.GET.get("next", "")})


@csrf_protect
def logout_view(request):
    response = redirect("/console/login/")
    if request.method == "POST":
        staff = auth.staff_for(request)
        if staff is not None:
            audit(staff, "staff.logout")
        auth.logout(response)
        response._console_signed_out = True
    return response


@staff_required
def account(request):
    """Change your own password, and set up or remove the authenticator code."""
    staff = request.staff
    ctx = {}
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "password":
            if not staff.check_password(request.POST.get("current", "")):
                return done("/console/account/", "The current password is not right.", "error")
            new = request.POST.get("new", "")
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError
            try:
                validate_password(new)
            except ValidationError as exc:
                return done("/console/account/", " ".join(exc.messages), "error")
            staff.set_password(new)
            staff.session_epoch += 1
            staff.save(using="control")
            audit(request, "staff.password_changed")
            response = done("/console/account/", "Password changed. You stay signed in here; "
                                                 "other browsers are signed out.")
            return auth.login(response, staff)
        if action == "totp_start":
            import pyotp
            secret = pyotp.random_base32()
            uri = pyotp.TOTP(secret).provisioning_uri(name=staff.username,
                                                       issuer_name="Treasury console")
            ctx.update(totp_secret=secret, totp_qr=_qr_svg(uri))
        elif action == "totp_confirm":
            import pyotp
            secret = request.POST.get("secret", "")
            # Only the enrollment form creates this base32 key. Stale or
            # incomplete forms should take the operator back to setup.
            import re
            if (staff.totp_secret or not re.fullmatch("[A-Z2-7]{32}", secret)
                    or not pyotp.TOTP(secret).verify(
                        request.POST.get("code", "").replace(" ", ""), valid_window=1)):
                return done("/console/account/", "That code is not right. Start again.",
                            "error")
            staff.totp_secret = secret
            staff.save(using="control", update_fields=["totp_secret"])
            audit(request, "staff.totp_on")
            return done("/console/account/", "The authenticator code is now needed to sign in.")
        elif action == "totp_off":
            if not staff.check_password(request.POST.get("current", "")):
                return done("/console/account/", "The current password is not right.", "error")
            staff.totp_secret = ""
            staff.save(using="control", update_fields=["totp_secret"])
            audit(request, "staff.totp_off")
            return done("/console/account/", "The authenticator code is off.")
    return page(request, "console/account.html", ctx)


def _qr_svg(text):
    import io
    import qrcode
    import qrcode.image.svg
    buf = io.BytesIO()
    qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage).save(buf)
    return buf.getvalue().decode()


# ---------------------------------------------------------------- overview

@staff_required
def dashboard(request):
    from console import overview
    return page(request, "console/dashboard.html", overview.context(), "dashboard")


# ---------------------------------------------------------------- churches

@staff_required
def churches(request):
    from tenants import licensing
    from tenants.models import Church
    q = (request.GET.get("q") or "").strip()
    qs = Church.objects.using("control").select_related("licence", "licence__plan") \
        .prefetch_related("domains").order_by("is_training", "code")
    if q:
        qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q)
                       | Q(domains__host__icontains=q)).distinct()
    show = request.GET.get("show", "")
    if show != "all":
        qs = qs.exclude(status=Church.ARCHIVED)
    usage = {u.church_id: u for u in ChurchUsage.objects.using("control").all()
             if u.has_snapshot}
    today = timezone.localdate()
    rows = []
    for c in qs:
        info = licensing.for_church(c)
        state = info.state(today)
        rows.append({"church": c, "info": info, "state": state,
                     "state_label": licensing.STATE_LABELS.get(state, state),
                     "days": (info.end - today).days if info.end else None,
                     "usage": usage.get(c.pk), "host": next(iter(c.domains.all()), None)})
    # the chips: how many churches are in each state, training copies apart
    counts = {}
    for r in rows:
        key = "training" if r["church"].is_training else r["state"]
        counts[key] = counts.get(key, 0) + 1
    labels = dict(licensing.STATE_LABELS, training="Training copies")
    chips = [{"key": k, "label": labels[k], "n": counts[k]} for k in labels if counts.get(k)]
    state = request.GET.get("state", "")
    total = len(rows)
    if state in labels:
        rows = [r for r in rows if state == ("training" if r["church"].is_training
                                             else r["state"])]
    else:
        state = ""
    return page(request, "console/churches.html", {
        "rows": rows, "q": q, "show": show, "state": state, "chips": chips, "total": total},
        "churches")


@staff_required
def church_detail(request, code):
    from billing.models import ChurchBilling, Invoice, Payment, ReminderLog
    from tenants import licensing
    from tenants.models import Church, Licence, Plan
    from core.modules import OPTIONAL
    church = church_or_404(code)
    lic = Licence.objects.using("control").select_related("plan").filter(church=church).first()
    info = licensing.for_church(church)
    billing = None
    if not church.is_training:
        billing = ChurchBilling.objects.using("control").filter(church=church).first() or \
            ChurchBilling(church=church, contact_name=church.name)
    grant = None
    if church.status == Church.ACTIVE:
        try:
            from console.support import church_grant
            grant = church_grant(church)
        except Exception:  # noqa: BLE001 - the page still opens
            grant = None
    people_rows, people_error = [], False
    unfinished = None
    if church.status != Church.ACTIVE and not church.is_training:
        from console.church_actions import unfinished_setup
        unfinished = unfinished_setup(church)
    if church.status != Church.ARCHIVED and (not church.is_training or church.is_active):
        try:
            from console import people
            people_rows = people.office_users(church)
        except Exception:  # noqa: BLE001 - the page still opens
            people_error = True
    today = timezone.localdate()
    state = info.state(today)
    return page(request, "console/church.html", {
        "church": church, "lic": lic, "info": info, "state": state,
        "erased": church.db_name.startswith("erased:"), "unfinished_setup": unfinished,
        "platform_email_ready": getattr(settings, "PLATFORM_EMAIL_READY", False),
        "state_label": licensing.STATE_LABELS.get(state, state),
        "days": (info.end - today).days if info.end else None,
        "domains": church.domains.using("control").all(),
        "billing": billing,
        "usage": ChurchUsage.objects.using("control").filter(church=church).first(),
        "plans": Plan.objects.using("control").filter(active=True).order_by("sort_order"),
        "modules": OPTIONAL,
        "module_labels": [m.label for m in OPTIONAL if lic and m.key in (lic.modules or ())],
        "readonly_labels": [m.label for m in OPTIONAL
                            if lic and m.key in (lic.readonly_modules or ())],
        "leaving_labels": [m.label for m in OPTIONAL
                           if lic and m.key in (lic.remove_at_renewal or ())],
        "history": lic.changes.using("control").all()[:20] if lic else [],
        "invoices": Invoice.objects.using("control").filter(church=church)[:20],
        "payments": Payment.objects.using("control").filter(church=church)[:10],
        "reminders": ReminderLog.objects.using("control").filter(church=church)[:20],
        "trainings": Church.objects.using("control").filter(parent=church, is_training=True),
        "support": SupportSession.objects.using("control").select_related("staff")
        .filter(church=church)[:10],
        "grant": grant,
        "jobs": ProvisionJob.objects.using("control").filter(church=church)[:3],
        "runs": MigrationRun.objects.using("control").filter(church=church)[:5],
        "audit": AuditEntry.objects.using("control").filter(church=church)[:20],
        "people": people_rows, "people_error": people_error,
        "cases": SupportCase.objects.using("control").select_related("assigned_to")
        .filter(church=church)[:20],
        "terms": [("monthly", "Monthly"), ("annual", "Annual")],
    }, "churches")


#: the tab (or section) of a church's page each change comes back to
ACTION_TAB = {"plan": "licence", "modules": "licence", "limits": "licence",
              "extend": "licence", "renew": "licence", "trial": "licence",
              "unlimited": "licence", "contact": "billing", "invoice_renewal": "billing",
              "pause": "billing", "resume": "billing", "support": "support",
              "support_end": "support", "usage": "overview", "migrate": "overview",
              "training_create": "training", "training_reset": "training",
              "training_delete": "training", "platform_email": "setup"}


@staff_required
def church_action(request, code, action):
    """Every change on a church's page. Each needs a reason, which goes into
    the licence history and the audit log."""
    bad = post_only(request)
    if bad:
        return bad
    from console import church_actions
    church = church_or_404(code)
    handler = church_actions.HANDLERS.get(action)
    if handler is None:
        raise Http404
    back = f"/console/churches/{code}/#{ACTION_TAB.get(action, 'setup')}"
    if handler.owner_only and not request.staff.is_owner:
        return done(back, "Only an owner can do this.", "error")
    if church.db_name.startswith("erased:"):
        return done(back, "This church's data was deleted. Its history is read-only.", "error")
    licence_actions = {"plan", "modules", "limits", "extend", "renew", "trial", "unlimited"}
    try:
        if action in licence_actions | {"contact", "suspend", "reactivate", "domain_add", "domain_remove"}:
            # The registration, its address selection and the corresponding
            # audit entry must agree, even after a stale form or a failed save.
            from tenants.models import Church
            with transaction.atomic(using="control"):
                church = Church.objects.using("control").select_for_update().get(pk=church.pk)
                if church.db_name.startswith("erased:"):
                    raise church_actions.ActionError("This church's data was deleted.")
                if action in licence_actions:
                    reason = church_actions._reason(request)
                result = handler(request, church)
                if action in licence_actions:
                    audit(request, f"licence.{action}", church, reason)
        else:
            result = handler(request, church)
    except (church_actions.ActionError, ValueError) as exc:
        # licensing refuses with a ValueError in plain words (a module
        # without the module it needs, say)
        return done(back, str(exc), "error")
    if hasattr(result, "status_code"):
        return result
    return done(back, result or "Done.")


# ---------------------------------------------------------------- new churches

@staff_required
def church_new(request):
    """The new-church wizard: one form, shown a step at a time."""
    from console import onboarding, provision
    from console.forms import RESERVED_CODES, NewChurchForm
    from tenants.models import LicenceSettings
    ps = PlatformSettings.get()
    form = NewChurchForm(request.POST or None, settings=ps,
                         initial={"licence": "trial"})
    if request.method == "POST" and form.is_valid():
        form.check_database()
    if request.method == "POST" and form.is_valid():
        job = form.make_job(request.staff.username)
        audit(request, "church.provision_requested", None, f"{job.code}: {job.church_name}")
        provision.start_in_background(job)
        return redirect(f"/console/jobs/{job.pk}/")
    from core.modules import OPTIONAL
    names = {m.key: m.label for m in OPTIONAL}
    ready = onboarding.readiness(ps)
    plans = list(form.fields["plan"].queryset)
    for p in plans:
        p.module_names = [names.get(k, k) for k in p.modules or []]
    return page(request, "console/church_new.html", {
        "form": form, "ps": ps, "plans": plans, "module_count": len(OPTIONAL),
        "manual_db": ps.provision_backend == ps.BACKEND_MANUAL,
        "same_server": onboarding.same_server_command(ps)
        if ps.provision_backend == ps.BACKEND_MANUAL else "",
        "all_auto": all(r["auto"] for r in ready),
        "db_prefix": ps.db_prefix, "trial_days": LicenceSettings.get().trial_days,
        "ready": ready, "reserved": ",".join(sorted(RESERVED_CODES)),
        "open_step": form.first_step_with_errors() if form.is_bound else "church"},
        "churches")


@staff_required
def church_new_check(request):
    """One step of the wizard, checked before moving on: {field: message}."""
    bad = post_only(request)
    if bad:
        return bad
    from console.forms import NewChurchForm
    step = request.POST.get("step", "")
    fields = NewChurchForm.STEPS.get(step)
    if fields is None:
        raise Http404
    form = NewChurchForm(request.POST, settings=PlatformSettings.get())
    form.is_valid()
    if step == "database":
        form.check_database()
    return JsonResponse({"errors": {f: " ".join(form.errors[f]) for f in fields
                                    if f in form.errors}})


@staff_required
def job_detail(request, pk, link=None):
    from console import onboarding
    from console.models import SetupStep
    job = get_object_or_404(ProvisionJob.objects.using("control"), pk=pk)
    if request.GET.get("format") == "json":
        return JsonResponse({"status": job.status, "log": job.log, "error": job.error,
                             "seconds": job.seconds,
                             "church": job.church.code if job.church_id else None})
    if request.method == "POST" and link is None and job.status == ProvisionJob.FAILED:
        # a retry: the church record from the failed attempt is removed first
        from console import church_actions
        try:
            church_actions.reset_failed_job(job, request.staff)
        except church_actions.ActionError as exc:
            return done(f"/console/jobs/{job.pk}/", str(exc), "error")
        from console import provision
        provision.start_in_background(job)
        return redirect(f"/console/jobs/{job.pk}/")
    ps = PlatformSettings.get()
    # the helper's answer shows as soon as the page is looked at
    active = bool(job.church_id and job.church.is_active)
    if active:
        onboarding.collect(job)
    steps = list(job.steps.using("control").all())
    sub, _, root = job.host.partition(".")
    left = [s for s in steps if s.state != SetupStep.DONE]
    port = onboarding.app_port()
    return page(request, "console/job.html", {
        "job": job, "steps": steps, "sub": sub, "root": root, "ps": ps, "link": link,
        "port": port, "cpanel_user": ps.cpanel_user or "<cpanel user>",
        "is_open": active and bool(steps) and not [s for s in left if s.key != SetupStep.LOGIN],
        "can_invite": active and any(s.key == SetupStep.LOGIN for s in left),
        "done_count": len(steps) - len(left),
        "live": job.status in (ProvisionJob.PENDING, ProvisionJob.RUNNING)
        or (active and any(s.state in (SetupStep.WAITING, SetupStep.RUNNING)
                          for s in left if s.key != SetupStep.LOGIN)),
        # changes whenever something on the page does, so it is redrawn only then
        "signature": "|".join([job.status, str(len(job.log))]
                              + [f"{s.key}:{s.state}:{s.updated_at.timestamp()}" for s in steps]),
    }, "churches")


@staff_required
def job_step(request, pk, key, action):
    """The buttons on a church's set-up page."""
    bad = post_only(request)
    if bad:
        return bad
    from console import onboarding, provision
    from console.models import SetupStep
    job = get_object_or_404(ProvisionJob.objects.using("control"), pk=pk)
    step = job.steps.using("control").filter(key=key).first()
    if step is None or job.church is None:
        raise Http404
    url = f"/console/jobs/{job.pk}/"
    if not job.church.is_active:
        return done(url, "This church is not active.", "error")
    if action == "retry":
        onboarding.retry(step)
        onboarding.advance(job, by=request.staff.username, check=False)
        step.refresh_from_db(using="control")
        if step.state == SetupStep.FAILED:
            return done(url, step.note, "error")
        return done(url, "Trying again.")
    if action == "check" and key == SetupStep.LIVE:
        onboarding.advance(job, by=request.staff.username)
        step.refresh_from_db(using="control")
        ok = step.state == SetupStep.DONE
        return done(url, step.note, "ok" if ok else "error")
    if action == "send" and key == SetupStep.EMAIL:
        try:
            email = onboarding.send_now(step, job.church)
        except provision.ProvisionError as exc:
            return done(url, str(exc), "error")
        if email:
            audit(request, "church.setup_resent", job.church, email)
        return done(url, step.note, "ok" if email else "error")
    if action == "link" and key == SetupStep.EMAIL:
        # whoever holds the link becomes the treasurer: owners only, and only
        # until the treasurer has signed in (fresh_link refuses after that)
        if not request.staff.is_owner:
            return done(url, "Only an owner can see the link.", "error")
        try:
            _name, _email, username, link = provision.fresh_link(job.church)
        except provision.ProvisionError as exc:
            return done(url, str(exc), "error")
        audit(request, "church.setup_link_shown", job.church, username)
        return job_detail(request, pk, link={"username": username, "url": link})
    raise Http404


# ---------------------------------------------------------------- signups

@staff_required
def signups(request):
    status = request.GET.get("status", Signup.PENDING)
    qs = Signup.objects.using("control").select_related("plan", "church")
    if status != "all":
        qs = qs.filter(status=status)
    return page(request, "console/signups.html", {
        "rows": Paginator(qs.order_by("-created_at", "-pk"), 50).get_page(request.GET.get("page")),
        "query": request.GET, "status": status, "statuses": Signup.STATUSES}, "signups")


@staff_required
def signup_action(request, pk, action):
    bad = post_only(request)
    if bad:
        return bad
    from console import signup as signup_service
    s = get_object_or_404(Signup.objects.using("control"), pk=pk)
    try:
        if action == "approve":
            job = signup_service.approve(s, request.staff)
            from console import provision
            provision.start_in_background(job)
            return redirect(f"/console/jobs/{job.pk}/")
        if action == "reject":
            signup_service.reject(s, request.staff, reason_of(request))
            return done("/console/signups/", f"Rejected {s.church_name}.")
    except signup_service.SignupError as exc:
        return done("/console/signups/", str(exc), "error")
    raise Http404


# ---------------------------------------------------------------- audit

@staff_required
def audit_log(request):
    qs = AuditEntry.objects.using("control").select_related("church")
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(action__icontains=q) | Q(who__icontains=q)
                       | Q(church_code__icontains=q) | Q(detail__icontains=q))
    return page(request, "console/audit.html", {
        "rows": Paginator(qs, 50).get_page(request.GET.get("page")),
        "query": request.GET, "q": q}, "audit")


def home(request):
    return redirect("/console/")


def since(delta_hours):
    return timezone.now() - dt.timedelta(hours=delta_hours)
