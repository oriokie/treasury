"""Retired report pages: each legacy URL (and its URL name) still works and
redirects to the registry report that replaced it, keeping the query string,
so bookmarks, links in other pages, emails and scripted exports keep working.

``pk_param`` turns a path id into the registry filter (``/reports/fund/7/`` →
``?fund=7``), ``rename`` maps old query names to new ones, and ``exports``
maps an old ``?export=`` value to the registry's.
"""
from urllib.parse import urlencode

from django.http import HttpResponseRedirect, QueryDict
from django.urls import resolve, reverse
from django.views import View


def engine_url(key, query=None):
    url = reverse("engine_report", args=[key])
    return url + ("?" + urlencode(query, doseq=True) if query else "")


class RetiredReport(View):
    key = None
    pk_param = None
    rename = {}
    exports = {}
    extra = {}

    def target(self, params, pk=None):
        """The engine URL for legacy query ``params`` (a QueryDict)."""
        query = {}
        for k, values in params.lists():
            if k == "page":                 # legacy pagination
                continue
            query[self.rename.get(k, k)] = values
        if "export" in query:
            query["export"] = [self.exports.get(v, v) for v in query["export"]]
        if self.pk_param and pk is not None:
            query[self.pk_param] = [str(pk)]
        for k, v in self.extra.items():
            query.setdefault(k, [v])
        return engine_url(self.key, query)

    def get(self, request, pk=None, **kwargs):
        return HttpResponseRedirect(self.target(request.GET, pk))


def retired(key, **options):
    """``path("monthly/", retired("monthly_v2"), name="report_monthly")``."""
    return RetiredReport.as_view(key=key, **options)


def report_url(name, *args, **query):
    """The URL of the report a (possibly retired) URL name now shows.

    ``report_url("report_fund", 7, start="2026-01-01")`` gives
    ``/reports/r/fund_ledger_v2/?start=2026-01-01&fund=7`` — the engine page
    itself, so code that redirects or links to a retired name does not send
    the reader through an extra hop. A name that is not retired reverses as
    usual, with ``query`` appended.
    """
    path = reverse(name, args=args)
    params = QueryDict(mutable=True)
    for k, v in query.items():
        if v not in (None, ""):
            params.setlist(k, [str(x) for x in v] if isinstance(v, (list, tuple))
                           else [str(v)])
    view = _retired_view(name, path)
    if view is not None:
        return view.target(params, args[0] if args else None)
    return path + ("?" + params.urlencode() if params else "")


_RETIRED = {}


def _retired_view(name, path):
    """The RetiredReport instance behind URL name ``name`` (or None), resolved
    once per name: report tables build a link on every row."""
    if name not in _RETIRED:
        func = resolve(path).func
        cls = getattr(func, "view_class", None)
        _RETIRED[name] = (cls(**getattr(func, "view_initkwargs", {}))
                          if cls is not None and issubclass(cls, RetiredReport)
                          else None)
    return _RETIRED[name]
