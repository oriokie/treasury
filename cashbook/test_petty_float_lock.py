"""Recommendation #3: every petty-float check is taken under a lock.

The float is an aggregate, so two requests could read the same balance, both
pass "is there enough in the tin?", and jointly overdraw it. Each place that
checks the float and then takes money out now does both inside
``petty_float_lock()``, which locks a ``BalanceLock`` row as the transaction's
first statement. SQLite (the test database) can't run two writers at once, so
these tests pin the shape that makes the guarantee on MySQL/Postgres: the lock
is entered BEFORE the balance is read and released only AFTER the write.
"""
import datetime as dt
from contextlib import contextmanager
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.db import connection
from django.db.models.signals import post_save
from django.test import TestCase
from django.urls import reverse

from core.models import SiteConfig
from core.roles import TREASURER
from departments.models import Department

from .models import (AdvanceTopUp, BalanceLock, PettyCashBankDeposit,
                     PettyCashTopUp, StaffAdvance)
from .services import locks

ON = dt.date(2026, 7, 15)


class PettyFloatLockTests(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = False
        cfg.enforce_fund_balance = False
        cfg.save()
        self.tr = User.objects.create_user("pfl_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)
        self.fund = Department.objects.create(
            name="Youth", slug="pfl-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        PettyCashTopUp.objects.create(date=dt.date(2026, 7, 1),
                                      amount=Decimal("5000"), recorded_by=self.tr)
        self.events = []

    @contextmanager
    def _recording(self, *models):
        real = locks.balance_lock

        @contextmanager
        def spy(name):
            with real(name):
                self.events.append(("lock", name))
                yield
                self.events.append(("unlock", name))

        from cashbook.services import treasury_position as tp
        real_bal = tp.petty_balance_asof

        def bal(on):
            self.events.append(("read",))
            return real_bal(on)

        def saved(sender, instance, created, **kw):
            if created:
                self.events.append(("write", sender.__name__))

        for m in models:
            post_save.connect(saved, sender=m, weak=False)
        try:
            with mock.patch.object(locks, "balance_lock", spy), \
                 mock.patch("cashbook.views._petty_balance_asof", bal), \
                 mock.patch("cashbook.services.treasury_position.petty_balance_asof", bal):
                yield
        finally:
            for m in models:
                post_save.disconnect(saved, sender=m)

    def _assert_read_and_write_inside_lock(self, model_name):
        kinds = [e[0] for e in self.events]
        self.assertIn("lock", kinds, self.events)
        lock_at, unlock_at = kinds.index("lock"), kinds.index("unlock")
        reads = [i for i, k in enumerate(kinds) if k == "read"]
        writes = [i for i, e in enumerate(self.events)
                  if e[0] == "write" and e[1] == model_name]
        self.assertTrue(reads and writes, self.events)
        self.assertTrue(all(lock_at < i < unlock_at for i in reads + writes),
                        f"balance read or write outside the lock: {self.events}")

    def test_issuing_a_petty_advance(self):
        with self._recording(StaffAdvance):
            self.client.post(reverse("advance_new"), {
                "staff_name": "Deacon Otieno", "department": self.fund.pk,
                "amount": "1000", "date_issued": ON.isoformat(),
                "purpose": "Camp", "method": "CASH", "from_petty_cash": "1",
                "bank_charge": "0", "reference": ""})
        self._assert_read_and_write_inside_lock("StaffAdvance")

    def test_topping_up_a_petty_advance(self):
        adv = StaffAdvance.objects.create(
            staff_name="Deacon Otieno", department=self.fund, amount=Decimal("500"),
            date_issued=ON, method="CASH", from_petty_cash=True, issued_by=self.tr)
        with self._recording(AdvanceTopUp):
            self.client.post(reverse("advance_topup", args=[adv.pk]), {
                "amount": "300", "charge": "0", "date": ON.isoformat()})
        self._assert_read_and_write_inside_lock("AdvanceTopUp")

    def test_moving_float_cash_to_the_bank(self):
        with self._recording(PettyCashBankDeposit):
            self.client.post(reverse("petty_cash_bank_deposit"), {
                "date": ON.isoformat(), "amount": "200", "note": ""})
        self._assert_read_and_write_inside_lock("PettyCashBankDeposit")

    def test_a_refusal_still_writes_nothing(self):
        self.client.post(reverse("advance_new"), {
            "staff_name": "Too Much", "department": self.fund.pk,
            "amount": "999999", "date_issued": ON.isoformat(), "purpose": "",
            "method": "CASH", "from_petty_cash": "1", "bank_charge": "0",
            "reference": ""})
        self.assertFalse(StaffAdvance.objects.filter(staff_name="Too Much").exists())

    def test_the_lock_row_is_created_once_and_reused(self):
        with locks.petty_float_lock():
            pass
        with locks.petty_float_lock():
            pass
        self.assertEqual(BalanceLock.objects.filter(name=locks.PETTY_FLOAT).count(), 1)

    def test_the_lock_opens_its_own_transaction(self):
        with locks.petty_float_lock():
            self.assertTrue(connection.in_atomic_block)


class SqliteWriteLockTests(TestCase):
    """On SQLite a SELECT takes no write lock, so the lock must be a write:
    the first statement inside the block is an UPDATE of the lock row."""

    def test_first_statement_takes_the_write_lock(self):
        from django.test.utils import CaptureQueriesContext
        if connection.vendor != "sqlite":
            self.skipTest("SQLite only")
        BalanceLock.objects.get_or_create(name=locks.PETTY_FLOAT)
        with CaptureQueriesContext(connection) as ctx:
            with locks.petty_float_lock():
                pass
        sql = [q["sql"] for q in ctx.captured_queries
               if not q["sql"].upper().startswith(("SAVEPOINT", "RELEASE", "BEGIN"))]
        self.assertTrue(sql[0].upper().startswith("UPDATE"), sql[0])

    def test_creates_the_row_the_first_time(self):
        BalanceLock.objects.filter(name="fresh_lock").delete()
        with locks.balance_lock("fresh_lock"):
            pass
        self.assertTrue(BalanceLock.objects.filter(name="fresh_lock").exists())
