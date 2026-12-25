"""Database review: two multi-write financial operations (splitting a
contribution across several funds, and settling a trust remittance batch)
had no transaction.atomic() wrapper. A failure partway through — a database
constraint violation, a ledger-posting error, a server restart — would leave
the books in an inconsistent, partially-written state: money silently
vanishing from an incompletely-split contribution, or a remittance batch
marked paid with its settling transaction never actually resolved. Both are
now wrapped so a failure rolls back completely, never partially."""
import datetime as dt
from decimal import Decimal
from django.db import IntegrityError
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from departments.models import Department
from giving.models import Transaction
from cashbook.models import Expense, RemittanceBatch


def _tr():
    u = User.objects.create_user("tr_atomic", password="x", is_superuser=True)
    u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
    return u


class SplitIntoAtomicityTests(TestCase):
    def setUp(self):
        self.d1 = Department.objects.create(name="AtomicSplit1", fund_type="LOCAL",
            category="MINISTRY")
        self.d2 = Department.objects.create(name="AtomicSplit2", fund_type="LOCAL",
            category="MINISTRY")

    def test_failure_partway_rolls_back_completely(self):
        t = Transaction.objects.create(date=dt.date(2026, 6, 1), amount=Decimal("1000"),
            direction="CREDIT", confirmed=True, channel="BANK",
            allocation_status="MANUAL", department=self.d1, core_ref="ATOMICSPLIT")
        # pre-create a row that collides with the first sibling's generated core_ref
        Transaction.objects.create(date=dt.date(2026, 6, 1), amount=Decimal("1"),
            direction="CREDIT", confirmed=True, channel="BANK",
            allocation_status="MANUAL", department=self.d2, core_ref="ATOMICSPLIT-S1")

        with self.assertRaises(IntegrityError):
            t.split_into([(self.d1, Decimal("600"), None), (self.d2, Decimal("400"), None)])

        t.refresh_from_db()
        self.assertEqual(t.amount, Decimal("1000"))     # not left at 600
        self.assertEqual(t.department_id, self.d1.id)    # not left reassigned

    def test_successful_split_still_works(self):
        t = Transaction.objects.create(date=dt.date(2026, 6, 1), amount=Decimal("1000"),
            direction="CREDIT", confirmed=True, channel="BANK",
            allocation_status="MANUAL", department=self.d1)
        out = t.split_into([(self.d1, Decimal("600"), None), (self.d2, Decimal("400"), None)])
        self.assertEqual(len(out), 2)
        self.assertEqual(sum((x.amount for x in out), Decimal(0)), Decimal("1000"))


class RemittanceBatchSettlementAtomicityTests(TestCase):
    def setUp(self):
        self.tr = _tr()
        self.trust = Department.objects.create(name="AtomicTrustFund", fund_type="TRUST",
            category="OFFERING")
        self.c = Client(); self.c.force_login(self.tr)

    def test_successful_settlement_still_works(self):
        batch = RemittanceBatch.create_batch(created_by=self.tr, status="APPROVED")
        Expense.objects.create(date=dt.date(2026, 6, 28), department=self.trust,
            description="remit", amount=Decimal("30000"), category="REMITTANCE",
            status="PENDING", recorded_by=self.tr, remittance_batch=batch)
        batch.recompute_total(); batch.save(update_fields=["total_amount"])
        txn = Transaction.objects.create(date=dt.date(2026, 7, 1), amount=Decimal("30000"),
            direction="DEBIT", channel="BANK", allocation_status="REVIEW",
            core_ref="ATOMICRB1", confirmed=True)
        r = self.c.post(f"/debits/{txn.id}/resolve/", {"kind": "remittance_batch",
            "batch": str(batch.id)})
        batch.refresh_from_db(); txn.refresh_from_db()
        self.assertEqual(batch.status, "REMITTED")
        self.assertEqual(txn.allocation_status, "MANUAL")
        self.assertTrue(Expense.objects.filter(remittance_batch=batch, status="PAID").exists())

    def test_mismatched_amount_does_not_partially_settle(self):
        batch = RemittanceBatch.create_batch(created_by=self.tr, status="APPROVED")
        exp = Expense.objects.create(date=dt.date(2026, 6, 28), department=self.trust,
            description="remit", amount=Decimal("30000"), category="REMITTANCE",
            status="PENDING", recorded_by=self.tr, remittance_batch=batch)
        batch.recompute_total(); batch.save(update_fields=["total_amount"])
        txn = Transaction.objects.create(date=dt.date(2026, 7, 1), amount=Decimal("999"),
            direction="DEBIT", channel="BANK", allocation_status="REVIEW",
            core_ref="ATOMICRB2", confirmed=True)
        self.c.post(f"/debits/{txn.id}/resolve/", {"kind": "remittance_batch",
            "batch": str(batch.id)})
        batch.refresh_from_db(); txn.refresh_from_db(); exp.refresh_from_db()
        # amount mismatch is rejected before any writes happen at all
        self.assertEqual(batch.status, "APPROVED")
        self.assertEqual(exp.status, "PENDING")
        self.assertEqual(txn.allocation_status, "REVIEW")


