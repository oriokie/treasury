"""General Ledger health check — proactive integrity monitoring rather than
waiting to discover a problem during an audit. Every check here is read-only
and safe to run at any time; none of them modify data."""
from decimal import Decimal

from django.db.models import Sum, Count, Q

from ledger.models import Account, JournalEntry, JournalLine


def unbalanced_journals():
    """Malformed journal entries (unbalanced, incomplete or two-sided lines).
    Should always be empty — every posting path validates before writing (see
    UnbalancedEntryError in posting.py) — but a health check should verify it
    directly against the database rather than only trust the code path that's
    supposed to prevent it, in case of a manual edit, a bad migration, or a
    future bug."""
    # Start at the header, not the lines: a header left behind by a failed
    # insert has no line group and previously disappeared from this check.
    aggregates = (JournalEntry.objects.order_by().values("pk").annotate(
        d=Sum("lines__debit"), c=Sum("lines__credit"), n=Count("lines"),
        dual=Count("lines", filter=(~Q(lines__debit=0) & ~Q(lines__credit=0)))))
    bad = []
    cent = Decimal("0.01")
    for row in aggregates:
        # SQLite SUM may introduce floating-point artifacts even though every
        # stored line has two decimal places. Compare in persisted cents.
        d = (row["d"] or Decimal(0)).quantize(cent)
        c = (row["c"] or Decimal(0)).quantize(cent)
        if row["n"] < 2 or d != c or row["dual"]:
            bad.append({"entry_id": row["pk"], "debit": d, "credit": c,
                        "diff": d - c,
                        "reason": ("Fewer than two lines" if row["n"] < 2 else
                                   "Line with both debit and credit" if row["dual"] else
                                   "Debits differ from credits")})
    if bad:
        entries = JournalEntry.objects.in_bulk([row["entry_id"] for row in bad])
        for row in bad:
            row["entry"] = entries.get(row["entry_id"])
    return bad


def orphan_journals():
    """Journal entries whose source document no longer exists — the document
    was deleted through a path that didn't clean up its ledger postings (a
    hard delete outside the normal signal-driven flow, or leftover data from
    before a source document was removed some other way). Manual adjustment
    entries (source_type='manual') are excluded — they have no source
    document by design."""
    from giving.models import Transaction
    from cashbook.models import Expense, FundTransfer, ExpenseRefund
    lookups = {
        "transaction": Transaction, "expense": Expense,
        "transfer": FundTransfer, "refund": ExpenseRefund,
    }
    orphans = []
    for source_type, model in lookups.items():
        # .order_by(): the ids go into a set, so the model's default
        # date/id ordering only cost a sort of every entry (here and below).
        ids = set(JournalEntry.objects.filter(source_type=source_type)
                  .exclude(source_id=None).order_by()
                  .values_list("source_id", flat=True))
        if not ids:
            continue
        existing = set(model.objects.filter(pk__in=ids).order_by()
                       .values_list("pk", flat=True))
        missing = ids - existing
        if missing:
            orphans.extend(
                JournalEntry.objects.filter(source_type=source_type, source_id__in=missing)
                .prefetch_related("lines__account"))
    return orphans


