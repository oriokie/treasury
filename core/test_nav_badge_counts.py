"""The navigation badges must count only work available in each queue.

The badge aggregate runs on every office page. It used to read the whole
transactions table to fill five COUNTs; it now reads only rows that can count
toward at least one badge (a row that matches none of them adds nothing to any
count). This test pins the numbers to the unfiltered aggregate over a
register that has rows in every badge, rows in several at once, and rows in
none.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db.models import Count, Q
from django.test import RequestFactory, TestCase

from cashbook.models import Expense
from core import roles
from core.context_processors import site_context
from departments.models import Department
from giving.models import Transaction as T
from members.models import Member


class NavBadgeCountTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("badge_treasurer", password="office-pass-1")
        self.user.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
        fund = Department.objects.create(name="General", slug="general",
                                         fund_type=Department.FundType.LOCAL)
        member = Member.objects.create(name="Known Giver", phone="254700000001")
        day = dt.date.today() - dt.timedelta(days=3)
        combos = []
        for status in (T.Status.REVIEW, T.Status.AUTO):
            for direction in (T.Direction.CREDIT, T.Direction.DEBIT):
                for channel in (T.Channel.BANK, T.Channel.CASH):
                    for who in (None, member):
                        for flags in ({}, {"sabbath_confirm_pending": True},
                                      {"confirmed": False}, {"is_reversed": True},
                                      {"excluded_from_income": True},
                                      {"name_not_required": True}):
                            combos.append(dict(allocation_status=status,
                                               direction=direction, channel=channel,
                                               member=who, **flags))
        for i, c in enumerate(combos):
            T.objects.create(date=day, amount=Decimal("100") + i, department=fund,
                             core_ref=f"BADGE{i}", **c)
        for i, (status, doc) in enumerate([
                (Expense.Status.PENDING, Expense.DocClass.EXPENSE),
                (Expense.Status.PENDING, Expense.DocClass.LIABILITY),
                (Expense.Status.APPROVED, Expense.DocClass.EXPENSE),
                (Expense.Status.PENDING, Expense.DocClass.EXPENSE)]):
            e = Expense.objects.create(date=day, department=fund, description=f"E{i}",
                                       amount=Decimal("50"), category="OTHER",
                                       status=status, recorded_by=self.user)
            Expense.objects.filter(pk=e.pk).update(doc_class=doc)

    def _unfiltered_counts(self):
        """Compute each badge independently over the whole table."""
        txn = T.objects.aggregate(
            queue=Count("pk", filter=Q(allocation_status=T.Status.REVIEW,
                                       direction=T.Direction.CREDIT, is_reversed=False, is_reversal=False,
                                       is_banking=False, manual_receipt=False, processed_via_envelope=False)),
            sabbath=Count("pk", filter=Q(sabbath_confirm_pending=True)),
            debit=Count("pk", filter=Q(allocation_status=T.Status.REVIEW,
                                       direction=T.Direction.DEBIT,
                                       channel=T.Channel.BANK, is_reversed=False, is_reversal=False)),
            held=Count("pk", filter=Q(confirmed=False, statement_import__isnull=True)),
            nameless=Count("pk", filter=Q(
                channel=T.Channel.BANK, direction=T.Direction.CREDIT,
                member__isnull=True, name_not_required=False,
                excluded_from_income=False, is_banking=False,
                loan_receipt__isnull=True, is_reversed=False, is_reversal=False)))
        exp = Expense.objects.aggregate(
            expense=Count("pk", filter=Q(status=Expense.Status.PENDING,
                                         doc_class=Expense.DocClass.EXPENSE)),
            liability=Count("pk", filter=Q(status=Expense.Status.PENDING,
                                           doc_class=Expense.DocClass.LIABILITY)))
        return txn, exp

    def test_badges_match_the_unfiltered_aggregate(self):
        request = RequestFactory().get("/")
        request.user = self.user
        ctx = site_context(request)
        txn, exp = self._unfiltered_counts()
        self.assertTrue(all(v > 0 for v in txn.values()), txn)  # fixture covers each
        self.assertEqual(
            {k: ctx[f"{k}_badge"] for k in txn}, txn)
        self.assertEqual(ctx["expense_badge"], exp["expense"])
        self.assertEqual(ctx["liability_badge"], exp["liability"])
