"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from django.views.generic import TemplateView
from core.permissions import (ReportAccessMixin, TreasurerRequiredMixin,
                              RightRequiredMixin, ReportAccessMixin)
from core.utils import parse_period, safe_json
from ..exports import csv_response
import datetime as _dt
from core.models import SiteConfig
from ..services import budget as budget_svc
from ..exports import xlsx_response


class BudgetVsActualView(ReportAccessMixin, TemplateView):
    template_name = "reports/budget_vs_actual.html"

    def get(self, request, *args, **kwargs):
        today = _dt.date.today()
        try:
            year = int(request.GET.get("year", today.year))
        except (TypeError, ValueError):
            year = today.year
        period = (request.GET.get("period") or "ANNUAL").upper()
        month = request.GET.get("month")
        quarter = request.GET.get("quarter")
        data = budget_svc.budget_vs_actual(year, period, month, quarter,
                                           include_trust=True)
        if request.GET.get("export") in ("csv", "xlsx"):
            header = ["Fund", "Projected income", "Actual income", "Income %",
                      "Budget", "Actual", "Variance", "Variance %"]
            _r = lambda v: round(float(v), 1) if v is not None else ""
            rows = [[r["department"].name, r["income_budget"], r["income_actual"],
                     _r(r["income_pct"]), r["budget"], r["actual"], r["variance"],
                     _r(r["variance_pct"])]
                    for r in data["rows"]]
            t = data["totals"]
            rows.append(["TOTAL", t["income_budget"], t["income_actual"], _r(t["income_pct"]),
                         t["budget"], t["actual"], t["variance"], _r(t["variance_pct"])])
            fname = f"budget_vs_actual_{data['label']}".replace(" ", "_")
            if request.GET.get("export") == "xlsx":
                return xlsx_response(fname + ".xlsx", header, rows,
                                     title=f"Budget vs Actual — {data['label']}",
                                     church=SiteConfig.get().church_name)
            return csv_response(fname + ".csv", header, rows)
        ctx = self.get_context_data(**kwargs)
        ctx.update({"d": data, "year": year, "period": period,
                    "month": int(month) if month else today.month,
                    "quarter": int(quarter) if quarter else ((today.month - 1) // 3 + 1),
                    "years": range(today.year + 1, today.year - 5, -1),
                    "months": [(m, _dt.date(2000, m, 1).strftime("%B")) for m in range(1, 13)]})
        return self.render_to_response(ctx)

def _export(request, filename, header, rows, title):
    fmt = request.GET.get("export")
    if fmt == "csv":
        return csv_response(filename + ".csv", header, rows)
    if fmt == "xlsx":
        return xlsx_response(filename + ".xlsx", header, rows, title=title,
                             church=SiteConfig.get().church_name)
    return None

def _day_income_expense(start, end):
    """(income rows, expense rows) per fund — kept for existing importers;
    the figures come from reports.services.cash_reports."""
    from ..services.cash_reports import income_expense_by_fund
    d = income_expense_by_fund(start, end)
    return d["income"], d["expense"]

class DailySummaryView(ReportAccessMixin, TemplateView):
    template_name = "reports/daily_summary.html"

    def get(self, request, *args, **kwargs):
        try:
            day = _dt.date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            day = _dt.date.today()
        from ..services.cash_reports import income_expense_by_fund
        d = income_expense_by_fund(day, day)
        inc, exp, ti, te = d["income"], d["expense"], d["total_income"], d["total_expense"]
        ex = _export(request, f"daily_{day}",
                     ["Type", "Fund", "Amount"],
                     [["Income", r["department__name"] or "—", r["t"]] for r in inc]
                     + [["Expense", r["department__name"] or "—", r["t"]] for r in exp],
                     f"Daily summary {day:%d %b %Y}")
        if ex:
            return ex
        ctx = self.get_context_data(**kwargs)
        ctx.update({"day": day, "income": inc, "expense": exp,
                    "total_income": ti, "total_expense": te, "net": ti - te})
        return self.render_to_response(ctx)

class WeeklySummaryView(ReportAccessMixin, TemplateView):
    template_name = "reports/weekly_summary.html"

    def get(self, request, *args, **kwargs):
        try:
            anchor = _dt.date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            anchor = _dt.date.today()
        from ..services.cash_reports import income_expense_by_fund, sabbath_week
        start, sab = sabbath_week(anchor)        # Sun..Sat window
        d = income_expense_by_fund(start, sab)
        inc, exp, ti, te = d["income"], d["expense"], d["total_income"], d["total_expense"]
        ex = _export(request, f"week_to_{sab}",
                     ["Type", "Fund", "Amount"],
                     [["Income", r["department__name"] or "—", r["t"]] for r in inc]
                     + [["Expense", r["department__name"] or "—", r["t"]] for r in exp],
                     f"Week to Sabbath {sab:%d %b %Y}")
        if ex:
            return ex
        ctx = self.get_context_data(**kwargs)
        ctx.update({"sabbath": sab, "start": start, "income": inc, "expense": exp,
                    "total_income": ti, "total_expense": te, "net": ti - te})
        return self.render_to_response(ctx)

class CashFlowView(ReportAccessMixin, TemplateView):
    template_name = "reports/cash_flow.html"

    def get(self, request, *args, **kwargs):
        try:
            year = int(request.GET.get("year", _dt.date.today().year))
        except (TypeError, ValueError):
            year = _dt.date.today().year
        from ..services.cash_reports import cash_flow_by_month
        data = cash_flow_by_month(year)
        rows = data["rows"]
        ex = _export(request, f"cash_flow_{year}",
                     ["Month", "Inflow", "Outflow", "Net", "Running"],
                     [[r["month"], r["inflow"], r["outflow"], r["net"], r["running"]] for r in rows],
                     f"Cash flow {year}")
        if ex:
            return ex
        ctx = self.get_context_data(**kwargs)
        ctx.update({"year": year, "rows": rows,
                    "years": range(_dt.date.today().year, _dt.date.today().year - 6, -1),
                    "tot_in": data["tot_in"], "tot_out": data["tot_out"]})
        return self.render_to_response(ctx)

class CashFlowForecastView(ReportAccessMixin, TemplateView):
    """Forward-looking cash projection over 30 days / quarter / year."""
    template_name = "reports/cashflow_forecast.html"

    def get_context_data(self, **kwargs):
        from core.services import forecast
        ctx = super().get_context_data(**kwargs)
        h = forecast.horizons()
        ctx["horizons"] = h
        # a small bar/line dataset: projected position at each horizon
        ctx["chart_json"] = safe_json({
            "labels": ["Now", "30 days", "Quarter", "Year"],
            "values": [float(forecast.cash_now()),
                       float(h["30 days"]["projected"]),
                       float(h["Quarter"]["projected"]),
                       float(h["Year"]["projected"])],
        })
        return ctx