def missing_source_documents():
    """Source documents that should have been posted (they meet post_*()'s own
    criteria) but have no journal entry at all — the opposite failure mode
    from an orphan: something that should be in the ledger silently isn't.
    A likely cause is data imported directly into the database, or a signal
    that didn't fire (e.g. a bulk .update()/.bulk_create() bypassing it)."""
    from giving.models import Transaction
    from cashbook.models import Expense
    missing = {"transactions": [], "expenses": []}
    posted_txn_ids = set(JournalEntry.objects.filter(source_type="transaction")
                         .order_by().values_list("source_id", flat=True))
    missing["transactions"] = list(
        Transaction.objects.filter(direction=Transaction.Direction.CREDIT, confirmed=True)
        # post_transaction() itself skips a reversed original or a reversal
        # contra-entry — by design, neither gets its own journal entry once
        # reversed — so without this exclusion these were flagged as
        # "missing" forever, surviving every rebuild, since rebuild()
        # correctly declines to post them too.
        .exclude(is_reversed=True).exclude(is_reversal=True)
        # The envelope or ExpenseRefund owns the cash posting for these
        # counterparts. Zero-amount documents don't generate a pair either.
        .exclude(channel=Transaction.Channel.BANK, manual_receipt=True)
        .exclude(is_banking=True)
        .exclude(excluded_from_income=True, expense_refund__isnull=False)
        .exclude(amount=0)
        .exclude(pk__in=posted_txn_ids).select_related("department")[:200])
    posted_exp_ids = set(JournalEntry.objects.filter(source_type="expense")
                        .order_by().values_list("source_id", flat=True))
    missing["expenses"] = list(
        Expense.objects.filter(status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
        .exclude(amount=0)
        .exclude(pk__in=posted_exp_ids).select_related("department")[:200])
    return missing


def duplicate_postings():
    """More than one journal entry posted for the same source document — every
    posting function deletes its prior entry before writing a new one, so this
    should never happen; catches it anyway in case of a race condition, a
    direct database insert, or a future bug in a new posting path."""
    dupes = (JournalEntry.objects.exclude(source_type="manual")
             .exclude(source_id=None)
             .values("source_type", "source_id")
             .annotate(n=Count("id")).filter(n__gt=1).order_by("-n"))
    out = []
    for d in dupes:
        entries = list(JournalEntry.objects.filter(
            source_type=d["source_type"], source_id=d["source_id"]))
        out.append({"source_type": d["source_type"], "source_id": d["source_id"],
                    "count": d["n"], "entries": entries})
    return out


def duplicate_references():
    """Bank-sourced receipts sharing the same M-Pesa/bank receipt number or
    Core Reference. core_ref and bank_receipt are unique at the database
    level, so true duplicates can't exist there — this instead flags the
    softer signal of the same mpesa_ref appearing on more than one
    Transaction, which the schema does NOT prevent (a split gift legitimately
    reuses one mpesa_ref across several rows) so these are for a human to
    check, not necessarily errors."""
    import re
    from giving.models import Transaction
    dupes = (Transaction.objects.exclude(mpesa_ref="").exclude(mpesa_ref__isnull=True)
             .values("mpesa_ref").annotate(n=Count("id")).filter(n__gt=1).order_by("-n"))
    out = []
    for d in dupes[:100]:
        rows = list(Transaction.objects.filter(mpesa_ref=d["mpesa_ref"])
                    .select_related("department"))
        # Prefer split_of relationships to core_ref heuristics. Follow chains
        # within this reference group, since a split part may itself be split.
        # Unlinked payments with no core_ref are not evidence of a split.
        links = {r.pk: r.split_of_id for r in rows if r.split_of_id}
        if links:
            def root(pk):
                seen = set()
                while pk in links:
                    if pk in seen:  # corrupt/cyclic link: do not clear the alert
                        return None
                    seen.add(pk)
                    pk = links[pk]
                return pk
            roots = {root(r.pk) for r in rows}
            likely_split = None not in roots and len(roots) == 1
        else:
            # Legacy rows predating split_of may still share a core_ref base.
            bases = {re.sub(r"(?:-S\d+)+$", "", r.core_ref) for r in rows if r.core_ref}
            likely_split = all(r.core_ref for r in rows) and len(bases) == 1
        out.append({"mpesa_ref": d["mpesa_ref"], "count": d["n"], "rows": rows,
                    "likely_split": likely_split})
    return out


def funds_out_of_balance(end=None):
    """Per fund, the balance per the fund-report engine vs the balance purely
    from posted ledger lines — see ledger.services.posting.fund_balance_from_ledger.
    Any non-zero difference means the ledger and the reports it's supposed to
    tie to have drifted apart for that fund."""
    from departments.models import Department
    from reports.services import balances
    from ledger.services import posting
    eng = {r["department"].id: r for r in balances.department_summary(None, end, consolidated=False)}
    # Closed funds can receive an already-approved batch, and a stray ledger
    # posting may exist without any engine activity. Check every fund.
    depts = list(Department.objects.all())
    gl_balances = posting.fund_balances_from_ledger_bulk([d.id for d in depts], end=end)
    out = []
    for d in depts:
        engine_bal = posting._stored_cents(eng.get(d.id, {}).get("closing"))
        gl_bal = gl_balances.get(d.id, Decimal(0))
        diff = engine_bal - gl_bal
        if diff != 0:
            out.append({"fund": d, "engine": engine_bal, "ledger": gl_bal, "diff": diff})
    return out


def run_health_check():
    """Everything in one call, for the admin dashboard."""
    from ledger.services import posting
    tb_rows, tb_totals = posting.trial_balance()
    eq = posting.accounting_equation()
    return {
        "trial_balance_rows": tb_rows,
        "trial_balance_totals": tb_totals,
        "trial_balance_balanced": tb_totals["debit"] == tb_totals["credit"],
        "accounting_equation": eq,
        "unbalanced_journals": unbalanced_journals(),
        "orphan_journals": orphan_journals(),
        "missing_source_documents": missing_source_documents(),
        "duplicate_postings": duplicate_postings(),
        "duplicate_references": duplicate_references(),
        "funds_out_of_balance": funds_out_of_balance(),
        "chart_ready": posting.chart_ready(),
    }
