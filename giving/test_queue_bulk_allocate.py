"""Bulk allocation from the review queue: same outcome as saving each row, with a
query count that does not grow with the number of rows."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.roles import TREASURER
from departments.models import Department
from giving.models import SplitComponent, SplitFund, Transaction
from ledger.models import JournalEntry
from ledger.services import posting


def _credit(i):
    return Transaction.objects.create(
        date=dt.date(2026, 6, 6), channel="BANK", direction="CREDIT",
        amount=Decimal("100"), reference=f"QBA{i}", allocation_status="REVIEW",
        confirmed=True, core_ref=f"QBA-{i}")


class QueueBulkAllocateTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        u = User.objects.create_user("qba", password="x")
        u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.user = u
        self.client.force_login(u)
        self.fund = Department.objects.create(
            name="QbaFund", slug="qba-fund", fund_type="LOCAL", category="OFFERING",
            selectable=True)
        self.other = Department.objects.create(
            name="QbaOther", slug="qba-other", fund_type="LOCAL", category="OFFERING",
            selectable=True)

    def _post(self, txns, **extra):
        data = {"txn": [t.pk for t in txns]}
        data.update(extra)
        return self.client.post(reverse("queue_bulk_allocate"), data)

    def test_shared_fund_allocates_everything_once(self):
        rows = [_credit(i) for i in range(6)]
        self._post(rows, department=str(self.fund.pk))
        for t in rows:
            t.refresh_from_db()
            self.assertEqual(t.department_id, self.fund.pk)
            self.assertEqual(t.allocation_status, Transaction.Status.MANUAL)
            self.assertEqual(t.claimed_by_id, self.user.pk)
            self.assertIsNotNone(t.claimed_at)
            self.assertTrue(JournalEntry.objects.filter(
                source_type="transaction", source_id=t.pk).exists())

    def test_history_rows_record_the_change_and_the_user(self):
        rows = [_credit(i) for i in range(3)]
        self._post(rows, department=str(self.fund.pk))
        for t in rows:
            latest = t.history.first()
            self.assertEqual(latest.department_id, self.fund.pk)
            self.assertEqual(latest.history_user_id, self.user.pk)

    def test_per_row_picks(self):
        a, b = _credit(1), _credit(2)
        self._post([a, b], pick_dept=[str(self.fund.pk), str(self.other.pk)],
                   pick_grp=["", ""])
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.department_id, self.fund.pk)
        self.assertEqual(b.department_id, self.other.pk)

    def test_split_fund_row_is_expanded(self):
        sf = SplitFund.objects.create(name="QbaSplit")
        SplitComponent.objects.create(split_fund=sf, department=self.fund,
                                      percent=Decimal("50"))
        SplitComponent.objects.create(split_fund=sf, department=self.other,
                                      percent=Decimal("50"))
        t = _credit(1)
        self._post([t], department=f"sf:{sf.pk}")
        parts = Transaction.objects.filter(reference="QBA1")
        self.assertEqual(sum(p.amount for p in parts), Decimal("100"))
        self.assertEqual({p.department_id for p in parts}, {self.fund.pk, self.other.pk})

    def test_duplicate_ids_are_applied_once(self):
        t = _credit(1)
        self._post([t, t], department=str(self.fund.pk))
        self.assertEqual(t.history.filter(department=self.fund).count(), 1)

    def test_rows_outside_the_queue_are_untouched(self):
        t = _credit(1)
        t.allocation_status = "MANUAL"
        t.department = self.other
        t.save()
        self._post([t], department=str(self.fund.pk))
        t.refresh_from_db()
        self.assertEqual(t.department_id, self.other.pk)

    def test_query_count_does_not_grow_with_rows(self):
        def run(n):
            rows = [_credit(1000 * n + i) for i in range(n)]
            with CaptureQueriesContext(connection) as ctx:
                self._post(rows, department=str(self.fund.pk))
            return len(ctx)

        small, large = run(3), run(30)
        # Journal posting is per row (one entry + its lines each), so allow a
        # small constant per extra row, but nothing like the old save()-per-row
        # cost of history + signals + pledge resync on top.
        self.assertLess(large - small, 27 * 8,
                        f"{small} queries for 3 rows vs {large} for 30")
