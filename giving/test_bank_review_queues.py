"""Bank queue regressions using synthetic receipts, statement credits and debits."""
from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, PettyCashBankDeposit, PettyCashTopUp
from cashbook.services.treasury_position import petty_balance_asof
from core.models import PeriodLock
from departments.models import Department
from giving.models import Transaction
from giving.test_atomicity import _tr
from ledger.models import JournalEntry
from ledger.services import posting
from reports.services import balances, cash_reports


class BankReviewTests(TestCase):
    day = date(2026, 7, 1)
    form = {"kind": "banking", "deposit_amount": "1500.25",
            "deposit_reference": "Count 30 June / 42", "verified": "1"}

    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Local offering", fund_type="LOCAL")

    def line(self, **kwargs):
        return Transaction.objects.create(**{
            "date": self.day, "channel": "BANK", "direction": "CREDIT",
            "allocation_status": "REVIEW", "amount": Decimal("1500.25"),
            "raw_narration": "Counter deposit", **kwargs})

    def claim(self, txn, data=None):
        return self.client.post(reverse("queue_claim", args=[txn.pk]),
                                self.form if data is None else data)

    def test_deposit_after_month_end_keeps_one_receipt_and_one_bank_credit(self):
        posting.ensure_chart()
        counted = self.line(date=date(2026, 6, 30), channel="CASH",
                            allocation_status="MANUAL", department=self.fund)
        before = balances.bank_position()["system_balance"]
        deposit = self.line(core_ref="BANK-42", sabbath_confirm_pending=True)
        journals = JournalEntry.objects.filter(source_type="transaction")
        self.assertTrue(journals.filter(source_id=deposit.id).exists())
        self.assertRedirects(self.claim(deposit), reverse("queue"))
        deposit.refresh_from_db()
        self.assertTrue(deposit.is_banking and deposit.excluded_from_income)
        self.assertFalse(deposit.sabbath_confirm_pending)
        self.assertIsNone(deposit.department_id)
        self.assertEqual(deposit.allocation_status, "MANUAL")
        self.assertEqual(deposit.claimed_by, self.user)
        self.assertIn("Count 30 June / 42", deposit.history.first().history_change_reason)
        self.assertEqual((deposit.core_ref, deposit.raw_narration), ("BANK-42", "Counter deposit"))
        self.assertEqual(Transaction.objects.count(), 2)
        self.assertFalse(journals.filter(source_id=deposit.id).exists())
        self.assertTrue(journals.filter(source_id=counted.id).exists())
        self.assertEqual(balances.bank_position()["system_balance"] - before, counted.amount)
        self.assertEqual(balances.fund_balance(self.fund), counted.amount)
        self.assertEqual(balances.pending_receipts_total(), 0)
        self.assertEqual(Transaction.objects.signed_cash_total(), counted.amount)
        self.assertEqual(cash_reports.cash_book(counted.date, self.day)["closing"], counted.amount)
        self.assertEqual(cash_reports.income_expense_by_fund(self.day, self.day)["total_income"], 0)
        self.assertEqual(petty_balance_asof(self.day), 0)
        self.assertFalse(PettyCashBankDeposit.objects.exists())
        self.assertNotContains(self.client.get(reverse("queue_export")), "BANK-42")
        self.assertEqual(self.claim(deposit).status_code, 404)

    def test_deposit_reference_optional(self):
        txn = self.line()
        self.claim(txn, {**self.form, "deposit_reference": ""})
        txn.refresh_from_db()
        self.assertTrue(txn.is_banking)
        self.assertEqual(txn.history.first().history_change_reason, "Cash deposit already recorded")

    def test_deposit_needs_confirmation_and_open_period(self):
        txn = self.line()
        for changes in [{"verified": ""},
                        {"deposit_amount": "1500.24"}, {"deposit_reference": "x" * 81}]:
            self.claim(txn, {**self.form, **changes})
            txn.refresh_from_db()
            self.assertFalse(txn.is_banking)
        PeriodLock.objects.create(year=2026, month=7, locked_by=self.user)
        self.claim(txn)
        txn.refresh_from_db()
        self.assertEqual(txn.allocation_status, "REVIEW")
        self.assertFalse(txn.excluded_from_income)

    def test_ineligible_rows_are_unchanged(self):
        for fields in ({"channel": "CASH"}, {"direction": "DEBIT"}, {"manual_receipt": True},
                       {"processed_via_envelope": True}, {"is_reversal": True}, {"is_reversed": True},
                       {"department": self.fund}, {"confirmed": False}, {"excluded_from_income": True}):
            with self.subTest(fields=fields):
                txn = self.line(**fields)
                self.claim(txn)
                txn.refresh_from_db()
                self.assertFalse(txn.is_banking)
                self.assertEqual(txn.allocation_status, "REVIEW")

    def test_search_excludes_reversed_rows_and_totals_only_matches(self):
        for direction, route in (("CREDIT", "queue"), ("DEBIT", "debit_queue")):
            self.line(direction=direction, core_ref=direction + "-147")
            self.line(direction=direction, raw_narration="unrelated", amount=2)
            self.line(direction=direction, is_reversed=True)
            for term in ("-147", "counter deposit", "1,500.25"):
                page = self.client.get(reverse(route), {"q": term})
                self.assertEqual(page.context["queue_count"], 1)
                self.assertEqual(page.context["queue_amount"], Decimal("1500.25"))
                self.assertContains(page, direction + "-147")
                self.assertNotContains(page, "unrelated")
                if direction == "CREDIT":
                    self.assertContains(page, "Confirm cash deposit")
                else:
                    self.assertContains(page, "Choose how to treat this debit")
                    self.assertNotContains(page, "Confirm cash deposit")

    def test_debit_cannot_post_twice_or_against_nonbank_or_reversed_rows(self):
        for fields in ({}, {"channel": "CASH"}, {"is_reversed": True}, {"is_reversal": True}):
            txn = self.line(direction="DEBIT", **fields)
            url = reverse("debit_resolve", args=[txn.id])
            data = {"kind": "petty_cash"}
            if not fields:
                self.assertEqual(self.client.post(url, data).status_code, 302)
            self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertEqual(PettyCashTopUp.objects.count(), 1)

    def test_match_requires_exact_cents_and_keeps_existing_payment_date(self):
        txn = self.line(direction="DEBIT")
        paid = date(2026, 6, 30)
        expense = Expense.objects.create(date=paid, paid_date=paid, department=self.fund,
            description="Supplies", amount=Decimal("1500.24"), status="PAID", recorded_by=self.user)
        url = reverse("debit_resolve", args=[txn.id])
        data = {"kind": "match", "expense": [expense.id]}
        self.client.post(url, data)
        expense.refresh_from_db()
        self.assertIsNone(expense.bank_transaction_id)
        expense.amount = txn.amount
        expense.save()
        self.client.post(url, data)
        expense.refresh_from_db()
        self.assertEqual(expense.bank_transaction, txn)
        self.assertEqual(expense.paid_date, paid)
        self.assertEqual(Expense.objects.count(), 1)
