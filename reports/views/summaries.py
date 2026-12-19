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
