"""Chooses the church for each request from the address it came in on."""
from django.http import HttpResponse

from tenants import context, lookup


class ChurchMiddleware:
    """First thing to touch the database. In single-church mode it does
    nothing at all. In multi-church mode it finds the church from the
    request's host, points the database at it for the request, and refuses
    an address that belongs to no church before any other code runs."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not context.multi_church():
            request.church = None
            return self.get_response(request)
        if is_platform_host(request):
            # the platform's own address (billing callbacks, the console):
            # no church, and none of the church middleware below
            from tenants import platform
            request.church = None
            return platform.handle(request)
        church = lookup.church_for_host(request.get_host())
        if church is None and request.path == "/healthz/":
            # uptime monitors and the install scripts probe the server's own
            # address, which is no church's: answer for the platform instead
            return _platform_health()
        if church is None:
            return HttpResponse("No church is set up at this address.",
                                status=404, content_type="text/plain")
        if church.status != church.ACTIVE:
            return HttpResponse(
                "This church's account is not active. Please contact support.",
                status=503, content_type="text/plain")
        request.church = church
        context.activate(church)
        try:
            response = self.get_response(request)
        finally:
            context.deactivate()
        if request.path == "/healthz/":
            # lets the console tell this church from another site at its address
            from console.onboarding import site_token
            response["X-Treasury-Site"] = site_token(church.code)
        if getattr(response, "streaming", False):
            response.streaming_content = _in_church(church,
                                                    response.streaming_content)
        return response


def is_platform_host(request):
    from django.conf import settings
    hosts = getattr(settings, "TREASURY_PLATFORM_HOSTS", ()) or ()
    if not hosts:
        return False
    from tenants.models import normalise_host
    return normalise_host(request.get_host()) in {normalise_host(h) for h in hosts}


def _platform_health():
    from django.db import connections
    from django.http import JsonResponse
    from core.version import get_version
    try:
        with connections["control"].cursor() as cur:
            cur.execute("SELECT 1")
        ok = True
    except Exception:  # noqa: BLE001
        ok = False
    return JsonResponse({"status": "ok" if ok else "degraded", "control_database": ok,
                         "version": get_version()}, status=200 if ok else 503)


def _in_church(church, chunks):
    """A streamed download is produced after the view returns: keep it on the
    same church while it runs."""
    with context.use(church):
        yield from chunks


class LicenceMiddleware:
    """Enforces the church's licence state (tenants.licensing).

    Read-only: every page and report still opens, but nothing can be added,
    changed, imported or deleted. Signing in and out, passwords, two-factor,
    backups, data exports and the Plan and billing page keep working.

    Suspended (and archived): only those pages open; everything else shows
    the renewal notice, with the data download for the treasurer.

    In single-church mode with no licence file, and for a church with no
    licence row, the state is always active and this does nothing.
    """

    SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
    #: open in every state: signing in and out, passwords, two-factor,
    #: backups and exports, renewal
    OPEN_NAMES = {
        "login", "logout", "after_login", "password_change", "password_change_done",
        "self_reset_request", "self_reset_verify", "password_reset_confirm",
        "self_reset_email_confirm", "twofactor_setup", "twofactor_verify",
        "twofactor_disable", "twofactor_recovery_regen", "backup_database",
        "data_export", "offsite_backups", "offsite_status", "offsite_google",
        "licence_billing", "billing_invoice_pdf", "billing_pay_now",
        "billing_credit_note_pdf", "billing_receipt_pdf", "support_enter", "support_exit",
        "support_access", "support_signin", "support_cases",
        "support_case_new", "support_case", "support_case_file", "pwa_manifest", "pwa_sw", "pwa_offline", "set_language",
    }
    OPEN_PREFIXES = ("/static/", "/healthz/", "/accounts/forgot-password/",
                     "/accounts/2fa/")
    #: posts that only read: report exports, downloads and previews (the
    #: report designer posts the report it is building to show it)
    EXPORT_WORDS = ("export", "download", "csv", "xlsx", "pdf", "print")
    READ_ONLY_POSTS = {"designer_preview"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def _open(self, request):
        if request.path_info.startswith(self.OPEN_PREFIXES):
            return True
        match = getattr(request, "resolver_match", None)
        name = (match.url_name if match else "") or ""
        return name in self.OPEN_NAMES

    def _export(self, request):
        match = getattr(request, "resolver_match", None)
        name = (match.url_name if match else "") or ""
        return name in self.READ_ONLY_POSTS or any(w in name for w in self.EXPORT_WORDS)

    HELD_MESSAGE = ("Treasury is finishing an update for this church, so it is "
                    "read-only for now: every page and report opens, but nothing "
                    "can be added or changed. Please try again later.")
    SUPPORT_MESSAGE = ("This is a view-only support session: nothing can be "
                       "changed. The church's treasurer can allow edits under "
                       "Administration, Support access.")
    #: closed to a view-only support session even though they only read
    SUPPORT_CLOSED = {"data_export", "backup_database"}
    SUPPORT_OPEN = {"support_exit", "logout"}

    def process_view(self, request, view_func, view_args, view_kwargs):
        unsafe = request.method not in self.SAFE_METHODS
        support = getattr(request, "support_session", None)
        # only a session with edit rights may write: any other mode is view only
        if support is not None and support.mode != "edit":
            match = getattr(request, "resolver_match", None)
            name = (match.url_name if match else "") or ""
            if name in self.SUPPORT_CLOSED or (unsafe and name not in self.SUPPORT_OPEN):
                return self._refuse(request, None, self.SUPPORT_MESSAGE)
        church = getattr(request, "church", None)
        if (church is not None and church.update_held and unsafe
                and not self._open(request) and not self._export(request)):
            return self._refuse(request, None, self.HELD_MESSAGE)
        from tenants import licensing
        info = licensing.current()
        if info.unlimited:
            return None
        state = info.state()
        if state not in licensing.LOCKED:
            return None
        if self._open(request):
            return None
        if state in licensing.SHUT:
            return self._shut(request, info, state)
        if request.method in self.SAFE_METHODS or self._export(request):
            return None
        return self._refuse(request, info)

    def _shut(self, request, info, state):
        from django.shortcuts import render
        from core.roles import is_treasurer
        user = getattr(request, "user", None)
        signed_in = bool(user and user.is_authenticated)
        treasurer = signed_in and (user.is_superuser or is_treasurer(user))
        return render(request, "tenants/licence_suspended.html", {
            "licence": info, "state": state, "signed_in": signed_in,
            "is_treasurer_here": treasurer,
            "milestones": info.milestones()}, status=402)

    def _refuse(self, request, info, message=None):
        message = message or ("This church's licence has ended, so Treasury is read-only: "
                              "every page and report opens, but nothing can be added or "
                              "changed until it is renewed.")
        if info is not None and info.problem:
            message = ("Treasury is read-only because its licence file could not "
                       "be checked. " + info.problem)
        wants_json = ("application/json" in request.headers.get("Accept", "")
                      or request.headers.get("HX-Request")
                      or request.headers.get("X-Requested-With") == "XMLHttpRequest")
        if wants_json:
            from django.http import JsonResponse
            return JsonResponse({"ok": False, "error": message}, status=403)
        user = getattr(request, "user", None)
        if not (user and user.is_authenticated):
            # a public form (a pledge or contribution link): no office layout
            return HttpResponse(message, status=403, content_type="text/plain")
        from django.contrib import messages
        from django.shortcuts import redirect
        from django.utils.http import url_has_allowed_host_and_scheme
        messages.error(request, message)
        back = request.headers.get("Referer", "")
        if not url_has_allowed_host_and_scheme(
                back, allowed_hosts={request.get_host()},
                require_https=request.is_secure()):
            back = "/"
        return redirect(back)
