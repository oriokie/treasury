"""A fund's ledger and its giving by member — moved verbatim out of
``FundLedgerView`` / ``FundMembersView`` so the legacy pages and the registry
reports (``fund_ledger_v2``, ``fund_members_v2``) share one implementation.
Behaviour is unchanged."""
from decimal import Decimal

from django.db.models import Count, Sum

from cashbook.models import Expense
from giving.models import Transaction


def fund_ledger(dept, s, e):
    """The fund's cash ledger for [s, e]: brought-forward opening, every
    receipt / financing receipt / payment / refund / transfer with a running
    balance, the closing balance, and the sub-account (and development-group)
    roll-up with the combined figures for the fund and its sub-accounts."""
    # ALL confirmed, non-reversed credits — including excluded_from_income
    # rows (loan receipts, asset-disposal proceeds and other non-income
    # cash). The fund ledger is a CASH statement of the fund: that money
    # genuinely entered the fund and the fund's opening/closing balances
    # (brought_forward / department_summary / fund_balance) include it, so
    # omitting the rows made the ledger irreconcilable with its own closing
    # balance whenever a loan was received in the period. They are shown,
    # clearly labelled as financing, and remain excluded from every INCOME
    # report (total_income / Income & Expenditure), which is the correct
    # accounting split: cash yes, income no.
    receipts = (Transaction.objects.confirmed_credits().filter(
        department=dept, date__gte=s, date__lte=e).order_by("date"))
    payments = Expense.objects.filter(
        department=dept, date__gte=s, date__lte=e,
        status__in=[Expense.Status.APPROVED, Expense.Status.PAID]).order_by("date")
    entries = []
    for t in receipts:
        if t.excluded_from_income:
            base = t.payer_name or t.reference or "Receipt"
            entries.append({"date": t.date,
                            "desc": f"{base} — loan / financing receipt "
                                    "(not income)",
                            "credit": t.amount, "debit": None,
                            "src": "Financing", "ref_id": t.id})
        else:
            entries.append({"date": t.date,
                            "desc": t.payer_name or t.reference or "Receipt",
                            "credit": t.amount, "debit": None,
                            "src": "Receipt", "ref_id": t.id})
    for x in payments:
        entries.append({"date": x.date, "desc": x.description,
                        "credit": None, "debit": x.amount, "src": "Expense", "ref_id": x.id})
    # expense refunds are contra-entries: cash returned to the fund. The
    # fund's balances net them against expenses (expenses_by_department /
    # fund_balance), so the ledger must show them or its closing balance
    # cannot tie whenever a refund exists in the period.
    from cashbook.models import ExpenseRefund
    for rf in (ExpenseRefund.objects.filter(
            expense__department=dept, date__gte=s, date__lte=e,
            expense__status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
            .select_related("expense")):
        entries.append({"date": rf.date,
                        "desc": f"Refund — {rf.expense.description}",
                        "credit": rf.amount, "debit": None,
                        "src": "Refund", "ref_id": rf.id})
    from cashbook.models import FundTransfer
    for tr in FundTransfer.objects.filter(destination=dept, date__gte=s, date__lte=e):
        entries.append({"date": tr.date, "desc": f"Transfer from {tr.source.name}"
                        + (f" — {tr.reason}" if tr.reason else ""),
                        "credit": tr.amount, "debit": None, "src": "Transfer", "ref_id": tr.id})
    for tr in FundTransfer.objects.filter(source=dept, date__gte=s, date__lte=e):
        entries.append({"date": tr.date, "desc": f"Transfer to {tr.destination.name}"
                        + (f" — {tr.reason}" if tr.reason else ""),
                        "credit": None, "debit": tr.amount, "src": "Transfer", "ref_id": tr.id})
    entries.sort(key=lambda r: r["date"])
    # opening = founding opening_balance + all net movement before `s` (not
    # just the raw founding field), so a fund with real prior-period activity
    # shows its true brought-forward balance rather than zero.
    from reports.services.balances import brought_forward, brought_forward_map
    opening_bf = brought_forward(dept, s)
    running = opening_bf
    for en in entries:
        running += (en["credit"] or 0) - (en["debit"] or 0)
        en["balance"] = running
    out = {"department": dept, "entries": entries, "opening": opening_bf,
           "closing": running}

    # roll up any sub-accounts beneath this fund (two grouped queries, not 2/sub)
    subs = list(dept.subgroups.all())
    sub_ids = [x.id for x in subs]
    sub_rec = {r["department"]: (r["t"] or Decimal(0)) for r in
               Transaction.objects.filter(
                   department_id__in=sub_ids,
                   direction=Transaction.Direction.CREDIT,
                   date__gte=s, date__lte=e)
               .values("department").annotate(t=Sum("amount"))}
    sub_pay = {r["department"]: (r["t"] or Decimal(0)) for r in
               Expense.objects.filter(
                   department_id__in=sub_ids, date__gte=s, date__lte=e,
                   status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
               .values("department").annotate(t=Sum("amount"))}
    subs_rows = []
    sub_total = Decimal(0)
    sub_bf = brought_forward_map(sub_ids, s) if sub_ids else {}
    for sub in subs:
        r = sub_rec.get(sub.id, Decimal(0))
        p = sub_pay.get(sub.id, Decimal(0))
        opening = sub_bf.get(sub.id, Decimal(0))
        closing = opening + r - p
        subs_rows.append({"sub": sub, "opening": opening, "receipts": r,
                          "payments": p, "closing": closing})
        sub_total += closing
    subs_rows.sort(key=lambda x: x["closing"], reverse=True)   # largest balance first
    subs = subs_rows

    # development groups are sub-accounts of the Development fund (one query)
    from departments.models import DevelopmentGroup
    dev_rows = []
    if dept.name.lower() == "development":
        dev_map = {r["dev_group"]: (r["t"] or Decimal(0)) for r in
                   Transaction.objects.filter(
                       dev_group__isnull=False,
                       direction=Transaction.Direction.CREDIT,
                       date__gte=s, date__lte=e)
                   .values("dev_group").annotate(t=Sum("amount"))}
        for grp in DevelopmentGroup.objects.filter(active=True):
            r = dev_map.get(grp.id, Decimal(0))
            dev_rows.append({"group": grp, "receipts": r})
            sub_total += r
        dev_rows.sort(key=lambda x: x["receipts"], reverse=True)
    out["dev_rows"] = dev_rows
    out["subgroups"] = subs
    out["subgroup_total"] = sub_total
    out["combined_closing"] = running + sub_total

    # combined (parent + sub-accounts) figures for the top cards, since the
    # sub-accounts are part of the parent fund.
    parent_receipts = sum((en["credit"] or Decimal(0)) for en in entries)
    parent_payments = sum((en["debit"] or Decimal(0)) for en in entries)
    sub_receipts_total = sum(sub_rec.values(), Decimal(0)) + sum(
        (r["receipts"] for r in dev_rows), Decimal(0))
    sub_payments_total = sum(sub_pay.values(), Decimal(0))
    sub_opening_total = sum((r["opening"] for r in subs_rows), Decimal(0))
    out["has_subaccounts"] = bool(subs_rows or dev_rows)
    out["combined_opening"] = opening_bf + sub_opening_total
    out["combined_receipts"] = parent_receipts + sub_receipts_total
    out["combined_payments"] = parent_payments + sub_payments_total
    out["parent"] = dept.parent
    # collection-only funds never take expenses/payments; hide that column in
    # the sub-accounts table when this fund and every sub-account shown are
    # collection-only, so the summary reads opening/receipts/closing only.
    _cols = [dept] + [r["sub"] for r in subs_rows]
    out["sub_show_payments"] = not all(
        getattr(d, "collection_only", False) for d in _cols) if _cols else True
    return out


def fund_and_descendant_ids(dept):
    """The fund itself plus every descendant sub-account."""
    ids, frontier = {dept.id}, [dept]
    while frontier:
        nxt = []
        for d in frontier:
            for sub in d.subgroups.all():
                if sub.id not in ids:
                    ids.add(sub.id); nxt.append(sub)
        frontier = nxt
    return ids


def fund_giving_by_member(dept, s, e):
    """Income credits to the fund and all its sub-accounts for [s, e], grouped
    by member (or by payer name when no member is linked), largest first,
    with loose / unnamed giving totalled separately."""
    fund_ids = fund_and_descendant_ids(dept)
    qs = (Transaction.objects.confirmed_credits().filter(
        department_id__in=fund_ids, date__gte=s, date__lte=e,
        excluded_from_income=False))
    # group by member (named) and, separately, anonymous/loose giving
    rows = {}
    anon_total, anon_count = Decimal(0), 0
    for r in (qs.values("member", "member__name", "payer_name")
                .annotate(total=Sum("amount"), n=Count("id"))):
        mid = r["member"]
        if mid:
            key, name = mid, r["member__name"]
        elif (r["payer_name"] or "").strip():
            key, name = f"p:{r['payer_name'].strip().lower()}", r["payer_name"].strip()
        else:
            anon_total += r["total"] or Decimal(0); anon_count += r["n"]; continue
        if key in rows:
            rows[key]["total"] += r["total"] or Decimal(0)
            rows[key]["n"] += r["n"]
        else:
            rows[key] = {"member_id": mid, "name": name,
                         "total": r["total"] or Decimal(0), "n": r["n"]}
    members = sorted(rows.values(), key=lambda x: x["total"], reverse=True)
    named_total = sum((m["total"] for m in members), Decimal(0))
    return {
        "department": dept, "members": members,
        "named_total": named_total, "anon_total": anon_total,
        "anon_count": anon_count, "grand_total": named_total + anon_total,
        "giver_count": len(members), "subaccount_count": len(fund_ids) - 1,
    }
