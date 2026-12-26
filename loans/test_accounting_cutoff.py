"""Cross-year financing must agree with both the journals and dated loan reports."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase

from cashbook.models import Expense
from core.roles import TREASURER
from departments.models import Department
from ledger.services import posting
from loans.models import Lender, Loan
from loans.services import corrections, loans as svc, reporting
from loans.test_posting import _lines


DEC = date(2026, 12, 31)
JAN = date(2027, 1, 1)


class LoanCutoffTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.user = User.objects.create_user("loans_cutoff")
        self.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.fund = Department.objects.create(name="Building", fund_type="LOCAL")
        self.loan = Loan.objects.create(
            lender=Lender.objects.create(name="Riverside SACCO"), fund=self.fund,
            loan_date=date(2026, 1, 1), interest_method="FLAT", interest_rate=D(10))

    def test_december_does_not_change_after_further_drawdown_and_closure(self):
        receipt = svc.record_receipt(self.loan, date=self.loan.loan_date, amount="1000.25", user=self.user)
        principal = svc.record_repayment(self.loan, date=DEC, amount="200.01", user=self.user)
        interest = svc.record_interest(self.loan, date=DEC, amount="9.99", user=self.user)
        original = reporting.loan_report("liability", as_of=DEC)
        svc.record_receipt(self.loan, date=JAN, amount="99.76", user=self.user)
        svc.record_repayment(self.loan, date=JAN, amount="900", user=self.user)
        Loan.objects.create(loan_date=JAN, fund=self.fund, lender=self.loan.lender)
        self.assertEqual(self.loan.status, Loan.Status.COMPLETED)
        for rebuild in (False, True):
            if rebuild:
                posting.rebuild()
            self.assertEqual(_lines("transaction", receipt.receipt_transaction_id), {
                "CASH": (D("1000.25"), 0), "LOANS_PAYABLE": (0, D("1000.25"))})
            self.assertEqual(_lines("expense", principal.expense_id), {
                "LOANS_PAYABLE": (D("200.01"), 0), "CASH": (0, D("200.01"))})
            self.assertEqual(_lines("expense", interest.expense_id), {
                "EXP_LOAN_INTEREST": (D("9.99"), 0), "CASH": (0, D("9.99"))})
            self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), D("790.25"))
            self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=JAN), D("-9.99"))
            dated = reporting.loan_report("liability", as_of=DEC, status=Loan.Status.ACTIVE)
            self.assertEqual(dated, original)
            self.assertEqual(dated["total_outstanding"], D("800.24"))
            self.assertEqual(dated["rows"][0]["received"], D("1000.25"))
            for report in (reporting.by_fund, reporting.by_lender):
                row, = report(as_of=DEC)
                self.assertEqual((row["count"], row["received"], row["repaid"], row["outstanding"]),
                                 (1, D("1000.25"), D("200.01"), D("800.24")))

    def test_status_in_repayment_and_interest_histories_uses_period_end(self):
        svc.record_receipt(self.loan, date=self.loan.loan_date, amount=100, user=self.user)
        svc.record_repayment(self.loan, date=DEC, amount=20, user=self.user)
        svc.record_interest(self.loan, date=DEC, amount="5.17", user=self.user)
        svc.record_repayment(self.loan, date=JAN, amount=80, user=self.user)
        for kind, due in (("repayments", D(20)), ("interest", D("5.17"))):
            with self.subTest(kind=kind):
                # The registry supplies today's date as as_of even for histories.
                filters = dict(start=DEC, end=DEC, as_of=JAN)
                active = reporting.loan_report(kind, status=Loan.Status.ACTIVE, **filters)
                self.assertEqual(active["total"], due)
                completed = reporting.loan_report(kind, status=Loan.Status.COMPLETED, **filters)
                self.assertEqual(completed["total"], 0)
        january = reporting.loan_report("repayments", start=JAN, end=JAN,
                                         status=Loan.Status.COMPLETED)
        self.assertEqual(january["total"], 80)

    def test_post_close_renegotiation_leaves_december_interest_and_maturity_intact(self):
        from core.models import FundCarryForward, YearEndClose
        from django.urls import reverse

        self.loan.maturity_date = date(2027, 6, 1)
        self.loan.save()
        svc.record_receipt(self.loan, date=self.loan.loan_date, amount=100, user=self.user)
        previous = reporting.loan_report("liability", as_of=DEC)
        close = YearEndClose.objects.create(year=2026, closed_by=self.user)
        FundCarryForward.objects.create(close=close, department=self.fund, closing_balance=100)
        self.client.force_login(self.user)
        response = self.client.post(reverse("loan_edit", args=[self.loan.pk]), {
            "lender": self.loan.lender_id, "loan_type": self.loan.loan_type,
            "fund": self.fund.pk, "status": self.loan.status, "principal_amount": "200",
            "interest_rate": "15.25", "interest_method": "SIMPLE",
            "loan_date": self.loan.loan_date, "maturity_date": "2029-06-01",
        })
        self.assertRedirects(response, reverse("loan_detail", args=[self.loan.pk]))
        self.assertEqual(reporting.loan_report("liability", as_of=DEC), previous)
        self.assertEqual(reporting.loan_report("maturity", as_of=DEC)["current_total"], 100)
        self.assertEqual(reporting.outstanding_liability(DEC)["current"], 100)
        self.assertEqual(reporting.outstanding_liability(JAN)["long_term"], 100)
        self.assertEqual(reporting.liability_schedule(as_of=JAN)[0]["interest_rate"], D("15.25"))
        close.delete()
        self.assertEqual(reporting.outstanding_liability(DEC)["long_term"], 100)

    def test_backdating_repayment_conversion_or_receipt_reversal_must_not_overdraw(self):
        first = svc.record_receipt(self.loan, date=DEC, amount=100, user=self.user)
        svc.record_repayment(self.loan, date=JAN, amount=80, user=self.user)
        svc.record_receipt(self.loan, date=date(2027, 1, 2), amount=100, user=self.user)
        self.assertTrue(corrections.transaction_reverse_refusal(first.receipt_transaction))
        for service in (svc.record_repayment, svc.write_off, svc.convert_to_donation):
            with self.assertRaises(ValidationError):
                service(self.loan, date=DEC, amount="20.01", user=self.user)
        with self.assertRaises(ValidationError):
            svc.record_repayment(self.loan, date=date(2026, 12, 30), amount=1, user=self.user)
        self.assertEqual(self.loan.outstanding_asof(DEC), 100)
        self.assertEqual(self.loan.outstanding_asof(JAN), 20)

    def test_pending_repayment_and_rejection_have_no_cash_effect(self):
        for amount in ("0.001", "NaN", "Infinity"):
            with self.assertRaises(ValidationError):
                svc.record_receipt(self.loan, date=DEC, amount=amount, user=self.user)
        svc.record_receipt(self.loan, date=DEC, amount=100, user=self.user)
        pending = svc.record_repayment(self.loan, date=DEC, amount=90, user=self.user, auto_approve=False)
        self.assertFalse(_lines("expense", pending.expense_id))
        paid = svc.record_repayment(self.loan, date=DEC, amount=20, user=self.user)
        self.assertTrue(corrections.expense_decision_refusal(pending.expense, "approve"))
        paid.expense.status = Expense.Status.REJECTED
        paid.expense.save()
        self.assertFalse(_lines("expense", paid.expense_id))
        self.assertIsNone(corrections.expense_decision_refusal(pending.expense, "approve"))
        self.assertEqual(self.loan.outstanding_asof(DEC), 100)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), 100)
