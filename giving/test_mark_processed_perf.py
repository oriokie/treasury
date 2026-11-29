"""Mark-processed apply path: bank memos must withdraw ledger entries (not
repost as INC_OTHER), and bulk apply must mark many ids without a per-id
SELECT round-trip pattern that times out large pastes.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from departments.models import Department
from giving.models import Transaction
from ledger.models import JournalEntry
from ledger.services import posting


class MarkProcessedMemoLedgerTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.user = User.objects.create_superuser("mpp", password="x")
        self.client.login(username="mpp", password="x")
        self.fund = Department.objects.create(
            name="MppFund", fund_type=Department.FundType.LOCAL)
        self.txn = Transaction.objects.create(
            date=dt.date(2026, 6, 1), channel="BANK", direction="CREDIT",
            amount=Decimal("1500"), department=self.fund, reference="MPP-REF-1",
            allocation_status="AUTO", confirmed=True)
        posting.post_transaction(self.txn)
        self.assertTrue(
            JournalEntry.objects.filter(
                source_type="transaction", source_id=self.txn.pk).exists())

    def test_mark_manual_receipt_withdraws_journal_not_reposts(self):
        self.txn.mark_manual_receipt(True)
        self.txn.refresh_from_db()
        self.assertTrue(self.txn.manual_receipt)
        self.assertTrue(self.txn.is_bank_memo)
        self.assertFalse(
            JournalEntry.objects.filter(
                source_type="transaction", source_id=self.txn.pk).exists(),
            "a bank memo must leave no journal — income lives on the envelope")

    def test_bulk_apply_marks_all_chunked_ids(self):
        extras = []
        for i in range(45):
            extras.append(Transaction.objects.create(
                date=dt.date(2026, 6, 1), channel="BANK", direction="CREDIT",
                amount=Decimal("100"), department=self.fund,
                reference=f"MPP-BULK-{i}", allocation_status="AUTO",
                confirmed=True))
        plan = [{
            "status": "ok", "reference": t.reference, "amount": None,
            "txn_ids": [t.id], "matches": [], "detail": "",
        } for t in [self.txn, *extras]]
        session = self.client.session
        session["mark_processed_plan"] = plan
        session.save()
        r = self.client.post(reverse("mark_processed_import"), {"apply": "1"})
        self.assertEqual(r.status_code, 302)
        marked = Transaction.objects.filter(
            reference__startswith="MPP-", manual_receipt=True).count()
        self.assertEqual(marked, 46)


class MarkProcessedBulkPathTests(TestCase):
    """The apply path must be a fixed handful of queries however many entries
    are marked, and the lookup must still be case-insensitive."""

    def setUp(self):
        posting.ensure_chart()
        self.user = User.objects.create_superuser("mpb", password="x")
        self.client.login(username="mpb", password="x")
        self.fund = Department.objects.create(
            name="MpbFund", fund_type=Department.FundType.LOCAL)

    def _txn(self, ref, **kw):
        t = Transaction.objects.create(
            date=dt.date(2026, 6, 1), channel="BANK", direction="CREDIT",
            amount=Decimal("100"), department=self.fund, reference=ref,
            allocation_status="REVIEW", confirmed=True, **kw)
        posting.post_transaction(t)
        return t

    def test_apply_query_count_does_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def run(n):
            txns = [self._txn(f"MPB{n}-{i}") for i in range(n)]
            plan = [{"status": "ok", "reference": t.reference, "amount": None,
                     "txn_ids": [t.id], "matches": [], "detail": ""} for t in txns]
            session = self.client.session
            session["mark_processed_plan"] = plan
            session.save()
            with CaptureQueriesContext(connection) as ctx:
                r = self.client.post(reverse("mark_processed_import"), {"apply": "1"})
            self.assertEqual(r.status_code, 302)
            return txns, len(ctx)

        _, small = run(3)
        txns, large = run(60)
        self.assertLessEqual(large, small + 3, (small, large))
        for t in txns:
            t.refresh_from_db()
            self.assertTrue(t.manual_receipt)
            self.assertTrue(t.excluded_from_income)
            self.assertIsNone(t.department_id)
            self.assertEqual(t.allocation_status, "MANUAL")
            self.assertEqual(t.history.first().history_change_reason,
                             "Marked as manual receipt")
        self.assertFalse(JournalEntry.objects.filter(
            source_type="transaction",
            source_id__in=[t.pk for t in txns]).exists())

    def test_review_matches_any_case_and_exact_spelling(self):
        a = self._txn("UER2Q5NF2W")
        b = self._txn("MiXeD1234")
        r = self.client.post(reverse("mark_processed_import"),
                             {"refs_text": "uer2q5nf2w\nmixed1234\nNOPE999"})
        self.assertEqual(r.status_code, 200)
        plan = {p["reference"]: p for p in r.context["plan"]}
        self.assertEqual(plan["uer2q5nf2w"]["txn_ids"], [a.id])
        self.assertEqual(plan["mixed1234"]["txn_ids"], [b.id])
        self.assertEqual(plan["NOPE999"]["status"], "not_found")
