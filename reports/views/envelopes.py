"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from django.views.generic import TemplateView
from core.permissions import (ReportAccessMixin, TreasurerRequiredMixin,
                              RightRequiredMixin, ReportAccessMixin)
from ..exports import csv_response
import calendar
import datetime as dt
from ..services import envelope_reports
from core.utils import last_saturday as _last_saturday


class EnvelopeSabbathView(ReportAccessMixin, TemplateView):
    template_name = "reports/envelope_sabbath.html"

    def _date(self, request):
        raw = request.GET.get("date")
        try:
            return dt.date.fromisoformat(raw) if raw else _last_saturday()
        except ValueError:
            return _last_saturday()

    def get(self, request, *args, **kwargs):
        date = self._date(request)
        data = envelope_reports.sabbath_statement(date)
        if request.GET.get("export") == "csv":
            header = ["Receipt", "Contributor"] + [f.name for f in data["funds"]] + ["Total"]
            rows = []
            for r in data["rows"]:
                rows.append([r["envelope"].receipt_no, r["envelope"].contributor_name]
                            + [r["cells"].get(f.id, "") for f in data["funds"]]
                            + [r["total"]])
            rows.append(["", "TOTAL"] + [data["fund_totals"][f.id] for f in data["funds"]]
                        + [data["grand_total"]])
            return csv_response(f"envelopes_{date}.csv", header, rows)
        ctx = self.get_context_data(**kwargs)
        ctx["d"] = data
        ctx["date"] = date
        return self.render_to_response(ctx)


# The period parser and the signed Excel workbook are shared with the registry
# version of this report (reports/collection_reports.py); they live in
# reports.services.envelope_summary so both pages use one copy.
from ..services.envelope_summary import (  # noqa: E402,F401
    summary_period as _parse_summary_period,
    offering_summary_xlsx as _envelope_summary_xlsx)


class EnvelopeSummaryView(ReportAccessMixin, TemplateView):
    template_name = "reports/envelope_summary.html"

    def get(self, request, *args, **kwargs):
        from cashbook.models import RemittanceDeadline
        from core.models import SiteConfig

        period = _parse_summary_period(request)
        if period["mode"] == "range":
            data = envelope_reports.period_summary(period["start"], period["end"])
        else:
            data = envelope_reports.monthly_summary(period["year"], period["month"])

        export = request.GET.get("export")
        if export == "csv":
            header = (["Fund"]
                      + [s.strftime("%d %b") for s in data["saturdays"]]
                      + ["Total"])
            rows = [["— TRUST FUNDS —"]]
            for r in data["trust_rows"]:
                rows.append([r["fund"].name] + r["cols"] + [r["total"]])
            rows.append(["TOTAL TRUST FUNDS"] + data["trust_col_totals"]
                        + [data["trust_total"]])
            rows.append(["— LOCAL FUNDS —"])
            for r in data["local_rows"]:
                rows.append([r["fund"].name] + r["cols"] + [r["total"]])
            rows.append(["TOTAL LOCAL FUNDS"] + data["local_col_totals"]
                        + [data["local_total"]])
            stamp = (f"{period['start']:%Y%m%d}_{period['end']:%Y%m%d}"
                     if period["mode"] == "range"
                     else f"{period['year']}_{period['month']:02d}")
            return csv_response(f"offering_summary_{stamp}.csv", header, rows)

        if export == "xlsx":
            cfg = SiteConfig.get()
            return _envelope_summary_xlsx(
                data, period["label"],
                church=getattr(cfg, "church_name", "") or "",
                field_name=getattr(cfg, "field_name", "") or "Field",
                signatures={
                    "treasurer": getattr(cfg, "sig_treasurer", "") or "",
                    "pastor": getattr(cfg, "sig_pastor", "") or "",
                    "elder": getattr(cfg, "sig_elder", "") or "",
                })

        pending_periods = list(
            RemittanceDeadline.objects.filter(remitted=False)
            .order_by("year", "period_month", "deadline")[:24])

        ctx = self.get_context_data(**kwargs)
        ctx["d"] = data
        ctx["month_label"] = period["label"]
        ctx["year"], ctx["month"] = period["year"], period["month"]
        ctx["start"], ctx["end"] = period["start"], period["end"]
        ctx["period_mode"] = period["mode"]
        ctx["pending"] = period["pending"]
        ctx["pending_periods"] = pending_periods
        return self.render_to_response(ctx)
