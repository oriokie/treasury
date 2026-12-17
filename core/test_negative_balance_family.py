"""A parent fund that is below zero on its own but covered by its
sub-accounts must not be flagged as overdrawn on the treasurer workspace.

Receipts commonly land in sub-accounts while expenses are charged to the
parent (``children_in_expenses`` off), so the parent alone looks overdrawn
even though the family has money in hand.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.intelligence import IntelligenceEngine, compute_health_score
from core.intelligence.modules import family_closings
from core.reporting import ReportContext
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction


def _ctx():
    return ReportContext.for_period(dt.date(2026, 1, 1), dt.date(2026, 12, 31))


class FamilyBalanceTests(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("nb_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.youth = Department.objects.create(name="Youth", fund_type="LOCAL")
        self.choir = Department.objects.create(
            name="Choir", fund_type="LOCAL", parent=self.youth)
        self.mission = Department.objects.create(
            name="Mission", fund_type="LOCAL", parent=self.youth)

    def _give(self, dept, amount):
        Transaction.objects.create(
            date=dt.date(2026, 5, 1), channel="CASH", direction="CREDIT",
            amount=Decimal(amount), department=dept, allocation_status="AUTO",
            confirmed=True)

    def _spend(self, dept, amount):
        Expense.objects.create(
            date=dt.date(2026, 6, 1), department=dept, description="Spend",
            amount=Decimal(amount), status=Expense.Status.PAID,
            recorded_by=self.tr)

    def _flagged(self):
        return {i.subject for i in IntelligenceEngine().analyse(_ctx())
                if i.code == "negative_balance"}

    def test_parent_covered_by_children_not_flagged(self):
        self._give(self.choir, "6000")
        self._give(self.mission, "5000")
        self._spend(self.youth, "10000")     # parent -10,000, family +1,000
        self.assertNotIn("Youth", self._flagged())

    def test_parent_exactly_covered_not_flagged(self):
        self._give(self.choir, "10000")
        self._spend(self.youth, "10000")     # family nets to zero
        self.assertNotIn("Youth", self._flagged())

    def test_parent_not_covered_still_flagged(self):
        self._give(self.choir, "3000")
        self._spend(self.youth, "10000")     # family -7,000
        insights = [i for i in IntelligenceEngine().analyse(_ctx())
                    if i.code == "negative_balance" and i.subject == "Youth"]
        self.assertEqual(len(insights), 1)
        self.assertIn("still short by KES 7,000", insights[0].description)
        self.assertEqual(
            insights[0].explanation.thresholds["family_balance_floor"]["actual"],
            -7000.0)

    def test_standalone_fund_still_flagged(self):
        welfare = Department.objects.create(name="Welfare", fund_type="LOCAL")
        self._give(welfare, "1000")
        self._spend(welfare, "5000")
        self.assertIn("Welfare", self._flagged())

    def test_overdrawn_subaccount_still_flagged(self):
        # the rule looks down a fund's tree, not up: a sub-account that is
        # overdrawn itself is not excused by a wealthy parent or sibling
        self.youth.children_in_expenses = True
        self.youth.save()
        self._give(self.youth, "50000")
        self._give(self.choir, "1000")
        self._spend(self.choir, "4000")
        self.assertEqual(self._flagged(), {"Choir"})

    def test_chargeable_subaccount_does_not_cover_parent(self):
        # with children_in_expenses on, a sub-account spends its own money,
        # so it can't also cover the parent (same rule as the expense form)
        self.youth.children_in_expenses = True
        self.youth.save()
        self._give(self.choir, "10000")
        self._spend(self.youth, "5000")
        self.assertIn("Youth", self._flagged())

    def test_collection_only_subaccount_covers_parent(self):
        self.youth.children_in_expenses = True
        self.youth.save()
        self.choir.collection_only = True
        self.choir.save()
        self._give(self.choir, "10000")
        self._spend(self.youth, "5000")
        self.assertNotIn("Youth", self._flagged())

    def test_grandchildren_count_toward_grandparent(self):
        potluck = Department.objects.create(
            name="Potluck", fund_type="LOCAL", parent=self.choir)
        self._give(potluck, "8000")
        self._spend(self.youth, "5000")
        rows = _ctx().fund_summary(consolidated=False)
        fam = family_closings(rows)
        self.assertEqual(fam[self.youth.id], Decimal("3000"))
        self.assertEqual(fam[self.choir.id], Decimal("8000"))
        self.assertNotIn("Youth", self._flagged())

    def test_health_score_counts_covered_parent_as_healthy(self):
        self._give(self.choir, "6000")
        self._spend(self.youth, "5000")
        ind = next(i for i in compute_health_score(_ctx()).indicators
                   if i.key == "fund_health")
        self.assertEqual(ind.score, 100.0)

    def test_workspace_does_not_show_covered_parent(self):
        self._give(self.choir, "6000")
        self._spend(self.youth, "5000")
        self.client.force_login(self.tr)
        resp = self.client.get(reverse("treasurer_workspace"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Overdrawn fund: Youth")
