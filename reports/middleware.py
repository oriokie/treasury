"""Applies a profile's "Report access" choice to the hand-built report pages
the reports menu lists (the general ledger, the budget documents …). Registry
reports are checked by the report engine itself; this covers the rest, in one
place, rather than in each of those views."""
from django.core.exceptions import PermissionDenied


class ReportScopeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = getattr(request, "resolver_match", None)
        name = getattr(match, "url_name", None)
        if not name:
            return None
        from .report_access import URL_GROUP, url_allowed
        if name not in URL_GROUP:
            return None
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        if not url_allowed(user, name):
            raise PermissionDenied("This report is outside your report access.")
        return None
