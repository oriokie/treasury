"""Console pages for running the platform: releases, health,
announcements, staff, settings; and the public signup and terms pages."""
import datetime as dt

from django.core.exceptions import ValidationError
from django.core.validators import DomainNameValidator
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect
from django.core.paginator import Paginator

from console import inputs
from console.auth import audit, client_ip, staff_required
from console.models import Announcement, PlatformSettings, StaffUser
from console.views import church_or_404, done, page, post_only


# ---------------------------------------------------------------- releases

@staff_required
def releases(request):
    from console import ops
    from core.version import get_version
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "check":
            usage = ops.measure_all()
            unreachable = sum(not u.reachable for u in usage)
            waiting = sum(bool(u.pending_migrations) for u in usage if u.reachable)
            return done("/console/releases/",
                        f"Checked {len(usage)} churches. {unreachable} unreachable, "
                        f"{waiting} awaiting updates.", "error" if unreachable else "ok")
        if action == "migrate_all":
            good, bad = ops.migrate_all(by=request.staff.username)
            kind = "error" if bad else "ok"
            text = f"Updated {len(good)} church(es)."
            if bad:
                text += f" Failed and held read-only: {', '.join(bad)}."
            return done("/console/releases/", text, kind)
        if action == "migrate":
            church = church_or_404(request.POST.get("code", ""))
            if church.status == church.ARCHIVED:
                return done("/console/releases/", "Archived churches cannot be updated.", "error")
            run = ops.migrate_church(church, by=request.staff.username)
            return done("/console/releases/",
                        f"{church.code}: updated." if run.ok else
                        f"{church.code}: failed again, still read-only.",
                        "ok" if run.ok else "error")
        raise Http404
    return page(request, "console/releases.html", {
        "rows": ops.release_status(), "version": get_version()}, "releases")


@staff_required
def migration_run(request, pk):
    from console.models import MigrationRun
    run = get_object_or_404(MigrationRun.objects.using("control").select_related("church"),
                            pk=pk)
    return page(request, "console/migration_run.html", {"run": run}, "releases")


# ---------------------------------------------------------------- health

@staff_required
def health(request):
    from console import ops
    if request.method == "POST":
        bad, outcome = ops.check_and_alert(force=True)
        if not bad:
            return done("/console/health/", "Everything is fine.")
        count = f"Found {len(bad)} problem{'s' if len(bad) != 1 else ''}."
        if outcome == "sent":
            return done("/console/health/", f"{count} Alert sent.")
        reason = {
            "unconfigured": "No alert address is set. Add one in Settings.",
            "no_mail": "Outgoing email is not configured. Ask the server operator to enable it.",
        }.get(outcome, "The alert could not be sent. Check mail delivery and try again.")
        return done("/console/health/", f"{count} {reason}", "error")
    return page(request, "console/health.html", {
        "checks": ops.health(), "ps": PlatformSettings.get(),
        "mail_ready": ops.alert_mail_available()}, "health")


# ---------------------------------------------------------------- announcements

