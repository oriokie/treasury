"""Row-lock integration check for MariaDB and PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier

from django.db import connections
from django.test import TransactionTestCase, skipUnlessDBFeature

from departments.models import Department
from giving.models import Transaction


class ConcurrentSplitTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_only_one_writer_can_split_the_same_original_amount(self):
        first = Department.objects.create(name="First split fund")
        second = Department.objects.create(name="Second split fund")
        original = Transaction.objects.create(
            date=date(2026, 6, 1), amount=Decimal("100"), channel="BANK",
            allocation_status=Transaction.Status.REVIEW)
        ready = Barrier(2, timeout=20)

        def attempt():
            try:
                entry = Transaction.objects.get(pk=original.pk)
                ready.wait()
                try:
                    entry.split_into([(first, "60", None), (second, "40", None)])
                except ValueError as exc:
                    self.assertIn("changed", str(exc))
                    return False
                return True
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(attempt) for _ in range(2)]
            self.assertCountEqual([j.result(timeout=45) for j in jobs], [True, False])
        self.assertCountEqual(
            Transaction.objects.filter(department__in=[first, second])
            .values_list("amount", flat=True), [Decimal("60"), Decimal("40")])
