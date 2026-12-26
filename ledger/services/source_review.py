"""Read-only checks against the vouchers behind cash and fund movements.

The trial balance cannot detect a wrong posting date, wrong fund or a credit
to the wrong account. Compare each side to the current source, without ever
reposting, manufacturing an account or changing a closed period.
"""
from collections import Counter
from itertools import groupby

from django.db.models import Exists, OuterRef

from ledger.models import JournalEntry, JournalLine


def documents():
    from assets.models import Acquisition, DepreciationRun, FixedAsset
    from cashbook.models import Expense, ExpenseRefund, FundTransfer
    from .receipts import postable_receipts

    active = (Expense.Status.APPROVED, Expense.Status.PAID)
    return {
        "transaction": postable_receipts(),
        "expense": Expense.objects.filter(status__in=active).exclude(amount=0),
        "refund": ExpenseRefund.objects.filter(expense__status__in=active).exclude(amount=0),
        # Reversals use a second transfer with the funds exchanged. Both post.
        "transfer": FundTransfer.objects.exclude(amount=0),
        "asset_acq": Acquisition.objects.filter(source=Acquisition.Source.DONATION).exclude(amount=0),
        "asset_depr": DepreciationRun.objects.exclude(status=DepreciationRun.Status.DRAFT)
        .exclude(total_charge=0),
        "asset_disposal": FixedAsset.objects.filter(disposed=True, disposed_on__isnull=False)
        .exclude(cost=0, disposal_proceeds=0),
    }


def missing():
    groups = {}
    for kind, sources in documents().items():
        entries = JournalEntry.objects.filter(source_type=kind, source_id=OuterRef("pk"))
        if kind in ("expense", "transaction"):
            sources = sources.select_related("department")
        key = {"asset_acq": "donations", "asset_depr": "depreciation",
               "asset_disposal": "disposals"}.get(kind, kind + "s")
        groups[key] = list(sources.filter(~Exists(entries)).order_by("pk")[:200])
    return groups


def _pair(debit, credit, amount, fund, other=None):
    if other is None:
        other = fund
    if amount < 0:
        return _pair(credit, debit, -amount, other, fund)
    return Counter(((debit, fund, amount, 0), (credit, other, 0, amount)))


def _voucher_account(doc):
    from cashbook.models import Expense
    if doc.category == Expense.Category.REMITTANCE:
        return "TRUST_PAYABLE"
    if doc.category == Expense.Category.LOAN_REPAYMENT:
        return "LOANS_PAYABLE"
    if doc.expenditure_type == Expense.ExpenditureType.CAPITAL:
        return "FIXED_ASSETS" if doc.capitalized_asset_id else "CWIP"
    return "EXP_" + doc.category


def _expected(kind, doc):
    from ledger.services import posting
    if kind == "transfer":
        return _pair("ACCUM_FUNDS", "ACCUM_FUNDS", doc.amount, doc.source_id, doc.destination_id)
    if kind == "expense":
        return _pair(_voucher_account(doc), "CASH", doc.amount, doc.department_id)
    if kind == "refund":
        return _pair("CASH", _voucher_account(doc.expense), doc.amount, doc.expense.department_id)
    if getattr(doc, "loan_receipt", None) is not None:
        key = "LOANS_PAYABLE"
    elif doc.department_id:
        key = ("TRUST_PAYABLE" if posting._is_trust(doc.department)
               else posting._income_key_for(doc.department))
    elif doc.channel == "BANK" and not doc.excluded_from_income and not doc.processed_via_envelope:
        key = "UNALLOCATED_RECEIPTS"
    else:
        key = "INC_OTHER"
    return _pair("CASH", key, doc.amount, doc.department_id)


def _check_pair(date, expected, rows):
    if not expected:
        return "Source no longer qualifies for posting"
    if rows[0][3] != date:
        return f"Posting date differs from source date {date:%d %b %Y}"
    actual = Counter(r[4:] for r in rows)
    if actual == expected:
        return None
    if Counter(line[0] for line in actual.elements()) != Counter(line[0] for line in expected.elements()):
        return "Account differs from current mapping. Expected " + " and ".join(
            line[0] for line in expected)
    if Counter(line[:2] for line in actual.elements()) != Counter(line[:2] for line in expected.elements()):
        return "Fund differs from the source record"
    return "Debit, credit or amount differs from the source record"


def _differences():
    # Stream in source-key order. No per-document lookups, and only one
    # document and its lines are retained at once. Missing headers and
    # duplicate postings have separate checks.
    from departments.models import Department
    from ledger.services import posting

    for kind, qs in documents().items():
        if kind not in ("transaction", "expense", "refund", "transfer"):
            continue
        qs = qs.select_related(None)
        if kind == "transaction":
            qs = qs.select_related("department", "loan_receipt").only(
                "date", "amount", "channel", "processed_via_envelope", "excluded_from_income",
                "department__fund_type", "department__income_account", "department__name",
                "loan_receipt__id")
        elif kind == "refund":
            qs = qs.select_related("expense").only(
                "date", "amount", "expense__category", "expense__expenditure_type",
                "expense__capitalized_asset_id", "expense__department_id")
        elif kind == "expense":
            qs = qs.only("date", "amount", "category", "expenditure_type",
                         "capitalized_asset_id", "department_id")
        else:
            qs = qs.only("date", "amount", "source_id", "destination_id")

        sources = qs.order_by("pk").iterator(chunk_size=1000)
        doc = next(sources, None)
        lines = (JournalLine.objects.filter(entry__source_type=kind, entry__source_id__isnull=False)
                 .order_by("entry__source_id", "entry_id").values_list(
                     "entry__source_id", "entry_id", "entry__number", "entry__date",
                     "account__system_key", "department_id", "debit", "credit"))
        for (pk, entry_id), items in groupby(lines.iterator(), key=lambda row: row[:2]):
            while doc and doc.pk < pk:
                doc = next(sources, None)
            rows = list(items)
            expected = _expected(kind, doc) if doc and doc.pk == pk else None
            reason = _check_pair(doc.date if expected else None, expected, rows)
            if reason:
                yield {"kind": kind, "source": pk, "number": rows[0][2] or entry_id,
                       "date": rows[0][3], "reason": reason}

    expected = Counter()
    for fund in Department.objects.select_related(None).exclude(opening_balance=0).only("opening_balance", "fund_type"):
        if fund.opening_balance:
            key = "TRUST_PAYABLE" if posting._is_trust(fund) else "ACCUM_FUNDS"
            expected.update(_pair("CASH", key, fund.opening_balance, fund.pk))
    openings = JournalEntry.objects.filter(source_type="opening")
    actual = Counter(JournalLine.objects.filter(entry__in=openings).order_by().values_list(
        "account__system_key", "department_id", "debit", "credit"))
    if actual != expected or openings.count() > 1:
        yield {"kind": "opening", "source": None, "number": "Opening",
               "reason": "Compare founding amounts and fund types with the opening journal."}


def compare_sources():
    result = {"count": 0, "rows": []}
    for row in _differences():
        result["count"] += 1
        if len(result["rows"]) < 200:
            result["rows"].append(row)
    return result
