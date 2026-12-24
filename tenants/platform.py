"""Requests to the platform's own address (TREASURY_PLATFORM_HOSTS): they
belong to no church, so they skip every church middleware (sessions, the
church's settings, modules) and are routed by config.platform_urls."""
from django.http import Http404, HttpResponse
from django.urls import Resolver404, resolve

URLCONF = "config.platform_urls"


def handle(request):
    request.urlconf = URLCONF
    try:
        match = resolve(request.path_info, urlconf=URLCONF)
    except Resolver404:
        return HttpResponse("Not found.", status=404, content_type="text/plain")
    request.resolver_match = match
    try:
        response = match.func(request, *match.args, **match.kwargs)
        # the church middleware that sets these is skipped on this address
        response.setdefault("X-Frame-Options", "DENY")
        if request.path_info.startswith("/console/"):
            response.setdefault("Cache-Control", "no-store")
        return response
    except Http404:
        return HttpResponse("Not found.", status=404, content_type="text/plain")
    except Exception:
        # the app's own error page reads a church's settings: answer plainly
        from django.conf import settings
        if settings.DEBUG:
            raise
        from django.core.signals import got_request_exception
        got_request_exception.send(sender=None, request=request)   # error emails, tests
        import logging
        logging.getLogger("django.request").exception("Platform error: %s", request.path)
        return HttpResponse("Something went wrong. It has been logged.", status=500,
                            content_type="text/plain")
