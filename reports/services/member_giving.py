"""A member's own giving, as one statement (D1, D5).

Used by both the office's member statement and the member portal's
"My giving", through one template partial, so the member's copy and the
office copy cannot disagree in figures or layout (recommendation #120c).
Figures come from the registry's income-credit definition.
"""
from decimal import Decimal

from django.db.models import Count, Sum

from core.metrics import income_credits


def gifts(member, start=None, end=None):
    return (income_credits(start, end).filter(member=member)
            .select_related("department").order_by("-date", "-id"))


def statement(member, start=None, end=None):
    qs = income_credits(start, end).filter(member=member)
    by_fund = list(qs.values("department__name")
                   .annotate(total=Sum("amount"), n=Count("id")).order_by("-total"))
    total = sum((r["total"] or Decimal(0) for r in by_fund), Decimal(0))
    return {"member": member, "start": start, "end": end, "by_fund": by_fund,
            "total": total, "count": sum(r["n"] for r in by_fund)}


def years(member):
    return sorted({d.year for d in income_credits().filter(member=member)
                   .dates("date", "year")}, reverse=True)


def household_statement(household, start=None, end=None):
    """A family's giving together (D4): the combined figures by fund, and each
    person's own total. Every gift stays credited to the person who gave it."""
    people = list(household.members.order_by("name"))
    qs = income_credits(start, end).filter(member__in=people)
    by_fund = list(qs.values("department__name")
                   .annotate(total=Sum("amount"), n=Count("id")).order_by("-total"))
    per_member = {r["member_id"]: r for r in
                  qs.values("member_id").annotate(total=Sum("amount"), n=Count("id"))}
    rows = [{"member": m, "total": (per_member.get(m.pk) or {}).get("total") or Decimal(0),
             "n": (per_member.get(m.pk) or {}).get("n") or 0} for m in people]
    total = sum((r["total"] or Decimal(0) for r in by_fund), Decimal(0))
    return {"household": household, "member": household, "start": start, "end": end,
            "by_fund": by_fund, "people": rows, "total": total,
            "count": sum(r["n"] for r in by_fund)}
