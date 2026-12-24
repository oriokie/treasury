"""The platform console: signing in, the dashboard, churches, signups,
provisioning and support login. Billing pages are in views_billing, and
releases, health, announcements, staff and settings in views_ops."""
import datetime as dt

from django.db.models import Q
from django.http import Http404, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect

from console import auth
from console.auth import audit, staff_required
from console.models import (AuditEntry, ChurchUsage, MigrationRun, PlatformSettings,
                            ProvisionJob, Signup, SupportSession)

NAV = [("dashboard", "Overview", "/console/"),
       ("churches", "Churches", "/console/churches/"),
       ("signups", "Signups", "/console/signups/"),
       ("billing", "Billing", "/console/billing/"),
       ("plans", "Plans", "/console/plans/"),
       ("releases", "Releases", "/console/releases/"),
       ("health", "Health", "/console/health/"),
       ("announcements", "Announcements", "/console/announcements/"),
       ("audit", "Audit log", "/console/audit/"),
       ("settings", "Settings", "/console/settings/")]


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
    ctx["nav"] = NAV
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
            if not pyotp.TOTP(secret).verify(request.POST.get("code", "").replace(" ", ""),
                                             valid_window=1):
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
    from billing.models import Invoice
    from billing.services import payments, reports
    from tenants import licensing
    from tenants.models import Church, Licence
    today = timezone.localdate()
    states = {}
    for lic in Licence.objects.using("control").select_related("church", "plan") \
            .filter(church__is_training=False).exclude(church__status=Church.ARCHIVED):
        s = licensing.info_from_licence(lic).state(today)
        states[s] = states.get(s, 0) + 1
    income = reports.income_by_month(months=1, today=today)
    outstanding = reports.outstanding(today)
    return page(request, "console/dashboard.html", {
        "churches": Church.objects.using("control").filter(is_training=False)
        .exclude(status=Church.ARCHIVED).count(),
        "states": [(licensing.STATE_LABELS.get(k, k), v) for k, v in sorted(states.items())],
        "signups": Signup.objects.using("control").filter(status=Signup.PENDING).count(),
        "jobs": ProvisionJob.objects.using("control").filter(
            status__in=(ProvisionJob.PENDING, ProvisionJob.RUNNING, ProvisionJob.FAILED))[:10],
        "income": income[-1]["received"] if income else 0,
        "outstanding_count": len(outstanding),
        "overdue": [r for r in outstanding if r["overdue"]],
        "ending": reports.ending(today=today)[:10],
        "held": Church.objects.using("control").filter(update_held=True),
        "unmatched": payments.unmatched().count(),
        "audit": AuditEntry.objects.using("control").select_related("church")[:12],
        "last_jobs": PlatformSettings.get().last_jobs_run,
        "draft_invoices": Invoice.objects.using("control").filter(status=Invoice.DRAFT).count(),
    }, "dashboard")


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
    usage = {u.church_id: u for u in ChurchUsage.objects.using("control").all()}
    rows = []
    for c in qs:
        info = licensing.for_church(c)
        rows.append({"church": c, "info": info, "state": info.state(),
                     "state_label": licensing.STATE_LABELS.get(info.state(), info.state()),
                     "usage": usage.get(c.pk), "host": next(iter(c.domains.all()), None)})
    return page(request, "console/churches.html", {"rows": rows, "q": q, "show": show},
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
    grant = None
    if church.status == Church.ACTIVE:
        try:
            from console.support import church_grant
            grant = church_grant(church)
        except Exception:  # noqa: BLE001 - the page still opens
            grant = None
    return page(request, "console/church.html", {
        "church": church, "lic": lic, "info": info,
        "state_label": licensing.STATE_LABELS.get(info.state(), info.state()),
        "domains": church.domains.using("control").all(),
        "billing": ChurchBilling.for_church(church) if not church.is_training else None,
        "usage": ChurchUsage.objects.using("control").filter(church=church).first(),
        "plans": Plan.objects.using("control").filter(active=True).order_by("sort_order"),
        "modules": OPTIONAL,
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
        "terms": [("monthly", "Monthly"), ("annual", "Annual")],
    }, "churches")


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
    if handler.owner_only and not request.staff.is_owner:
        return done(f"/console/churches/{code}/", "Only an owner can do this.", "error")
    try:
        result = handler(request, church)
    except (church_actions.ActionError, ValueError) as exc:
        # licensing refuses with a ValueError in plain words (a module
        # without the module it needs, say)
        return done(f"/console/churches/{code}/", str(exc), "error")
    if hasattr(result, "status_code"):
        return result
    return done(f"/console/churches/{code}/#{action}", result or "Done.")


# ---------------------------------------------------------------- new churches

@staff_required
def church_new(request):
    from console.forms import NewChurchForm
    ps = PlatformSettings.get()
    form = NewChurchForm(request.POST or None, settings=ps)
    if request.method == "POST" and form.is_valid():
        job = form.make_job(request.staff.username)
        audit(request, "church.provision_requested", None, f"{job.code}: {job.church_name}")
        from console import provision
        provision.start_in_background(job)
        return redirect(f"/console/jobs/{job.pk}/")
    return page(request, "console/church_new.html", {"form": form, "ps": ps}, "churches")


@staff_required
def job_detail(request, pk):
    job = get_object_or_404(ProvisionJob.objects.using("control"), pk=pk)
    if request.GET.get("format") == "json":
        return JsonResponse({"status": job.status, "log": job.log, "error": job.error,
                             "seconds": job.seconds,
                             "church": job.church.code if job.church_id else None})
    if request.method == "POST" and job.status == ProvisionJob.FAILED:
        # a retry: the church record from the failed attempt is removed first
        from console import church_actions
        try:
            church_actions.reset_failed_job(job, request.staff)
        except church_actions.ActionError as exc:
            return done(f"/console/jobs/{job.pk}/", str(exc), "error")
        from console import provision
        provision.start_in_background(job)
        return redirect(f"/console/jobs/{job.pk}/")
    sub, _, root = job.host.partition(".")
    return page(request, "console/job.html", {"job": job, "sub": sub, "root": root},
                "churches")


# ---------------------------------------------------------------- signups

@staff_required
def signups(request):
    status = request.GET.get("status", Signup.PENDING)
    qs = Signup.objects.using("control").select_related("plan", "church")
    if status != "all":
        qs = qs.filter(status=status)
    return page(request, "console/signups.html", {
        "rows": qs[:200], "status": status, "statuses": Signup.STATUSES}, "signups")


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
    return page(request, "console/audit.html", {"rows": qs[:300], "q": q}, "audit")


def home(request):
    return redirect("/console/")


def since(delta_hours):
    return timezone.now() - dt.timedelta(hours=delta_hours)
