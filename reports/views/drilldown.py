"""The rows behind a report figure (F3)."""
from django.http import Http404
from django.views.generic import TemplateView

from reports.exports import csv_response
from departments.models import Department

from ._shared import PeriodMixin


class DrillDownView(PeriodMixin, TemplateView):
    template_name = "reports/drilldown.html"

    def _data(self, key):
        from reports.services import drilldown
        start, end = self.period()
        fund_id = self.request.GET.get("fund") or None
        if fund_id and not str(fund_id).isdigit():
            fund_id = None
        rollup = bool(self.request.GET.get("rollup"))
        try:
            label, rows, total = drilldown.rows(key, start, end, fund_id, rollup)
        except KeyError:
            raise Http404("Unknown figure")
        fund = Department.objects.filter(pk=fund_id).first() if fund_id else None
        return label, rows, total, fund, start, end

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") == "csv":
            label, rows, total, fund, start, end = self._data(kwargs["key"])
            return csv_response(
                f"{kwargs['key']}_{start}_{end}.csv",
                ["Date", "Kind", "Who / what", "Fund", "Reference", "Amount"],
                [(r["date"], r["kind"], r["what"], r["fund"], r["reference"], r["amount"])
                 for r in rows] + [("", "", "Total", "", "", total)])
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        label, rows, total, fund, start, end = self._data(kwargs["key"])
        ctx.update({"label": label, "rows": rows[:1000], "row_count": len(rows),
                    "total": total, "fund": fund, "key": kwargs["key"],
                    "back": self.request.GET.get("back") or ""})
        return ctx
