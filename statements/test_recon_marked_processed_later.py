"""November credits marked processed in December, receipted on paper in December.

The reported story: bank credits that arrived in November were already in a
fund (auto-allocated) at month end. In December the treasurer bulk-marked them
"processed" (manual receipt) and keyed the paper receipts in, dated December.

Marking detaches the bank row from its fund and zeroes its cash (it becomes a
memo), and the income now lives on a December envelope entry. So, read as the
books now stand, November's cash book no longer holds that money — yet it was
in the bank on 30 November. A November worksheet must give the same answer
whether it is prepared on 30 November or on 10 December: the money is in the
cash book or in suspense, never neither.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase

from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction
from statements.views import (PENDING_RECEIPTS_ITEM, _sync_managed_recon_items,
                              start_reconciliation)

NOV30 = dt.date(2026, 11, 30)
NOV14 = dt.date(2026, 11, 14)
DEC6 = dt.date(2026, 12, 6)


def _entered_on(obj, *when):
    from django.utils import timezone
    latest = obj.history.order_by("-history_date", "-history_id").first()
    type(obj).history.filter(history_id=latest.history_id).update(
        history_date=timezone.make_aware(dt.datetime(*when),
                                         timezone.get_current_timezone()))


class NovemberCreditsMarkedInDecember(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("recon_nov", password="x")
        self.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.fund = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.other = Department.objects.create(name="Building", fund_type="LOCAL")
        # ordinary November giving that stays as it is
        keep = Transaction.objects.create(
            date=dt.date(2026, 11, 2), channel="BANK", direction="CREDIT",
            amount=Decimal("10000"), department=self.other, confirmed=True,
            allocation_status="AUTO")
        _entered_on(keep, 2026, 11, 2, 10, 0)
        # the credit that will be marked processed in December: auto-allocated
        # to a fund on arrival in November
        self.credit = Transaction.objects.create(
            date=NOV14, channel="BANK", direction="CREDIT",
            amount=Decimal("3000"), department=self.fund, confirmed=True,
            allocation_status="AUTO", reference="UER2Q5NF2W")
        _entered_on(self.credit, 2026, 11, 14, 10, 0)
        self.bank = Decimal("13000")

    def _mark_and_receipt_in_december(self):
        Transaction.bulk_mark_manual_receipt([self.credit], value=True,
                                             user=self.user)
        self.credit.refresh_from_db()
        _entered_on(self.credit, 2026, 12, 6, 9, 0)
        env = Transaction.objects.create(
            date=DEC6, channel="ENVELOPE", direction="CREDIT",
            amount=Decimal("3000"), department=self.fund, confirmed=True,
            allocation_status="MANUAL")
        _entered_on(env, 2026, 12, 6, 9, 5)

    def _prepare(self):
        return start_reconciliation(statement_date=NOV30,
                                    bank_balance=self.bank, user=self.user)

    def _pending(self, rec):
        it = rec.items.filter(description=PENDING_RECEIPTS_ITEM).first()
        return it.amount if it else Decimal(0)

    def _report(self, rec):
        return (f"\n  bank {rec.bank_balance}, book {rec.book_balance}, "
                f"adjusted {rec.adjusted_balance}, difference {rec.difference}\n"
                f"  items: {[(i.description, str(i.amount), i.effect) for i in rec.items.all()]}")

    def test_prepared_on_30_november(self):
        rec = self._prepare()
        self.assertEqual(rec.book_balance, Decimal("13000"), self._report(rec))
        self.assertEqual(rec.difference, Decimal("0"), self._report(rec))

    def test_prepared_on_10_december_after_marking(self):
        self._mark_and_receipt_in_december()
        rec = self._prepare()
        self.assertEqual(rec.difference, Decimal("0"), self._report(rec))
        # counted exactly once: out of November's funds, into suspense
        self.assertEqual(rec.book_balance + self._pending(rec), Decimal("13000"),
                         self._report(rec))
        self.assertEqual(self._pending(rec), Decimal("3000"))

    def test_december_worksheet_needs_no_suspense(self):
        """By 6 December the paper receipt carries the money in its fund."""
        self._mark_and_receipt_in_december()
        rec = start_reconciliation(statement_date=DEC6, bank_balance=self.bank,
                                   user=self.user)
        self.assertEqual(self._pending(rec), Decimal("0"), self._report(rec))
        self.assertEqual(rec.difference, Decimal("0"), self._report(rec))

    def test_a_november_sheet_settled_on_the_day_stays_settled(self):
        """Prepared and balanced on 30 November, opened again on 10 December
        after the marking: it must still balance, not be out by 3,000."""
        rec = self._prepare()
        self.assertEqual(rec.difference, Decimal("0"))
        self._mark_and_receipt_in_december()
        moved = _sync_managed_recon_items(rec)
        rec.refresh_from_db()
        self.assertEqual(moved, Decimal("10000"))
        self.assertEqual(self._pending(rec), Decimal("3000"), self._report(rec))
        self.assertEqual(rec.difference, Decimal("0"), self._report(rec))

    def test_a_credit_imported_late_still_moves_only_the_bank_side(self):
        """The silence the appearing-line rule keeps: a credit the book never
        held must not pull the stored cash-book figure with it."""
        rec = self._prepare()
        late = Transaction.objects.create(
            date=NOV30, channel="BANK", direction="CREDIT",
            amount=Decimal("700"), department=None, confirmed=True,
            allocation_status="REVIEW")
        _entered_on(late, 2026, 11, 30, 18, 0)
        moved = _sync_managed_recon_items(rec)
        rec.refresh_from_db()
        self.assertIsNone(moved)
        self.assertEqual(rec.book_balance, Decimal("13000"))
        self.assertEqual(self._pending(rec), Decimal("700"))

    def test_a_typed_book_balance_survives_creation_even_when_it_matches(self):
        """A treasurer's typed book balance that happens to equal the ledger
        plus the pending line must not be replaced as the sheet is created."""
        self._mark_and_receipt_in_december()
        rec = start_reconciliation(statement_date=NOV30, bank_balance=self.bank,
                                   book_balance=Decimal("13000"), user=self.user)
        rec.refresh_from_db()
        self.assertEqual(self._pending(rec), Decimal("3000"))
        self.assertEqual(rec.book_balance, Decimal("13000"))
