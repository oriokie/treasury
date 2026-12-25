"""Historical exceptions stay unchanged pending review of the original documents."""
import datetime as dt
import io
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command, CommandError
from django.test import TestCase

from cashbook.models import Expense, RecurringExpense
from departments.models import Department
from giving.models import Transaction
from loans.models import Lender, Loan, LoanTransaction


class FinancialHistoryReviewTests(TestCase):
    def report(self, **options):
        output = io.StringIO()
        call_command("audit_financial_history", stdout=output, **options)
        return json.loads(output.getvalue())

    def test_changed_or_missing_loan_source_is_counted_without_correction(self):
        day = dt.date(2026, 5, 8)
        fund = Department.objects.create(name="Review project")
        loan = Loan.objects.create(lender=Lender.objects.create(name="Test lender"),
                                   fund=fund, loan_date=day)
        receipt = Transaction.objects.create(amount=100, date=day, department=fund,
            channel="BANK", excluded_from_income=True, allocation_status="MANUAL")
        event = LoanTransaction.objects.create(loan=loan, kind="RECEIPT", amount=100,
            date=day, receipt_transaction=receipt)
        key = "loan_event_source_discrepancies"
        self.assertEqual(self.report()[key], {"count": 0, "model": "loans.LoanTransaction"})
        LoanTransaction.objects.filter(pk=event.pk).update(amount=99)
        self.assertEqual(self.report(sample=2)[key]["sample_ids"], [event.pk])
        event.refresh_from_db()
        self.assertEqual(event.amount, 99)
        LoanTransaction.objects.filter(pk=event.pk).update(receipt_transaction=None)
        self.assertEqual(self.report()[key]["count"], 1)

    def test_memos_are_candidates_only_and_no_identifiers_are_printed_by_default(self):
        t = Transaction.objects.create(amount=100, date=dt.date(2026, 5, 8),
            channel="BANK", manual_receipt=True, allocation_status="MANUAL")
        key = "manual_bank_memos_to_check"
        self.assertEqual(self.report()[key], {"count": 1, "model": "giving.Transaction"})
        self.assertEqual(self.report(sample=1)[key]["sample_ids"], [t.pk])
        self.assertTrue(Transaction.objects.get(pk=t.pk).manual_receipt)

    def test_shared_installation_needs_a_selected_church(self):
        with patch("tenants.context.multi_church", return_value=True), self.assertRaises(CommandError):
            self.report()

    def test_paired_retirement_needs_two_effective_legs_and_petty_cash_is_separate(self):
        day = dt.date(2026, 5, 8)
        fund = Department.objects.create(name="Loan review")
        user = User.objects.create_user("history-review")
        loan = Loan.objects.create(lender=Lender.objects.create(name="Example lender"),
                                   fund=fund, loan_date=day)
        income = Transaction.objects.create(amount=100, date=day, department=fund,
            channel="BANK", allocation_status="MANUAL", confirmed=True)
        voucher = Expense.objects.create(amount=100, date=day, department=fund,
            description="Conversion", recorded_by=user, status=Expense.Status.APPROVED)
        LoanTransaction.objects.create(loan=loan, kind=LoanTransaction.Kind.CONVERSION,
            amount=100, date=day, income_transaction=income, expense=voucher)
        key = "loan_event_source_discrepancies"
        self.assertEqual(self.report()[key]["count"], 0)
        Expense.objects.filter(pk=voucher.pk).update(status=Expense.Status.PENDING)
        self.assertEqual(self.report()[key]["count"], 1)
        schedule = RecurringExpense.objects.create(description="Travel", department=fund,
            amount=20, created_by=user, start_date=day, paid_from_petty_cash=True)
        pending = Expense.objects.create(description="Travel", date=day, department=fund,
            amount=20, recorded_by=user, paid_from_petty_cash=True, recurring=schedule, status=Expense.Status.PENDING)
        ids = self.report(sample=10)["pending_recurring_petty_cash_to_check"]["sample_ids"]
        self.assertEqual(ids, [pending.pk])
