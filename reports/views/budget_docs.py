"""The annual budget document and the budget review (projected vs actual)."""
import datetime as _dt
import io
from decimal import Decimal

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from django.views.generic import TemplateView

from core.models import SiteConfig
from core.permissions import ReportAccessMixin
from departments.models import BudgetYear, Department, MONTHS_SHORT, lcb_fund
from ..services import budget_plan as bp
from ..services.budget_charts import month_bars_svg, position_line_svg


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

def budget_document_context(year):
    plan = bp.fund_plan(year)
    by = BudgetYear.objects.filter(year=year).first()
    lcb = lcb_fund()
    lcb_top = (lcb.parent or lcb) if lcb else None
    lcb_lines = bp.rolled_up_lines(plan, lcb_top.id) if lcb_top else []

    # last year's actuals beside this year's plan
    prev = bp.actuals_by_home(_dt.date(year - 1, 1, 1), _dt.date(year - 1, 12, 31))
    compare = []
    for r in plan["rows"]:
        a = prev.get(r["dept"].id)
        compare.append({"dept": r["dept"],
                        "prev_income": a["receipts"] if a else Decimal(0),
                        "prev_expense": a["expenses"] if a else Decimal(0),
                        "income": r["income_total"], "expense": r["expense_total"]})
    has_prev = any(c["prev_income"] or c["prev_expense"] for c in compare)
    lcb_alloc = []
    from departments.models import BudgetLine
    if lcb:
        for ln in (BudgetLine.objects.filter(budget__year=year, source_fund_id__in=[lcb.id, lcb_top.id])
                   .exclude(budget__department_id__in=[lcb.id, lcb_top.id])
                   .select_related("budget__department")):
            lcb_alloc.append({"dept": ln.budget.department, "name": ln.name, "amount": ln.amount})
    return {
        "year": year, "plan": plan, "by": by, "rows": plan["rows"], "totals": plan["totals"],
        "months": MONTHS_SHORT, "quarters": plan["quarters"],
        "any_support": any(r["net_support"] for r in plan["rows"]),
        "lcb": lcb_top, "lcb_lines": lcb_lines,
        "lcb_lines_total": sum((x["amount"] for x in lcb_lines), Decimal(0)),
        "lcb_alloc": lcb_alloc,
        "income_groups": bp.grouped_lines(plan, "income"),
        "expense_groups": bp.grouped_lines(plan, "expense"),
        "compare": compare, "has_prev": has_prev,
        "chart_months": mark_safe(month_bars_svg(plan["cash"])),
        "chart_position": mark_safe(position_line_svg(plan["cash"], plan["totals"]["bf"])),
        "checks": bp.plan_checks(year, plan),
        "church": SiteConfig.get().church_name,
    }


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


