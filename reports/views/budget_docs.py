"""The annual budget document and the budget review (projected vs actual)."""
import datetime as _dt

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.views.generic import TemplateView

from core.models import SiteConfig
from core.permissions import ReportAccessMixin
from departments.models import BudgetYear
from ..services import budget_plan as bp
# the shared context and workbooks (also used by the registry versions)
from ..services.budget_documents import (  # noqa: F401
    budget_document_context, _xl_sheet, budget_document_xlsx,
    budget_review_xlsx, _p, budget_estimates_xlsx)


def _year(request):
    today = _dt.date.today()
    try:
        return int(request.GET.get("year") or request.POST.get("year") or today.year)
    except (TypeError, ValueError):
        return today.year


def _years():
    t = _dt.date.today().year
    return range(t + 1, t - 5, -1)


def _is_treasurer(user):
    from core import roles
    return bool(user.is_authenticated and roles.can_approve(user))


# ---------------------------------------------------------------------------
# Annual budget document
# ---------------------------------------------------------------------------

class BudgetDocumentView(ReportAccessMixin, TemplateView):
    """The church's budget for the year as one printable document: cover and
    introduction, summary by fund, quarterly and monthly tables, cash position
    through the year, last year's actuals, LCB breakdown and every line."""
    template_name = "reports/budget_document.html"

    def get(self, request, *args, **kwargs):
        year = _year(request)
        ctx = budget_document_context(year)
        if request.GET.get("export") == "xlsx":
            return budget_document_xlsx(ctx)
        ctx["years"] = _years()
        return self.render_to_response(ctx)


# ---------------------------------------------------------------------------
# Budget review
# ---------------------------------------------------------------------------

class BudgetReviewView(ReportAccessMixin, TemplateView):
    """Projected vs actual income and expenses by fund, as at any date: the
    budget review the board reads during and after the year."""
    template_name = "reports/budget_review.html"

    def _as_at(self, request, year):
        try:
            return _dt.date.fromisoformat(request.GET.get("as_at") or "")
        except ValueError:
            today = _dt.date.today()
            return min(today, _dt.date(year, 12, 31))

    def get(self, request, *args, **kwargs):
        year = _year(request)
        as_at = self._as_at(request, year)
        d = bp.budget_review(year, as_at, request.GET.get("fund") or None)
        ctx = {"d": d, "year": year, "t": d["totals"], "years": _years(),
               "church": SiteConfig.get().church_name,
               "can_edit": _is_treasurer(request.user),
               "kpi_chart": None}
        fmt = request.GET.get("export")
        if fmt == "xlsx":
            return budget_review_xlsx(ctx)
        if fmt == "word":
            ctx["word"] = True
            html = render_to_string("reports/budget_review_body.html", ctx, request=request)
            doc = ("<html xmlns:o='urn:schemas-microsoft-com:office:office' "
                   "xmlns:w='urn:schemas-microsoft-com:office:word'><head><meta charset='utf-8'>"
                   f"<title>Budget Review {year}</title><style>{WORD_CSS}</style></head>"
                   f"<body>{html}</body></html>")
            resp = HttpResponse(doc, content_type="application/msword")
            resp["Content-Disposition"] = f'attachment; filename="budget_review_{year}.doc"'
            return resp
        return self.render_to_response(ctx)

    def post(self, request, *args, **kwargs):
        year = _year(request)
        if not _is_treasurer(request.user):
            messages.error(request, "Only a treasurer can edit the review notes.")
        else:
            by, _ = BudgetYear.objects.get_or_create(year=year)
            by.review_notes = (request.POST.get("review_notes") or "").strip()
            by.recommendations = (request.POST.get("recommendations") or "").strip()
            by.save(update_fields=["review_notes", "recommendations"])
            messages.success(request, "Saved the review notes.")
        qs = f"?year={year}"
        if request.POST.get("as_at"):
            qs += f"&as_at={request.POST['as_at']}"
        from django.urls import reverse
        return redirect(reverse("report_budget_review") + qs)


WORD_CSS = """
body{font-family:Calibri,Arial,sans-serif;font-size:10.5pt;color:#222}
h1{font-size:18pt;color:#1f5f4f;margin:0}h2{font-size:13pt;color:#1f5f4f;margin:14pt 0 4pt}
table{border-collapse:collapse;width:100%;margin:4pt 0 8pt}
th{background:#1f5f4f;color:#fff;padding:3pt 5pt;font-size:9.5pt;text-align:left}
td{border-bottom:1px solid #ddd;padding:3pt 5pt;font-size:9.5pt}
td.num,th.num{text-align:right}.neg{color:#a23b32}.muted{color:#777}
.kpis td{border:1px solid #ddd;padding:6pt;vertical-align:top}
tfoot td{font-weight:bold;border-top:2px solid #1f5f4f}
"""


# ---------------------------------------------------------------------------
# Next year's estimates, from this year
# ---------------------------------------------------------------------------

class BudgetEstimatesView(ReportAccessMixin, TemplateView):
    """Each fund's figures for this year (budget, actual so far, expected
    outturn) beside last year's actuals, with a suggested estimate for next
    year: the sheet the committee starts next year's budget from."""
    template_name = "reports/budget_estimates.html"

    def get(self, request, *args, **kwargs):
        from ..services.budget_estimates import budget_estimates
        year = _year(request)
        try:
            as_at = _dt.date.fromisoformat(request.GET.get("as_at") or "")
        except ValueError:
            as_at = None
        d = budget_estimates(year, as_at)
        ctx = {"d": d, "t": d["totals"], "year": year, "years": _years(),
               "church": SiteConfig.get().church_name,
               "can_edit": _is_treasurer(request.user)}
        if request.GET.get("export") == "xlsx":
            return budget_estimates_xlsx(ctx)
        return self.render_to_response(ctx)

    def post(self, request, *args, **kwargs):
        from django.urls import reverse
        from ..services.budget_estimates import start_next_year
        year = _year(request)
        nby = BudgetYear.objects.filter(year=year + 1).first()
        if not _is_treasurer(request.user):
            messages.error(request, "Only a treasurer can start next year's budget.")
        elif nby and nby.is_approved:
            messages.error(request, f"The {year + 1} budget is already approved. Change it "
                                    f"fund by fund, so each change is recorded as a revision.")
        elif request.POST.get("action") == "start_next":
            funds, lines = start_next_year(year, request.user)
            if funds:
                messages.success(request, f"Started {funds} fund budget(s) for {year + 1} with "
                                          f"{lines} line(s) copied from {year}. Adjust them "
                                          f"against the suggested estimates.")
            else:
                messages.info(request, f"Nothing to copy: every fund with {year} lines "
                                       f"already has {year + 1} lines.")
        return redirect(reverse("report_budget_estimates") + f"?year={year}")