@staff_required
def announcements(request):
    from tenants.models import Church
    from console import context_processors
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "end":
            a = get_object_or_404(Announcement.objects.using("control"),
                                  pk=request.POST.get("id"))
            a.ends_at = timezone.now()
            a.save(using="control", update_fields=["ends_at"])
            context_processors.clear()
            audit(request, "announcement.ended", None, a.title)
            return done("/console/announcements/", "Ended.")
        title = (request.POST.get("title") or "").strip()
        if not title:
            return done("/console/announcements/", "Give a title.", "error")
        starts = _when(request.POST.get("starts_at"))
        ends = _when(request.POST.get("ends_at"))
        if any((request.POST.get(k) or "").strip() and v is None
               for k, v in (("starts_at", starts), ("ends_at", ends))):
            return done("/console/announcements/", "Enter a valid date and time. "
                        "Nothing was published.", "error")
        starts = starts or timezone.now()
        if ends and ends <= starts:
            return done("/console/announcements/", "The end must be after the start.", "error")
        audience = (request.POST.get("churches") or "").strip()
        codes = {code.strip() for code in audience.split(",") if code.strip()}
        if audience and not codes:
            return done("/console/announcements/", "Enter church codes or leave the field "
                        "blank for all churches. Nothing was published.", "error")
        found = list(Church.objects.using("control").filter(code__in=codes)) if codes else []
        missing = codes - {church.code for church in found}
        if missing:
            return done("/console/announcements/",
                        f"No church with code {', '.join(sorted(missing))}.", "error")
        with transaction.atomic(using="control"):
            a = Announcement.objects.using("control").create(
                title=title[:120], body=(request.POST.get("body") or "").strip(),
                level=request.POST.get("level") if request.POST.get("level") in ("info", "warn")
                else "info", starts_at=starts, ends_at=ends, all_churches=not codes,
                include_training=request.POST.get("include_training") == "1",
                created_by=request.staff.username)
            if codes:
                a.churches.set(found)
            audit(request, "announcement.created", None, title)
        context_processors.clear()
        if starts > timezone.now():
            when = timezone.localtime(starts).strftime("%d %b %Y %H:%M %Z")
            return done("/console/announcements/", f"Scheduled for {when}.")
        return done("/console/announcements/", "Published. Churches see it within a minute.")
    now = timezone.now()
    return page(request, "console/announcements.html", {
        "rows": Paginator(Announcement.objects.using("control").prefetch_related("churches")
                          .order_by("-starts_at", "-pk"), 50).get_page(request.GET.get("page")),
        "query": request.GET,
        "now": now}, "announcements")


