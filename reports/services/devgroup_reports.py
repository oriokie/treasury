"""Development-group report figures shared by the legacy pages and the
registry reports (``dev_groups_v2``, ``dev_group_members_v2``).

Moved verbatim from ``reports/views/dev_groups.py``: the unassigned
development-contribution queue (previously written out twice) and the
detailed all-groups workbook. Behaviour is unchanged."""
import io
from decimal import Decimal

from django.db.models import Sum


def unassigned_credits():
    """Development contributions on a Development fund with no group yet.
    Loan financing on a Development fund is NOT a member development
    contribution, so it is kept out of the queue and every dev-group figure."""
    from departments.models import Department
    from giving.models import Transaction
    return (Transaction.objects.active()
            .filter(direction=Transaction.Direction.CREDIT, confirmed=True,
                    department__category=Department.Category.DEVELOPMENT,
                    dev_group__isnull=True,
                    excluded_from_income=False))


def unassigned_summary():
    """{count, total} of the unassigned development contributions."""
    qs = unassigned_credits()
    return {"count": qs.count(),
            "total": qs.aggregate(t=Sum("amount"))["t"] or Decimal(0)}


def detailed_workbook(start=None, end=None):
    """One workbook for all development groups: a summary sheet plus a
    per-group sheet of member contributions (the Dev groups Excel download).
    Returns the .xlsx bytes."""
    import openpyxl
    from departments.models import DevelopmentGroup
    from reports.services import balances
    wb = openpyxl.Workbook()
    summary = wb.active
    summary.title = "Summary"
    summary.append(["Group", "Leader", "Email", "Collected", "Target",
                    "Balance", "% complete"])
    progress = {p["group"].id: p for p in balances.dev_group_progress(start, end)}
    for g in DevelopmentGroup.objects.filter(active=True):
        pr = progress.get(g.id, {})
        summary.append([g.label, g.leader_name, g.leader_email,
                        float(pr.get("collected", 0)),
                        float(pr.get("target", 0) or 0),
                        float(pr.get("balance", 0)), pr.get("pct", 0)])
        data = balances.dev_group_members(g, start, end)
        title = ("G%d" % g.number)[:28]
        ws = wb.create_sheet(title=title)
        ws.append([g.label + (" — " + g.leader_name if g.leader_name else "")])
        ws.append(["Member", "Phone", "Contributions", "Total"])
        for r in data["rows"]:
            ws.append([r["name"], r["phone"], r["count"], float(r["total"])])
        ws.append(["TOTAL", "", "", float(data["total"])])
    buf = io.BytesIO()
    from reports.exports import literalize_report_workbook
    literalize_report_workbook(wb)
    wb.save(buf)
    return buf.getvalue()


DETAILED_FILENAME = "development_groups_detailed.xlsx"
