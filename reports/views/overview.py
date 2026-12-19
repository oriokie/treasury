"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.generic import TemplateView
from core.permissions import (ReportAccessMixin, TreasurerRequiredMixin,
                              RightRequiredMixin, ReportAccessMixin)
from core.utils import parse_period, safe_json
from departments.models import Department
from members.models import Member
from ..services import balances
from ..exports import csv_response
import datetime as dt
from ._shared import PeriodMixin


class ReportIndexView(ReportAccessMixin, TemplateView):
    template_name = "reports/index.html"

class MonthlyReportView(PeriodMixin, TemplateView):
    template_name = "reports/monthly.html"

    def get(self, request, *args, **kwargs):
        start, end = self.period()
        rows = balances.department_summary(start, end)
        if request.GET.get("export") == "csv":
            data = [(r["department"].name,
                     "Trust" if r["is_trust"] else "Local",
                     r["opening"], r["receipts"], r["expenses"], r["closing"])
                    for r in rows]
            return csv_response(
                f"monthly_{start}_{end}.csv",
                ["Fund", "Type", "Opening", "Receipts", "Expenses", "Closing"], data)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        rows = balances.department_summary(ctx["start"], ctx["end"])
        ctx["rows"] = rows
        ctx["totals"] = balances.totals(rows)
        ctx["trust_total"], ctx["local_total"] = balances.receipts_by_type(rows)
        return ctx

class OfferingSummaryView(PeriodMixin, TemplateView):
    template_name = "reports/offering_summary.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        data = balances.offering_summary(ctx["start"], ctx["end"])
        ctx["sabbaths"] = data["sabbaths"]
        ctx["rows"] = data["rows"]
        return ctx

class GroupGivingView(PeriodMixin, TemplateView):
    template_name = "reports/by_group.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        data = balances.giving_by_group(ctx["start"], ctx["end"])
        ctx["rows"], ctx["grand_total"] = balances.group_giving_rows(data)
        return ctx

class ExpenseReportView(PeriodMixin, TemplateView):
    template_name = "reports/expenses.html"

    def get_context_data(self, **kwargs):
        from ..services.cash_reports import expense_analysis
        ctx = super().get_context_data(**kwargs)
        ctx.update(expense_analysis(ctx["start"], ctx["end"]))
        return ctx

class IncomeExpenditureView(PeriodMixin, TemplateView):
    template_name = "reports/income_expenditure.html"

    def get_context_data(self, **kwargs):
        from ..services.cash_reports import cash_income_expenditure
        ctx = super().get_context_data(**kwargs)
        ctx.update(cash_income_expenditure(ctx["start"], ctx["end"]))
        return ctx

class CashBookView(PeriodMixin, TemplateView):
    template_name = "reports/cashbook.html"

    def get_context_data(self, **kwargs):
        from ..services.cash_reports import cash_book
        ctx = super().get_context_data(**kwargs)
        ctx.update(cash_book(ctx["start"], ctx["end"]))
        return ctx

class ReconciliationView(PeriodMixin, TemplateView):
    template_name = "reports/reconciliation.html"

    def get_context_data(self, **kwargs):
        from ..services.cash_reports import reconciliation_summary
        ctx = super().get_context_data(**kwargs)
        ctx.update(reconciliation_summary(ctx["start"], ctx["end"]))
        return ctx

class AnnualSummaryView(ReportAccessMixin, TemplateView):
    template_name = "reports/annual.html"

    def get_context_data(self, **kwargs):
        from ..services.cash_reports import annual_summary
        ctx = super().get_context_data(**kwargs)
        data = annual_summary()
        ctx["rows"] = data["rows"]
        # historical reference years (collection / trust fund / expenditure)
        ctx["historical"] = data["historical"]
        ctx["season_json"] = safe_json(data["season"])
        ctx["has_season"] = data["has_season"]
        return ctx

