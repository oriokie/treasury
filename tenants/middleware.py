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
        if getattr(response, "streaming", False):
            response.streaming_content = _in_church(church,
                                                    response.streaming_content)
        return response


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
