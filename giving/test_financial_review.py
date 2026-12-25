"""Financial invariants missing from the December audit regressions.

Run against synthetic data with Django's test runner. The simulated write
failure is intentional. The caller must leave source records and cash aligned.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from assets.models import FixedAsset
from assets.services import runs
from core.models import SiteConfig
from departments.models import Department
from envelopes.models import Envelope
from envelopes.services.posting import _save_envelope
from giving.models import Transaction
from giving.test_atomicity import _tr
from ledger.models import JournalEntry, JournalLine
from ledger.services import health, posting
from reports.services import cash_reports
from statements.services import exceptions_intake
from statements.test_exceptions_intake import DispositionFixture, TODAY


class FinancialReviewTests(TestCase):
    day = date(2026, 6, 6)

    def setUp(self):
        self.fund = Department.objects.create(name="Review fund", fund_type="LOCAL")
        self.user = _tr()
        self.client.force_login(self.user)
        posting.ensure_chart()

    def receipt(self, **changes):
        data = dict(date=self.day, channel="BANK", department=self.fund,
                    direction="CREDIT", amount=Decimal("100"),
                    allocation_status="MANUAL", confirmed=True)
        data.update(changes)
        return Transaction.objects.create(**data)

    def envelope(self):
        other = Department.objects.create(name="Other fund", fund_type="LOCAL")
        with patch("envelopes.services.posting.send_receipt_sms"):
            return _save_envelope(
                date=self.day, name="Example", receipt="REV001", channel="CASH",
                lines=[(self.fund, Decimal("60")), (other, Decimal("40"))],
                member=None, user=self.user, cfg=SiteConfig.get())

    def check_envelope(self, bulk):
        envelope = self.envelope()
        line = envelope.lines.get(department=self.fund).transaction
        before = Transaction.objects.signed_cash_total()
        self.assertEqual(before, 100)
        if bulk:
            response = self.client.post(reverse("transaction_bulk_reverse"), {
                "ids": [line.pk], "action": "send_to_review"})
        else:
            response = self.client.post(
                reverse("transaction_send_to_review", args=[line.pk]), {})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Transaction.objects.signed_cash_total(), before)
        replacement = Transaction.objects.active().get(allocation_status="REVIEW")
        self.assertEqual((replacement.channel, replacement.amount), ("ENVELOPE", before))
        self.assertFalse(Envelope.objects.filter(pk=envelope.pk).exists())

    def test_one_envelope_line_sent_to_review_preserves_total(self):
        self.check_envelope(bulk=False)

    def test_bulk_send_to_review_preserves_envelope_total(self):
        self.check_envelope(bulk=True)

    def test_failed_replacement_restores_receipt_and_both_funds(self):
        envelope = self.envelope()
        lines = list(envelope.linked_transactions)
        create = Transaction.objects.create

        def fail_replacement(**values):
            if values.get("allocation_status") == "REVIEW":
                raise RuntimeError("replacement unavailable")
            return create(**values)

        with patch.object(Transaction.objects, "create", side_effect=fail_replacement):
            with self.assertRaisesRegex(RuntimeError, "replacement unavailable"):
                self.client.post(reverse("transaction_send_to_review", args=[lines[0].pk]))
        self.assertEqual(Envelope.objects.get(pk=envelope.pk).lines.count(), 2)
        self.assertEqual(Transaction.objects.active().count(), 2)
        self.assertFalse(Transaction.objects.filter(is_reversal=True).exists())
        self.assertEqual(Transaction.objects.signed_cash_total(), 100)
        self.assertEqual(health.funds_out_of_balance(), [])

    def test_bulk_selection_deduplicates_only_real_envelope_links(self):
        envelope = self.envelope()
        unrelated = self.receipt(channel="ENVELOPE", reference="envelope REV001")
        self.client.post(reverse("transaction_bulk_reverse"), {
            "ids": [t.pk for t in envelope.linked_transactions], "action": "send_to_review"})
        unrelated.refresh_from_db()
        self.assertFalse(unrelated.is_reversed)
        self.assertEqual(Transaction.objects.active().get(allocation_status="REVIEW").amount, 100)
        self.assertEqual(Transaction.objects.signed_cash_total(), 200)

    def test_allocation_repost_failure_leaves_both_books_aligned(self):
        txns = [self.receipt(amount=Decimal("20"), department=None,
                             allocation_status="REVIEW") for _ in range(2)]
        insert = JournalLine.objects.bulk_create
        attempts = 0

        def fail_second(lines, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise RuntimeError("simulated second journal write failure")
            return insert(lines, *args, **kwargs)

        with patch.object(JournalLine.objects, "bulk_create", side_effect=fail_second), \
                patch("core.utils.log_exception") as logged:
            response = self.client.post(reverse("queue_bulk_allocate"), {
                "txn": [t.pk for t in txns], "department": self.fund.pk})
        self.assertEqual(response.status_code, 302)
        logged.assert_called_once()
        self.assertEqual(attempts, 2)
        self.assertEqual(health.funds_out_of_balance(), [])
        self.assertEqual(Transaction.objects.filter(allocation_status="REVIEW").count(), 2)

    def test_rebuild_relinks_posted_depreciation_voucher(self):
        FixedAsset.objects.create(
            name="Computer", acquired_on=date(2023, 1, 1), in_service_on=date(2023, 1, 1),
            cost=Decimal("60000"), rate=Decimal("10"), method="STRAIGHT", department=self.fund)
        run = runs.post_run(runs.generate_run(2026, 6))
        self.assertIsNotNone(run.journal_id)
        posting.rebuild()
        run.refresh_from_db()
        entry = JournalEntry.objects.get(source_type="asset_depr", source_id=run.pk)
        self.assertEqual(run.journal_id, entry.pk)
        runs.post_run(run)
        run.refresh_from_db()
        self.assertEqual(run.journal_id, entry.pk)

    def test_summary_counts_envelope_and_manual_bank_memo_once(self):
        self.receipt(channel="ENVELOPE")
        self.receipt().mark_manual_receipt(True)
        summary = cash_reports.income_expense_by_fund(self.day, self.day)
        self.assertEqual(cash_reports.cash_book(self.day, self.day)["closing"], 100)
        self.assertEqual(summary["total_income"], 100)

    def check_reversal(self, txn):
        response = self.client.post(reverse("transaction_reverse", args=[txn.pk]), {})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Transaction.objects.signed_cash_total(), 0)
        self.assertEqual(sum(t.signed_cash_amount for t in Transaction.objects.all()), 0)

    def test_bank_debit_reversal_cancels_debit(self):
        self.check_reversal(self.receipt(direction="DEBIT", department=None))

    def test_bank_memo_reversal_has_no_cash_effect(self):
        memo = self.receipt()
        memo.mark_manual_receipt(True)
        self.check_reversal(memo)


class BankDepositReviewTests(DispositionFixture):
    def test_deposit_of_counted_cash_is_not_new_income(self):
        posting.ensure_chart()
        Transaction.objects.create(
            date=TODAY, channel="CASH", department=self.fund, direction="CREDIT",
            amount=Decimal("100"), allocation_status="MANUAL", confirmed=True)
        exc = self._exc(credit=Decimal("100"), narr="SABBATH CASH DEPOSIT")
        exceptions_intake.take_to_books(
            exc, disposition=exceptions_intake.BANKING,
            user=self.user, account=self.account)
        cash = sum(line.debit - line.credit for line in
                   JournalLine.objects.filter(account__system_key="CASH"))
        book = cash_reports.cash_book(TODAY, TODAY)["closing"]
        summary = cash_reports.income_expense_by_fund(TODAY, TODAY)["total_income"]
        self.assertEqual((cash, book, summary), (100, 100, 100))
        self.assertEqual(Transaction.objects.signed_cash_total(), 100)
        self.assertEqual(health.missing_source_documents()["transactions"], [])