class HistoricalYearManageView(TreasurerRequiredMixin, TemplateView):
    """Add, edit, or remove prior-year comparison figures, now with per-month
    detail. When a year has monthly rows, its yearly totals are computed from
    them (so the two always agree); a year with no months keeps the figure typed
    by hand. Monthly data can be imported from Excel for fast back-filling and
    enables month-on-month trend analysis."""
    template_name = "reports/historical_manage.html"

    MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    @staticmethod
    def _recompute_year(year):
        """Set a HistoricalYear's totals from its months, if any exist."""
        from decimal import Decimal
        from django.db.models import Sum
        from core.models import HistoricalYear, HistoricalMonth
        months = HistoricalMonth.objects.filter(year=year)
        if not months.exists():
            return
        agg = months.aggregate(c=Sum("collection"), t=Sum("trust_fund"),
                               e=Sum("expenditure"))
        HistoricalYear.objects.update_or_create(year=year, defaults=dict(
            collection=agg["c"] or Decimal(0), trust_fund=agg["t"] or Decimal(0),
            expenditure=agg["e"] or Decimal(0), note="Computed from monthly records"))

    def get(self, request, *args, **kwargs):
        if request.GET.get("sample"):
            return self._sample_xlsx()
        return super().get(request, *args, **kwargs)

    def _sample_xlsx(self):
        import io
        import datetime as _d
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        from django.http import HttpResponse
        wb = openpyxl.Workbook()
        ws = wb.active; ws.title = "Monthly history"
        head = ["Year", "Month (1-12)", "Collection", "Trust fund", "Expenditure"]
        ws.append(head)
        for c in range(1, len(head) + 1):
            cell = ws.cell(1, c)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F5F4F")
            cell.alignment = Alignment(horizontal="center")
        # a couple of illustrative rows for last year
        ly = _d.date.today().year - 1
        for m, coll, tr, ex in [(1, 120000, 70000, 45000), (2, 98000, 60000, 52000)]:
            ws.append([ly, m, coll, tr, ex])
        for col, w in zip("ABCDE", (8, 14, 14, 14, 14)):
            ws.column_dimensions[col].width = w
        info = wb.create_sheet("How to use")
        for line in [
            "One row per month. Year and Month (1-12) identify the period.",
            "Collection = total receipts that month (all funds).",
            "Trust fund = the portion that is trust/remittable.",
            "Expenditure = total spending that month.",
            "Re-importing a month overwrites that month. Yearly totals are computed automatically.",
        ]:
            info.append([line])
        info.column_dimensions["A"].width = 90
        buf = io.BytesIO(); wb.save(buf)
        resp = HttpResponse(buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="monthly_history_template.xlsx"'
        return resp

    def get_context_data(self, **kwargs):
        from collections import defaultdict
        from core.models import HistoricalYear, HistoricalMonth
        ctx = super().get_context_data(**kwargs)
        ctx["years"] = HistoricalYear.objects.all()
        by_year = defaultdict(lambda: [None] * 13)
        for hm in HistoricalMonth.objects.all():
            by_year[hm.year][hm.month] = hm
        month_rows = []
        for yr in sorted(by_year, reverse=True):
            cells = by_year[yr]
            present = [c for c in cells[1:] if c]
            month_rows.append({
                "year": yr, "cells": cells[1:],
                "collection": sum((c.collection for c in present), 0),
                "trust_fund": sum((c.trust_fund for c in present), 0),
                "expenditure": sum((c.expenditure for c in present), 0),
                "count": len(present)})
        ctx["month_rows"] = month_rows
        ctx["months"] = self.MONTHS[1:]
        return ctx

    def post(self, request, *args, **kwargs):
        from decimal import Decimal, InvalidOperation
        from core.models import HistoricalYear, HistoricalMonth
        action = request.POST.get("action")

        def dec(k):
            return Decimal(str(request.POST.get(k) or "0").replace(",", ""))

        if action == "delete":
            HistoricalYear.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Historical year removed.")
            return redirect("historical_manage")

        if action == "delete_year_all":
            try:
                yr = int(request.POST.get("year"))
            except (TypeError, ValueError):
                return redirect("historical_manage")
            HistoricalMonth.objects.filter(year=yr).delete()
            HistoricalYear.objects.filter(year=yr).delete()
            messages.success(request, f"Deleted all historical data for {yr}.")
            return redirect("historical_manage")

        if action == "save_month":
            try:
                year = int(request.POST.get("year"))
                month = int(request.POST.get("month"))
                assert 1 <= month <= 12
            except (TypeError, ValueError, AssertionError):
                messages.error(request, "Enter a valid year and month (1–12).")
                return redirect("historical_manage")
            HistoricalMonth.objects.update_or_create(
                year=year, month=month, defaults=dict(
                    collection=dec("collection"), trust_fund=dec("trust_fund"),
                    expenditure=dec("expenditure")))
            self._recompute_year(year)
            messages.success(request, f"Saved {self.MONTHS[month]} {year}.")
            return redirect("historical_manage")

        if action == "delete_month":
            hm = HistoricalMonth.objects.filter(pk=request.POST.get("pk")).first()
            if hm:
                yr = hm.year; hm.delete(); self._recompute_year(yr)
                messages.success(request, "Month removed.")
            return redirect("historical_manage")

        if action == "import":
            return self._import(request)

        # save a whole-year figure by hand (only when there are no months for it)
        try:
            year = int(request.POST.get("year"))
            HistoricalYear.objects.update_or_create(
                year=year, defaults=dict(collection=dec("collection"),
                    trust_fund=dec("trust_fund"), expenditure=dec("expenditure"),
                    note=(request.POST.get("note") or "Entered manually")[:200]))
            messages.success(request, f"Saved historical figures for {year}.")
        except (TypeError, ValueError, InvalidOperation):
            messages.error(request, "Enter a valid year and numeric amounts.")
        return redirect("historical_manage")

    def _import(self, request):
        from decimal import Decimal, InvalidOperation
        import openpyxl
        from core.models import HistoricalMonth
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose an Excel file to import.")
            return redirect("historical_manage")
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:  # noqa: BLE001
            from core.utils import log_exception as _lx; _lx("historical import")
            messages.error(request, "That file couldn't be read as an Excel workbook.")
            return redirect("historical_manage")
        ws = wb["Monthly history"] if "Monthly history" in wb.sheetnames else wb.active
        n = 0; years = set()
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0 or row is None:
                continue
            try:
                year = int(row[0]); month = int(row[1])
                if not (1 <= month <= 12):
                    continue
                def d(v):
                    return Decimal(str(v or "0").replace(",", ""))
                HistoricalMonth.objects.update_or_create(
                    year=year, month=month, defaults=dict(
                        collection=d(row[2]), trust_fund=d(row[3]),
                        expenditure=d(row[4])))
                years.add(year); n += 1
            except (TypeError, ValueError, InvalidOperation, IndexError):
                continue
        for yr in years:
            self._recompute_year(yr)
        messages.success(request, f"Imported {n} monthly record(s) across "
                                  f"{len(years)} year(s). Yearly totals updated.")
        return redirect("historical_manage")


from reports.services.audit_trail import _audit_trace  # noqa: E402,F401


class AuditLogView(ReportAccessMixin, TemplateView):
    template_name = "reports/audit.html"

    def _models(self):
        from reports.services.audit_trail import audit_models
        return audit_models()

    def _collect(self, request, cap=1500):
        import datetime as dt
        from reports.services.audit_trail import audit_trail

        def _date(name):
            raw = request.GET.get(name)
            try:
                return dt.date.fromisoformat(raw) if raw else None
            except ValueError:
                return None
        d = audit_trail(_date("start"), _date("end"),
                        model=request.GET.get("model", ""),
                        user=request.GET.get("user", ""),
                        change_type=request.GET.get("type", ""),
                        q=request.GET.get("q", ""), cap=cap)
        return d["records"], d["users"]

    def get(self, request, *args, **kwargs):
        records, users = self._collect(request)
        if request.GET.get("export") == "csv":
            from reports.exports import csv_response
            header = ["When", "Record type", "Record ID", "Reference", "Amount",
                      "Change", "By", "Detail"]
            rows = [[r["when"].strftime("%Y-%m-%d %H:%M:%S"), r["model"],
                     r["pk"] or "", r["ref"], r["amount"] if r["amount"] is not None else "",
                     r["type"], r["user"], r["obj"]] for r in records]
            return csv_response("audit_log.csv", header, rows)

        from django.core.paginator import Paginator
        paginator = Paginator(records, 50)
        page = paginator.get_page(request.GET.get("page"))
        ctx = self.get_context_data(**kwargs)
        ctx.update({
            "page_obj": page, "records": page.object_list,
            "total": paginator.count,
            "models": list(self._models().keys()), "users": users,
            "f": {"model": request.GET.get("model", ""),
                  "user": request.GET.get("user", ""),
                  "type": request.GET.get("type", ""),
                  "q": request.GET.get("q", ""),
                  "start": request.GET.get("start", ""),
                  "end": request.GET.get("end", "")},
            "querystring": _qs_without(request, "page"),
        })
        return self.render_to_response(ctx)

def _qs_without(request, *drop):
    from urllib.parse import urlencode
    items = [(k, v) for k, v in request.GET.items() if k not in drop and v]
    return urlencode(items)

class MemberStatementView(PeriodMixin, TemplateView):
    template_name = "reports/member_statement.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        member = get_object_or_404(Member, pk=kwargs["pk"])
        # The same statement the member sees in the portal (D5): one service,
        # one template partial.
        from reports.services.member_giving import statement
        st = statement(member, ctx["start"], ctx["end"])
        ctx.update({"member": member, "st": st, "rows": st["by_fund"], "total": st["total"]})
        return ctx
