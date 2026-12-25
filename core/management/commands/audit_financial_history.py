"""Count records to verify before release. Never infer or rewrite a historical link."""
import json

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef, Q

from assets.models import DepreciationRun
from cashbook.models import Expense
from giving.models import Transaction
from ledger.models import JournalEntry
from loans.models import LoanTransaction
from tenants import context


def review_sets():
    kind = LoanTransaction.Kind
    receipt = Q(kind=kind.RECEIPT)
    paired = Q(kind__in=[kind.CONVERSION, kind.WRITE_OFF])
    missing_or_changed = Q()
    # A receipt has no expense, and vice versa. Separate subqueries keep
    # optional relationships from excluding each other's rows on a join.
    for applies, model, link in ((receipt, Transaction, "receipt_transaction_id"),
                                 (paired, Transaction, "income_transaction_id"),
                                 (~receipt, Expense, "expense_id")):
        matches = model.objects.filter(pk=OuterRef(link), amount=OuterRef("amount"),
                                       date=OuterRef("date"))
        missing_or_changed |= applies & ~Exists(matches)
    income_live = Q(Exists(Transaction.objects.active().filter(
        pk=OuterRef("income_transaction_id"), confirmed=True)))
    expense_live = Q(Exists(Expense.objects.filter(
        pk=OuterRef("expense_id"), status__in=[Expense.Status.APPROVED, Expense.Status.PAID])))
    bank_only = Transaction.objects.filter(
        Q(is_banking=True) | Q(channel=Transaction.Channel.BANK, manual_receipt=True))
    return {
        "loan_event_source_discrepancies": LoanTransaction.objects.filter(
            missing_or_changed | (paired & (income_live ^ expense_live))),
        "bank_only_rows_with_journals": bank_only.filter(pk__in=JournalEntry.objects.filter(
            source_type="transaction").values("source_id")),
        "posted_depreciation_missing_journal": DepreciationRun.objects.filter(
            status=DepreciationRun.Status.POSTED, total_charge__gt=0, journal__isnull=True),
        # These are populations requiring evidence, not proof of an error.
        "manual_bank_memos_to_check": Transaction.objects.active().filter(
            channel=Transaction.Channel.BANK, direction=Transaction.Direction.CREDIT,
            manual_receipt=True),
        "pending_recurring_petty_cash_to_check": Expense.objects.filter(
            recurring__isnull=False, paid_from_petty_cash=True, status=Expense.Status.PENDING),
    }


class Command(BaseCommand):
    help = "Read-only review of historic loan, bank, depreciation and petty-cash records."

    def add_arguments(self, parser):
        parser.add_argument("--sample", type=int, default=0,
                            help="Include up to this many local record IDs per category (maximum 100).")

    def handle(self, **options):
        if context.multi_church() and context.current() is None:
            raise CommandError("Select one church with manage.py church CODE audit_financial_history.")
        limit = options["sample"]
        if not 0 <= limit <= 100:
            raise CommandError("--sample must be between 0 and 100.")
        report = {}
        for key, records in review_sets().items():
            row = {"model": records.model._meta.label, "count": records.count()}
            if limit:
                row["sample_ids"] = list(records.order_by("pk").values_list("pk", flat=True)[:limit])
            report[key] = row
        self.stdout.write(json.dumps(report, indent=2))
