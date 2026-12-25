"""The platform's own billing reports, each downloadable to Excel."""
import datetime as dt
import io
from collections import Counter, defaultdict
from decimal import Decimal

from django.utils import timezone

from billing.models import Invoice, Payment
from tenants import licensing
from tenants.models import Church, Licence

ZERO = Decimal("0")


def matched_payments(start, today):
    """Use the same local calendar cutoffs for charts and payment methods."""
    first = timezone.make_aware(dt.datetime.combine(start, dt.time.min))
    through = timezone.make_aware(dt.datetime.combine(today, dt.time.max))
    return Payment.objects.using("control").filter(
        invoice__isnull=False, received_at__range=(first, through))


def income_by_month(months=12, today=None):
    today = today or timezone.localdate()
    # ``months`` calendar months, this one included
    index = today.year * 12 + (today.month - 1) - (max(1, months) - 1)
    start = dt.date(index // 12, index % 12 + 1, 1)
    totals = defaultdict(lambda: ZERO)
    for stamp, amount in matched_payments(start, today).values_list("received_at", "amount"):
        totals[timezone.localtime(stamp).strftime("%Y-%m")] += amount
    rows = []
    day = start
    while day <= today:
        key = day.strftime("%Y-%m")
        rows.append({"month": key, "received": totals.get(key, ZERO)})
        day = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return rows


def outstanding(today=None):
    today = today or timezone.localdate()
    rows = []
    for inv in (Invoice.objects.using("control").select_related("church")
                .filter(status__in=(Invoice.SENT, Invoice.PART_PAID))
                .exclude(issue_date__gt=today).order_by("due_date")):
        rows.append({"id": inv.pk, "invoice": inv.number, "church": inv.church.name,
                     "code": inv.church.code,
                     "issued": inv.issue_date, "due": inv.due_date, "total": inv.total,
                     "balance": inv.balance, "overdue": inv.is_overdue(today),
                     "days_overdue": max(0, (today - inv.due_date).days) if inv.due_date else 0})
    return rows


def _licences():
    return (Licence.objects.using("control").select_related("church", "plan")
            .filter(church__is_training=False).exclude(church__status=Church.ARCHIVED))


def ending(within=(30, 60, 90), today=None):
    today = today or timezone.localdate()
    rows = []
    for lic in _licences():
        info = licensing.info_from_licence(lic)
        if info.end is None or info.end < today:
            continue
        left = (info.end - today).days
        bucket = next((w for w in within if left <= w), None)
        if bucket is not None:
            rows.append({"church": lic.church.name, "code": lic.church.code,
                         "plan": info.plan_name,
                         "ends": info.end, "days_left": left, "within": bucket})
    return sorted(rows, key=lambda r: r["ends"])


def lapsed(today=None):
    today = today or timezone.localdate()
    rows = []
    for lic in _licences():
        info = licensing.info_from_licence(lic)
        state = info.state(today)
        if state in (licensing.GRACE, licensing.READONLY, licensing.SUSPENDED,
                     licensing.ARCHIVED):
            rows.append({"church": lic.church.name, "code": lic.church.code,
                         "state_key": state, "state": licensing.STATE_LABELS[state],
                         "ended": info.end, "days_since": (today - info.end).days})
    return sorted(rows, key=lambda r: r["ended"])


def per_plan_and_module():
    plans = Counter()
    modules = Counter()
    for lic in _licences():
        plans[lic.plan.name if lic.plan_id else "Custom"] += 1
        for key in lic.modules or ():
            modules[key] += 1
    from core.modules import BY_KEY
    return ([{"plan": k, "churches": v} for k, v in sorted(plans.items())],
            [{"module": BY_KEY[k].label if k in BY_KEY else k, "churches": v}
             for k, v in sorted(modules.items())])


def workbook(today=None):
    """Every report, one sheet each, as .xlsx bytes."""
    from openpyxl import Workbook
    today = today or timezone.localdate()
    wb = Workbook()
    wb.remove(wb.active)

    def sheet(title, rows, columns):
        ws = wb.create_sheet(title)
        ws.append([label for _key, label in columns])
        for row in rows:
            ws.append([row.get(key) for key, _label in columns])
        for i, (_key, label) in enumerate(columns, start=1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, len(label) + 4)

    sheet("Income by month", income_by_month(today=today),
          [("month", "Month"), ("received", "Received")])
    sheet("Outstanding", outstanding(today),
          [("invoice", "Invoice"), ("church", "Church"), ("issued", "Issued"),
           ("due", "Due"), ("total", "Total"), ("balance", "Balance"),
           ("overdue", "Overdue"), ("days_overdue", "Days overdue")])
    sheet("Ending soon", ending(today=today),
          [("church", "Church"), ("plan", "Plan"), ("ends", "Ends"),
           ("days_left", "Days left"), ("within", "Within (days)")])
    sheet("Grace and read-only", lapsed(today),
          [("church", "Church"), ("state", "State"), ("ended", "Ended"),
           ("days_since", "Days since")])
    plans, modules = per_plan_and_module()
    sheet("Per plan", plans, [("plan", "Plan"), ("churches", "Churches")])
    sheet("Per module", modules, [("module", "Module"), ("churches", "Churches")])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