def _when(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        value = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return timezone.make_aware(value) if timezone.is_naive(value) else value


# ---------------------------------------------------------------- staff

@staff_required(owner=True)
def staff_list(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            username = (request.POST.get("username") or "").strip().lower()
            password = request.POST.get("password") or ""
            if not username or StaffUser.objects.using("control").filter(
                    username=username).exists():
                return done("/console/staff/", "Give a new username.", "error")
            from django.contrib.auth.password_validation import validate_password
            try:
                validate_password(password)
            except ValidationError as exc:
                return done("/console/staff/", " ".join(exc.messages), "error")
            s = StaffUser(username=username, full_name=(request.POST.get("full_name") or
                                                        username).strip(),
                          email=(request.POST.get("email") or "").strip(),
                          is_owner=request.POST.get("is_owner") == "1")
            s.set_password(password)
            try:
                s.full_clean(validate_unique=False)
            except ValidationError as exc:
                return done("/console/staff/", " ".join(exc.messages), "error")
            s.save(using="control")
            audit(request, "staff.added", None, username)
            return done("/console/staff/", f"Added {username}.")
        s = get_object_or_404(StaffUser.objects.using("control"), pk=request.POST.get("id"))
        if s.pk == request.staff.pk and action in ("off", "demote", "password", "reset_totp"):
            return done("/console/staff/", "You can't do that to yourself.", "error")
        if action == "edited":
            s.full_name = (request.POST.get("full_name") or "").strip()[:120] or s.full_name
            s.email = (request.POST.get("email") or "").strip()
            try:
                s.full_clean(validate_unique=False)
            except ValidationError as exc:
                return done("/console/staff/", " ".join(exc.messages), "error")
        elif action == "promote":
            s.is_owner = True
        elif action == "demote":
            # you can't demote yourself, so an owner is always left
            s.is_owner = False
        elif action == "password":
            from django.contrib.auth.password_validation import validate_password
            try:
                validate_password(request.POST.get("password") or "")
            except ValidationError as exc:
                return done("/console/staff/", " ".join(exc.messages), "error")
            s.set_password(request.POST["password"])
            s.session_epoch += 1
            s.locked_until, s.failed_logins = None, 0
        elif action == "off":
            s.is_active = False
            s.session_epoch += 1
        elif action == "on":
            s.is_active = True
        elif action == "signout":
            s.session_epoch += 1
        elif action == "unlock":
            s.locked_until, s.failed_logins = None, 0
        elif action == "reset_totp":
            s.totp_secret = ""
            s.session_epoch += 1
        else:
            raise Http404
        s.save(using="control")
        audit(request, f"staff.{action}", None, s.username)
        if action == "signout" and s.pk == request.staff.pk:
            from console import auth
            response = auth.logout(redirect("/console/login/"))
            response._console_signed_out = True
            return response
        return done("/console/staff/", "Done.")
    return page(request, "console/staff.html", {
        "rows": StaffUser.objects.using("control").all(), "now": timezone.now()}, "staff")


# ---------------------------------------------------------------- settings

TEXT = ["product_domain", "console_url", "alert_email", "provision_backend", "sqlite_dir",
        "cpanel_host", "cpanel_user", "db_prefix", "db_host", "subdomain_root", "server_ip",
        "terms_version", "terms_text", "privacy_text", "dpa_text"]


@staff_required
def settings_view(request):
    ps = PlatformSettings.get()
    if request.method == "POST":
        if not request.staff.is_owner:
            return done("/console/settings/", "Only an owner can change these.", "error")
        if request.POST.get("action") == "test":
            from console import onboarding
            return _settings_page(request, ps, tests=onboarding.test_connections(ps))
        for f in TEXT:
            if f in request.POST:
                setattr(ps, f, (request.POST.get(f) or "").strip())
        if ps.provision_backend not in dict(ps.BACKENDS):
            return done("/console/settings/", "Choose a valid database setup. "
                        "Nothing was saved.", "error")
        for f in ("cpanel_token", "cloudflare_token"):
            value = request.POST.get(f, "").strip()
            if value:
                setattr(ps, f, value)
        from console.onboarding import clean_ip
        try:
            ps.server_ip = clean_ip(ps.server_ip)
        except ValueError:
            return done("/console/settings/", "The server's IP address should look like "
                                              "203.0.113.10. Nothing was saved.", "error")
        for f in ("signup_open", "auto_approve", "create_subdomain", "cloudflare_proxied"):
            setattr(ps, f, request.POST.get(f) == "1")
        ps.signup_plan_codes = request.POST.getlist("signup_plans")
        try:
            for key, label, maximum in (("support_hours", "Support session length", 24),
                                        ("case_hours_normal", "Normal case hours", 720),
                                        ("case_hours_urgent", "Urgent case hours", 720)):
                if key in request.POST:
                    setattr(ps, key, inputs.count(
                        request.POST[key], label, minimum=1, maximum=maximum))
            if ps.product_domain and "product_domain" in request.POST:
                ps.product_domain = ps.product_domain.lower().removesuffix(".")
                DomainNameValidator(accept_idna=False, message=(
                    "Use the product domain alone, such as example.org."))(ps.product_domain)
            ps.full_clean(exclude=["offsite_config"])
        except (ValidationError, ValueError) as exc:
            error = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            return done("/console/settings/", error + " Nothing was saved.", "error")
        # Background jobs and backups update this singleton too.
        ps.save(using="control", update_fields=[
            *TEXT, "signup_open", "auto_approve", "create_subdomain", "cloudflare_proxied",
            "signup_plan_codes", "support_hours", "case_hours_normal", "case_hours_urgent",
            "cpanel_token", "cloudflare_token", "updated_at"])
        audit(request, "platform.settings")
        return done("/console/settings/", "Saved.")
    return _settings_page(request, ps)


def _settings_page(request, ps, tests=None):
    from console import onboarding
    from tenants.models import Plan
    plans = list(Plan.objects.using("control").filter(active=True))
    active = {plan.code for plan in plans}
    # Preserve selections even after retirement. An empty list offers every
    # active plan, so silently dropping the last retired code broadens access.
    unavailable = [code for code in ps.signup_plan_codes if code not in active]
    no_offers = not active or (bool(ps.signup_plan_codes)
                               and active.isdisjoint(ps.signup_plan_codes))
    missing = [("terms", "Terms of service", ps.terms_text),
               ("privacy", "Privacy policy", ps.privacy_text),
               ("dpa", "Data processing agreement", ps.dpa_text)]
    return page(request, "console/settings.html", {
        "ps": ps, "plans": plans, "unavailable": unavailable, "no_offers": no_offers,
        "unpublished": [(key, label) for key, label, text in missing if not text.strip()],
        "draft_version": ps.terms_version.strip().lower() in ("", "draft"),
        "tests": tests, "helper": onboarding.helper_alive(),
        "same_server": onboarding.same_server_command(ps)}, "settings")


@staff_required
def offsite_view(request):
    """Where the platform's nightly off-server copy goes."""
    from console import offsite_copy
    from console.models import OffsiteCopy
    ps = PlatformSettings.get()
    back = "/console/settings/offsite/"
    if request.method == "POST":
        if not request.staff.is_owner:
            return done(back, "Only an owner can change these.", "error")
        action = request.POST.get("action", "save")
        try:
            if action == "save":
                kind = request.POST.get("kind", "")
                typed = {f.name: request.POST.get(f"{kind}-{f.name}", "")
                         for f in offsite_copy.fields(kind)} \
                    if kind in offsite_copy.KINDS else {}
                keep = request.POST.get("keep_days")
                if keep is not None:
                    try:
                        keep = inputs.count(keep, "Days to retain backups", minimum=3, maximum=365)
                    except ValueError as exc:
                        return done(back, str(exc) + " Nothing was saved.", "error")
                offsite_copy.save(ps, kind, typed)
                if keep is not None:
                    ps.offsite_keep_days = keep
                    ps.save(using="control", update_fields=["offsite_keep_days", "updated_at"])
                audit(request, "platform.offsite_saved", None, kind)
                said = offsite_copy.test(ps)
                return done(back, f"Saved and connected. {said}")
            if action == "test":
                return done(back, f"Connected. {offsite_copy.test(ps)}")
            if action == "run":
                ok, detail = offsite_copy.run(ps)
                audit(request, "platform.offsite_run", None, detail[:200])
                return done(back, detail, "ok" if ok else "error")
        except offsite_copy.CopyError as exc:
            return done(back, str(exc), "error")
        raise Http404
    kind = ps.offsite_kind if ps.offsite_kind in offsite_copy.KINDS else ""
    saved = offsite_copy.options(ps)
    forms = []
    for k, label in offsite_copy.choices():
        values = offsite_copy.options(ps, k)
        forms.append({"kind": k, "label": label, "fields": [
            {"f": f, "name": f"{k}-{f.name}",
             "value": "" if f.secret else values.get(f.name, ""),
             "is_set": bool(f.secret and values.get(f.name))}
            for f in offsite_copy.fields(k)]})
    ok, detail = offsite_copy.health(ps)
    return page(request, "console/offsite.html", {
        "ps": ps, "kind": kind, "forms": forms, "saved": bool(saved), "ok": ok,
        "detail": detail, "copies": OffsiteCopy.objects.using("control").all()[:30]},
        "settings")


# ---------------------------------------------------------------- public

def _public(request, template, ctx=None, status=200):
    from django.middleware.csrf import get_token
    from django.template.loader import render_to_string
    from tenants.models import LicenceSettings
    ctx = dict(ctx or {})
    ctx["ps"] = PlatformSettings.get()
    ctx["support_contact"] = LicenceSettings.get().support_contact
    ctx["csrf_token"] = get_token(request)
    return HttpResponse(render_to_string(template, ctx), status=status)


def _signup_page(request, form, status=200, error=""):
    """The signup form: one form, shown a step at a time."""
    from console import signup
    from console.forms import RESERVED_CODES
    from tenants.models import LicenceSettings
    days = LicenceSettings.get().trial_days
    plans = signup.offers(form.fields["plan"].queryset, days)
    picked = str(form["plan"].value() or "")
    if not form.is_bound:
        # /signup/?plan=standard opens with that plan chosen
        asked = request.GET.get("plan", "")
        picked = next((str(o["plan"].pk) for o in plans
                       if len(plans) == 1 or o["plan"].code == asked), "")
    return _public(request, "console/public_signup.html", {
        "form": form, "error": error, "offers": plans, "picked": picked, "trial_days": days,
        "vat_note": signup.vat_note(), "reserved": ",".join(sorted(RESERVED_CODES)),
        "open_step": form.first_step_with_errors() if form.is_bound else "plan"}, status=status)


def _signup_closed(ps, form=None):
    from console.forms import SignupForm
    form = form or SignupForm(settings=ps)
    return not ps.signup_open or not form.fields["plan"].queryset.exists()


@csrf_protect
def signup_check(request):
    """One step of the signup page, checked before moving on: {field: message}."""
    from console.forms import SignupForm
    bad = post_only(request)
    if bad:
        return bad
    ps = PlatformSettings.get()
    form = SignupForm(request.POST, settings=ps)
    fields = form.STEPS.get(request.POST.get("step", ""))
    if fields is None or _signup_closed(ps, form):
        raise Http404
    return JsonResponse({"errors": {f: " ".join(form.errors[f]) for f in fields
                                    if f in form.errors}})


@csrf_protect
def signup_view(request):
    from console import signup
    from console.forms import SignupForm
    ps = PlatformSettings.get()
    form = SignupForm(request.POST or None, settings=ps)
    if _signup_closed(ps, form):
        return _public(request, "console/public_closed.html")
    if request.method == "POST":
        ip = client_ip(request)
        if signup.too_many(ip):
            return _signup_page(request, form, 429,
                                "Too many signups from here today. Please email us.")
        if form.is_valid():
            s = form.save(ip=ip)
            base = ps.console_url or f"https://{request.get_host()}"
            if not signup.send_confirmation(s, base):
                # nothing was sent: don't keep a signup that holds the address
                # with a link nobody has; the form can simply be sent again
                s.delete(using="control")
                return _signup_page(request, form, 503,
                                    "We couldn't send the confirmation email just now. "
                                    "Please try again in a few minutes.")
            return _public(request, "console/public_signup_sent.html", {
                "signup": s, "confirm_days": signup.CONFIRM_DAYS})
    return _signup_page(request, form)


def signup_confirm(request, token):
    from console import signup
    try:
        s = signup.confirm(token)
    except signup.SignupError as exc:
        return _public(request, "console/public_message.html",
                       {"title": "Link not valid", "text": str(exc), "again": True},
                       status=400)
    # An attempted automatic approval can fail, and confirmation links may
    # be reopened after staff decisions. Report the actual application state.
    s.refresh_from_db(using="control")
    message = {
        s.APPROVED: "Your church is being set up. Look out for a separate sign-in email.",
        s.DONE: "Your church has been set up. Check your email for sign-in instructions.",
        s.REJECTED: "This application was declined. Contact support if you need help.",
        s.FAILED: "Setup needs attention. Contact support about your application.",
    }.get(s.status, "Your request is waiting for review. We will email you after review.")
    return _public(request, "console/public_message.html", {
        "title": "Email confirmed", "done": True, "text": message})


def legal(request, which):
    ps = PlatformSettings.get()
    titles = {"terms": "Terms of service", "privacy": "Privacy policy",
              "dpa": "Data processing agreement"}
    text = {"terms": ps.terms_text, "privacy": ps.privacy_text, "dpa": ps.dpa_text}[which]
    return _public(request, "console/public_legal.html", {
        "title": titles[which], "text": text, "version": ps.terms_version})


def root(request):
    if PlatformSettings.get().signup_open:
        return redirect("/signup/")
    return redirect("/console/")
