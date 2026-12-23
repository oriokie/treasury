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
        return match.func(request, *match.args, **match.kwargs)
    except Http404:
        return HttpResponse("Not found.", status=404, content_type="text/plain")
