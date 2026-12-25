"""Regression tests for actual loan-entry paths and business controls."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from cashbook.services.treasury_position import petty_balance_asof
from core.models import PeriodLock, SiteConfig
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction
from ledger.services import posting
from loans.models import Lender, Loan, LoanTransaction
from loans.services import loans as svc


class LoanWorkflowAuditTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.tr = User.objects.create_user("audit_loan_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)
        self.d = dt.date.today()
        self.fund = Department.objects.create(name="Development", fund_type="LOCAL")
        self.lender = Lender.objects.create(name="ACME")
        self.loan = Loan.objects.create(lender=self.lender, fund=self.fund, loan_date=self.d,
                                        created_by=self.tr)
        cfg = SiteConfig.get()
        cfg.enforce_petty_float = True
        cfg.save()

    def _receipt(self, amount="1000", into_petty_cash=True):
        return svc.record_receipt(self.loan, date=self.d, amount=Decimal(amount),
                                  user=self.tr, into_petty_cash=into_petty_cash)

    def _post_money_out(self, url_name, amount):
        return self.client.post(reverse(url_name, args=[self.loan.pk]), {
            "date": self.d.isoformat(), "amount": amount, "method": "BANK",
            "paid_from": "PETTY",
        })

    def test_interest_from_petty_clears_the_float_not_the_bank(self):
        self._receipt()
        response = self._post_money_out("loan_interest", "200")
        self.assertEqual(response.status_code, 302)
        lt = self.loan.transactions.get(kind=LoanTransaction.Kind.INTEREST)
        self.assertTrue(lt.expense.paid_from_petty_cash)
        self.assertEqual(lt.expense.method, Expense.Method.CASH)
        self.assertEqual(petty_balance_asof(self.d), Decimal("800"))
        self.assertEqual(self.loan.outstanding_principal, Decimal("1000"))

    def test_repayment_cannot_overdraw_petty_float(self):
        self._receipt(into_petty_cash=False)
        response = self._post_money_out("loan_repay", "200")
        self.assertContains(response, "petty-cash float holds only")
        self.assertEqual(self.loan.outstanding_principal, Decimal("1000"))
        self.assertFalse(Expense.objects.filter(category=Expense.Category.LOAN_REPAYMENT).exists())

    def test_interest_cannot_overdraw_petty_float(self):
        self._receipt()
        response = self._post_money_out("loan_interest", "1001")
        self.assertContains(response, "petty-cash float holds only")
        self.assertEqual(petty_balance_asof(self.d), Decimal("1000"))
        self.assertFalse(Expense.objects.filter(category=Expense.Category.LOAN_INTEREST).exists())

    def test_stale_loan_snapshot_cannot_add_receipt_after_completion(self):
        self._receipt()
        stale = Loan.objects.get(pk=self.loan.pk)
        svc.record_repayment(self.loan, date=self.d, amount=Decimal("1000"), user=self.tr)
        with self.assertRaisesRegex(ValidationError, "can no longer be transacted on"):
            svc.record_receipt(stale, date=self.d, amount=Decimal("10"), user=self.tr)
        self.assertEqual(self.loan.received_total, Decimal("1000"))
        self.assertEqual(self.loan.outstanding_principal, Decimal("0"))

    def _review_credit(self, **overrides):
        fields = dict(date=self.d, channel=Transaction.Channel.BANK,
                      direction=Transaction.Direction.CREDIT, amount=Decimal("100"),
                      allocation_status=Transaction.Status.REVIEW, payer_name="NEW LENDER")
        fields.update(overrides)
        return Transaction.objects.create(**fields)

    def test_locked_bank_credit_adoption_leaves_no_new_lender_or_loan(self):
        txn = self._review_credit()
        PeriodLock.objects.create(year=self.d.year, month=self.d.month, locked_by=self.tr)
        response = self.client.post(reverse("loan_from_transaction", args=[txn.pk]), {
            "fund": self.fund.pk,
        })
        self.assertEqual(response.status_code, 302)
        txn.refresh_from_db()
        self.assertEqual(txn.allocation_status, Transaction.Status.REVIEW)
        self.assertEqual(Lender.objects.count(), 1)
        self.assertEqual(Loan.objects.count(), 1)
        self.assertFalse(LoanTransaction.objects.exists())

    def test_duplicate_adoption_cannot_create_empty_loan_on_other_fund(self):
        txn = self._review_credit()
        url = reverse("loan_from_transaction", args=[txn.pk])
        self.client.post(url, {"fund": self.fund.pk})
        other = Department.objects.create(name="Other", fund_type="LOCAL")
        self.client.post(url, {"fund": other.pk, "lender_name": "Another lender"})
        self.assertEqual(LoanTransaction.objects.count(), 1)
        self.assertFalse(Loan.objects.filter(fund=other).exists())
        self.assertFalse(Lender.objects.filter(name="Another lender").exists())

    def test_already_receipted_credit_cannot_be_reclassified_as_loan(self):
        txn = self._review_credit(manual_receipt=True)
        self.client.post(reverse("loan_from_transaction", args=[txn.pk]), {"fund": self.fund.pk})
        txn.refresh_from_db()
        self.assertTrue(txn.manual_receipt)
        self.assertFalse(txn.excluded_from_income)
        self.assertEqual(LoanTransaction.objects.count(), 0)
        self.assertEqual(Lender.objects.count(), 1)

    def test_existing_loan_cannot_be_returned_to_draft_or_moved_to_other_fund(self):
        self._receipt()
        other = Department.objects.create(name="Other", fund_type="LOCAL")
        response = self.client.post(reverse("loan_edit", args=[self.loan.pk]), {
            "lender": self.lender.pk, "loan_type": Loan.LoanType.INDIVIDUAL,
            "fund": other.pk, "interest_rate": "0", "interest_method": "NONE",
            "loan_date": self.d.isoformat(), "status": Loan.Status.DRAFT,
        })
        self.assertContains(response, "The fund cannot be changed")
        self.assertContains(response, "cannot be returned to draft")
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.fund_id, self.fund.pk)
        self.assertEqual(self.loan.status, Loan.Status.ACTIVE)

    def test_generic_transaction_edit_cannot_change_linked_loan_amount(self):
        event = self._receipt(into_petty_cash=False)
        txn = event.receipt_transaction
        response = self.client.post(reverse("transaction_edit", args=[txn.pk]), {
            "date": self.d.isoformat(), "channel": txn.channel, "direction": txn.direction,
            "department": self.fund.pk, "amount": "500", "reference": txn.reference,
            "payer_name": txn.payer_name, "allocation_status": txn.allocation_status,
        }, follow=True)
        self.assertContains(response, "belongs to loan")
        txn.refresh_from_db()
        self.assertEqual(txn.amount, Decimal("1000"))
        self.assertEqual(self.loan.outstanding_principal, Decimal("1000"))

    def test_petty_loan_receipt_cannot_be_reversed_without_its_float_leg(self):
        event = self._receipt()
        txn = event.receipt_transaction
        response = self.client.post(reverse("transaction_reverse", args=[txn.pk]), follow=True)
        self.assertContains(response, "both legs must be corrected together")
        txn.refresh_from_db()
        self.assertFalse(txn.is_reversed)
        self.assertEqual(petty_balance_asof(self.d), Decimal("1000"))

    def test_reversing_or_rejecting_one_retirement_leg_is_refused(self):
        self._receipt(into_petty_cash=False)
        event = svc.write_off(self.loan, date=self.d, amount=Decimal("1000"), user=self.tr)
        self.client.post(reverse("transaction_reverse", args=[event.income_transaction_id]))
        self.client.post(reverse("expense_approve", args=[event.expense_id]), {"action": "reject"})
        event.income_transaction.refresh_from_db()
        event.expense.refresh_from_db()
        self.assertFalse(event.income_transaction.is_reversed)
        self.assertEqual(event.expense.status, Expense.Status.PAID)
        self.assertEqual(self.loan.outstanding_principal, Decimal("0"))

    def test_rejecting_full_repayment_reopens_loan_immediately(self):
        self._receipt(into_petty_cash=False)
        event = svc.record_repayment(self.loan, date=self.d, amount=Decimal("1000"), user=self.tr)
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, Loan.Status.COMPLETED)
        self.client.post(reverse("expense_approve", args=[event.expense_id]), {"action": "reject"})
        self.loan.refresh_from_db()
        self.assertEqual(self.loan.status, Loan.Status.ACTIVE)
        self.assertEqual(self.loan.outstanding_principal, Decimal("1000"))

    def test_pending_principal_vouchers_cannot_both_overpay(self):
        self._receipt(into_petty_cash=False)
        first = svc.record_repayment(self.loan, date=self.d, amount=Decimal("800"), user=self.tr,
                                     auto_approve=False)
        second = svc.record_repayment(self.loan, date=self.d, amount=Decimal("800"), user=self.tr,
                                      auto_approve=False)
        self.client.post(reverse("expense_approve", args=[first.expense_id]), {"action": "approve"})
        response = self.client.post(reverse("expense_approve", args=[second.expense_id]),
                                    {"action": "approve"}, follow=True)
        self.assertContains(response, "more than the outstanding principal")
        second.expense.refresh_from_db()
        self.assertEqual(second.expense.status, Expense.Status.PENDING)
        self.assertEqual(self.loan.outstanding_principal, Decimal("200"))

    def test_linked_repayment_cannot_be_refunded_as_ordinary_expenditure(self):
        self._receipt(into_petty_cash=False)
        event = svc.record_repayment(self.loan, date=self.d, amount=Decimal("200"), user=self.tr)
        response = self.client.post(reverse("expense_refund", args=[event.expense_id]), {
            "date": self.d.isoformat(), "amount": "50", "method": "CASH"}, follow=True)
        self.assertContains(response, "loan correction rather than a generic expense refund")
        self.assertFalse(event.expense.refunds.exists())