class ReversalAtomicityTests(TestCase):
    def setUp(self):
        from ledger.services.posting import ensure_chart
        ensure_chart()
        self.tr = _tr()
        self.fund = Department.objects.create(name="Reversal fund", fund_type="LOCAL")
        self.t = Transaction.objects.create(date=dt.date(2026, 6, 1), amount=Decimal("100"),
            direction="CREDIT", confirmed=True, channel="CASH",
            allocation_status="MANUAL", department=self.fund)

    def test_failed_audit_record_rolls_back_contra_original_and_ledger(self):
        from unittest.mock import patch
        from giving.models import TransactionReversal
        from ledger.models import JournalEntry
        before = JournalEntry.objects.get(source_type="transaction", source_id=self.t.pk).pk
        with patch.object(TransactionReversal.objects, "create", side_effect=RuntimeError("audit failed")):
            with self.assertRaises(RuntimeError):
                self.t.reverse(self.tr)
        self.t.refresh_from_db()
        self.assertFalse(self.t.is_reversed)
        self.assertFalse(Transaction.objects.filter(is_reversal=True).exists())
        self.assertFalse(TransactionReversal.objects.exists())
        self.assertEqual(JournalEntry.objects.get(source_type="transaction", source_id=self.t.pk).pk, before)

    def test_stale_instance_cannot_create_second_contra(self):
        from giving.models import TransactionReversal
        stale = Transaction.objects.get(pk=self.t.pk)
        self.t.reverse(self.tr)
        with self.assertRaisesRegex(ValueError, "already been reversed"):
            stale.reverse(self.tr)
        self.assertEqual(Transaction.objects.filter(is_reversal=True).count(), 1)
        self.assertEqual(TransactionReversal.objects.count(), 1)

    def test_overlong_reversal_reason_is_retained_in_full_narration(self):
        from giving.models import TransactionReversal
        reason = "x" * 201
        contra = self.t.reverse(self.tr, reason=reason)
        self.t.refresh_from_db()
        self.assertTrue(self.t.is_reversed)
        self.assertIn(reason, contra.raw_narration)
        self.assertEqual(TransactionReversal.objects.get(original=self.t).reason, reason[:200])

    def test_http_reversal_accepts_long_reason_without_a_partial_write(self):
        from giving.models import TransactionReversal
        self.client.force_login(self.tr)
        reason = "detailed reason " * 20
        r = self.client.post(f"/transactions/{self.t.pk}/reverse/", {"reason": reason})
        self.assertEqual(r.status_code, 302)
        self.t.refresh_from_db()
        self.assertTrue(self.t.is_reversed)
        audit = TransactionReversal.objects.get(original=self.t)
        self.assertIn(reason.strip(), audit.contra.raw_narration)
        self.assertLessEqual(len(audit.reason), 200)
