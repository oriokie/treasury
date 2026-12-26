"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from django.contrib import messages
from django.db import transaction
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
    """Every report and report page, grouped by the job it does (from
    reports.catalogue), with search and the user's starred reports first."""
    template_name = "reports/index.html"

    def get_context_data(self, **kwargs):
        from reports import catalogue
        ctx = super().get_context_data(**kwargs)
        ctx["groups"] = catalogue.for_user(self.request.user)
        ctx["report_count"] = sum(len(g["items"]) for g in ctx["groups"])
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
        from core.models import YearEndClose
        ctx["closed_years"] = set(YearEndClose.effective().values_list("year", flat=True))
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

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        from decimal import Decimal, InvalidOperation
        from core.models import HistoricalYear, HistoricalMonth, SiteConfig, YearEndClose
        action = request.POST.get("action")

        # Serialize comparison edits against the final year-end capture.
        # Resolve deletes from their actual records, never a posted year.
        SiteConfig.objects.select_for_update().get_or_create(pk=1)
        closed = set(YearEndClose.effective().values_list("year", flat=True))
        if action == "import":
            return self._import(request, closed)
        try:
            if action in ("delete", "delete_month"):
                model = HistoricalYear if action == "delete" else HistoricalMonth
                record = model.objects.filter(pk=int(request.POST.get("pk"))).first()
                if not record:
                    return redirect("historical_manage")
                year = record.year
            else:
                year = int(request.POST.get("year"))
        except (TypeError, ValueError):
            messages.error(request, "Select a valid year or historical record.")
            return redirect("historical_manage")
        if year in closed:
            messages.error(request, f"{year} was captured at year-end close and is read-only.")
            return redirect("historical_manage")

        def dec(k):
            return Decimal(str(request.POST.get(k) or "0").replace(",", ""))

        if action == "delete":
            record.delete()
            messages.success(request, "Historical year removed.")
            return redirect("historical_manage")

        if action == "delete_year_all":
            HistoricalMonth.objects.filter(year=year).delete()
            HistoricalYear.objects.filter(year=year).delete()
            messages.success(request, f"Deleted all historical data for {year}.")
            return redirect("historical_manage")

        if action == "save_month":
            try:
                month = int(request.POST.get("month"))
                if not 1 <= month <= 12:
                    raise ValueError
            except (TypeError, ValueError):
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
            record.delete()
            self._recompute_year(year)
            messages.success(request, "Month removed.")
            return redirect("historical_manage")

        # save a whole-year figure by hand (only when there are no months for it)
        try:
            HistoricalYear.objects.update_or_create(
                year=year, defaults=dict(collection=dec("collection"),
                    trust_fund=dec("trust_fund"), expenditure=dec("expenditure"),
                    note=(request.POST.get("note") or "Entered manually")[:200]))
            messages.success(request, f"Saved historical figures for {year}.")
        except (TypeError, ValueError, InvalidOperation):
            messages.error(request, "Enter a valid year and numeric amounts.")
        return redirect("historical_manage")

    def _import(self, request, closed):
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
        skipped = set()
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0 or row is None:
                continue
            try:
                year = int(row[0]); month = int(row[1])
                if not (1 <= month <= 12):
                    continue
                if year in closed:
                    skipped.add(year)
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
        if skipped:
            messages.warning(request, "Skipped closed years " + ", ".join(map(str, sorted(skipped))) + ".")
        if n or not skipped:
            messages.success(request, f"Imported {n} monthly record(s) across "
                                      f"{len(years)} year(s). Yearly totals updated.")
        return redirect("historical_manage")