def _xl_sheet(wb, title, header, rows, church, heading, money_from=1, total=None):
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    ws = wb.create_sheet(title[:31])
    ws.cell(1, 1, church).font = Font(bold=True, size=13)
    ws.cell(2, 1, heading).font = Font(bold=True, size=11, color="1F5F4F")
    for c, h in enumerate(header, start=1):
        cell = ws.cell(4, c, h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F5F4F")
        cell.alignment = Alignment(horizontal="center")
    r = 5
    for row in rows + ([total] if total else []):
        for c, v in enumerate(row, start=1):
            if isinstance(v, Decimal):
                v = float(v)
            cell = ws.cell(r, c, v)
            if c > money_from and isinstance(v, (int, float)):
                cell.number_format = '#,##0;(#,##0);"-"'
            if total is not None and row is total:
                cell.font = Font(bold=True)
        r += 1
    for c in range(1, len(header) + 1):
        ws.column_dimensions[get_column_letter(c)].width = 28 if c <= money_from else 13
    ws.freeze_panes = ws.cell(5, money_from + 1)
    return ws


def budget_document_xlsx(ctx):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    year, church, t = ctx["year"], ctx["church"], ctx["totals"]
    rows = ctx["rows"]
    _xl_sheet(wb, "Summary", ["Fund", "B/F", "Projected income", "Projected expenses",
                              "Support (net)", "Projected balance"],
              [[r["dept"].name, r["bf"], r["income_total"], r["expense_total"],
                r["net_support"], r["balance"]] for r in rows],
              church, f"Budget {year}: summary",
              total=["TOTAL", t["bf"], t["income_total"], t["expense_total"],
                     sum((r["net_support"] for r in rows), Decimal(0)), t["balance"]])
    for kind, label in (("income", "Income"), ("expense", "Expenses")):
        _xl_sheet(wb, f"{label} by quarter", ["Fund", "Q1", "Q2", "Q3", "Q4", "Total"],
                  [[r["dept"].name] + r[f"{kind}_q"] + [r[f"{kind}_total"]] for r in rows],
                  church, f"Projected {label.lower()} per quarter {year}",
                  total=["TOTAL"] + t[f"{kind}_q"] + [t[f"{kind}_total"]])
        _xl_sheet(wb, f"{label} by month", ["Fund"] + MONTHS_SHORT + ["Total"],
                  [[r["dept"].name] + r[kind] + [r[f"{kind}_total"]] for r in rows],
                  church, f"Projected {label.lower()} per month {year}",
                  total=["TOTAL"] + t[kind] + [t[f"{kind}_total"]])
    _xl_sheet(wb, "Cash position", ["Month", "Income", "Expenses", "Net", "Month-end position"],
              [[c["month"], c["income"], c["expense"], c["net"], c["closing"]]
               for c in ctx["plan"]["cash"]],
              church, f"Month-end position {year}, all funds together (B/F {t['bf']:,.0f})")
    for kind, groups in (("Income", ctx["income_groups"]), ("Expense", ctx["expense_groups"])):
        lines = []
        for g in groups:
            for it in g["lines"]:
                lines.append([g["dept"].name, it["name"], it["when"]] + it["months"] + [it["amount"]])
        _xl_sheet(wb, f"{kind} lines", ["Fund", "Line", "When"] + MONTHS_SHORT + ["Total"],
                  lines, church, f"{kind} breakdown {year}", money_from=3)
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type=(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
    resp["Content-Disposition"] = f'attachment; filename="budget_{year}.xlsx"'
    return resp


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


def budget_review_xlsx(ctx):
    import openpyxl
    d, t, church = ctx["d"], ctx["t"], ctx["church"]
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    head = f"Budget review {d['year']} as at {d['as_at']:%d %b %Y}"
    _xl_sheet(wb, "Projected vs actual",
              ["Fund", "Projected income", f"Planned {d['month_label']}", "Actual income",
               "% of year", "% of plan to date", "Projected expenses",
               f"Planned {d['month_label']}", "Actual expenses", "% of year", "% of plan to date"],
              [[r["dept"].name, r["proj_income"], r["ytd_income"], r["income"],
                _p(r["pct_income"]), _p(r["pct_income_ytd"]), r["proj_expense"],
                r["ytd_expense"], r["expense"], _p(r["pct_expense"]), _p(r["pct_expense_ytd"])]
               for r in d["rows"]], church, head,
              total=["TOTAL", t["proj_income"], t["ytd_income"], t["income"],
                     _p(t["pct_income"]), _p(t["pct_income_ytd"]), t["proj_expense"],
                     t["ytd_expense"], t["expense"], _p(t["pct_expense"]),
                     _p(t["pct_expense_ytd"])])
    _xl_sheet(wb, "Balances", ["Fund", "B/F", "Actual income", "Actual expenses",
                               "Transfers (net)", "Closing", "Budgeted closing"],
              [[r["dept"].name, r["opening"], r["income"], r["expense"], r["transfers"],
                r["closing"], r["budgeted_closing"]] for r in d["rows"]], church, head,
              total=["TOTAL", t["opening"], t["income"], t["expense"], t["transfers"],
                     t["closing"], t["budgeted_closing"]])
    if d["monthly"]:
        mo = d["monthly"]
        _xl_sheet(wb, "Month by month", ["Month", "Budgeted", "Actual", "Difference"],
                  [[r["month"], r["budget"], r["actual"], r["diff"]] for r in mo["rows"]],
                  church, f"{mo['dept'].name}: income by month",
                  total=["TOTAL", mo["budget"], mo["actual"], mo["diff"]])
    ws = wb.create_sheet("Key takeaways")
    for i, s in enumerate(d["takeaways"], start=1):
        ws.cell(i, 1, s)
    ws.column_dimensions["A"].width = 140
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type=(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
    resp["Content-Disposition"] = f'attachment; filename="budget_review_{d["year"]}.xlsx"'
    return resp


def _p(v):
    return round(float(v), 1) if v is not None else ""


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


def budget_estimates_xlsx(ctx):
    import openpyxl
    d, t, church = ctx["d"], ctx["t"], ctx["church"]
    y, ny = d["year"], d["next_year"]
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    basis = {"actual": "Actual", "plan": "Actual + plan", "pace": "Pace so far"}
    _xl_sheet(wb, f"Estimates {ny}",
              ["Fund", f"{y - 1} actual income", f"{y} budget income", f"{y} actual income",
               f"{y} expected income", f"{ny} suggested income",
               f"{y - 1} actual expenses", f"{y} budget expenses", f"{y} actual expenses",
               f"{y} expected expenses", f"{ny} suggested expenses",
               f"B/F 1 Jan {ny}", f"{ny} balance at suggestions", "Outturn basis"],
              [[r["dept"].name, r["prev_income"], r["budget_income"], r["actual_income"],
                r["outturn_income"], r["suggest_income"], r["prev_expense"],
                r["budget_expense"], r["actual_expense"], r["outturn_expense"],
                r["suggest_expense"], r["bf_next"], r["suggest_balance"],
                basis[r["basis"]]] for r in d["rows"]],
              church, f"Estimates for {ny} from {y}, as at {d['as_at']:%d %b %Y}",
              total=["TOTAL", t["prev_income"], t["budget_income"], t["actual_income"],
                     t["outturn_income"], t["suggest_income"], t["prev_expense"],
                     t["budget_expense"], t["actual_expense"], t["outturn_expense"],
                     t["suggest_expense"], t["bf_next"], t["suggest_balance"], ""])
    lines = []
    for r in d["rows"]:
        for kind, key in (("Income", "income_lines"), ("Expense", "expense_lines")):
            for it in r[key]:
                lines.append([r["dept"].name, kind, it["line"].name, it["line"].when_label,
                              it["line"].amount, None])
    _xl_sheet(wb, f"{y} lines", ["Fund", "Type", "Line", "When", f"{y} amount",
                                 f"{ny} estimate (fill in)"],
              lines, church, f"{y} budget lines, to estimate {ny} line by line", money_from=4)
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type=(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
    resp["Content-Disposition"] = f'attachment; filename="budget_estimates_{ny}.xlsx"'
    return resp
