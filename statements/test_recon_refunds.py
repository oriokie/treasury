"""Expense refunds on the bank reconciliation: the money is in the cash book,
in transit or in suspense, never in two of them and never in none."""
import datetime as dt
from decimal import Decimal

from django.urls import reverse

from cashbook.models import Expense
from cashbook.services.refunds import link_credit
from cashbook.test_refunds import RefundBase
from reports.services import balances
from statements.models import ReconciliationItem
from statements.views import REFUNDS_IN_TRANSIT_ITEM, start_reconciliation

JUNE = dt.date(2026, 6, 30)
JULY = dt.date(2026, 7, 31)
OPENING = Decimal("40000")
D = Decimal


class RefundReconciliationTests(RefundBase):
    """Two funds open with 20,000 each; the only expense is 5,000."""

    def _sheet(self, on, bank):
        return start_reconciliation(statement_date=on, bank_balance=D(bank), user=self.tr)

    def _open(self, rec):
        r = self.client.get(reverse("reconciliation_detail", args=[rec.pk]))
        rec.refresh_from_db()
        return r

    def test_matched_in_the_same_month_balances(self):
        link_credit(self._credit(), self.tr, expense=self.exp)
        self.assertTrue(self._sheet(JUNE, "35800").is_reconciled)

    def test_unmatched_refund_is_explained_and_matching_settles_it(self):
        refund = self._refund(method="BANK")
        txn = self._credit()
        rec = self._sheet(JUNE, "35800")
        self.assertEqual(rec.difference, D(-800))   # in the book and in suspense
        self.assertContains(self._open(rec), "Refunds with no bank credit matched")
        link_credit(txn, self.tr, refund=refund)
        self._open(rec)
        self.assertTrue(rec.is_reconciled)

    def test_refund_in_june_credited_in_july(self):
        refund = self._refund(method="BANK", day=dt.date(2026, 6, 28))
        rec = self._sheet(JUNE, "35000")
        self.assertEqual(rec.difference, D(-800))
        link_credit(self._credit(day=dt.date(2026, 7, 2)), self.tr, refund=refund)
        self._open(rec)
        self.assertTrue(rec.is_reconciled)
        self.assertEqual(rec.items.get(description=REFUNDS_IN_TRANSIT_ITEM).amount, D(800))
        self.assertTrue(self._sheet(JULY, "35800").is_reconciled)

    def test_a_sheet_settled_by_hand_stays_settled(self):
        refund = self._refund(method="BANK", day=dt.date(2026, 6, 28))
        rec = self._sheet(JUNE, "35000")
        ReconciliationItem.objects.create(
            reconciliation=rec, kind="IN_TRANSIT", description="Refund on its way",
            amount=D(800), effect="ADD")
        link_credit(self._credit(day=dt.date(2026, 7, 2)), self.tr, refund=refund)
        self._open(rec)
        self.assertTrue(rec.is_reconciled)

    def test_credited_in_june_refund_dated_july(self):
        refund = self._refund(method="BANK", day=dt.date(2026, 7, 2))
        txn = self._credit(day=dt.date(2026, 6, 29))
        rec = self._sheet(JUNE, "35800")
        self.assertTrue(rec.is_reconciled)
        link_credit(txn, self.tr, refund=refund)
        self._open(rec)
        self.assertTrue(rec.is_reconciled)
        self.assertEqual(balances.pending_receipts_total(JUNE), D(800))
        self.assertEqual(balances.pending_receipts_total(JULY), D(0))

    def test_expense_no_longer_approved_leaves_the_credit_in_suspense(self):
        link_credit(self._credit(), self.tr, expense=self.exp)
        Expense.objects.filter(pk=self.exp.pk).update(status="PENDING")
        self.assertEqual(balances.pending_receipts_total(JUNE), D(800))
        self.assertEqual(balances.pending_receipts_total(), D(800))

    def test_cash_back_into_the_petty_tin(self):
        self._refund(to_petty_cash=True)
        # 800 is in the tin, so the bank is 800 short of the cash book
        self.assertTrue(self._sheet(JUNE, "35000").is_reconciled)
