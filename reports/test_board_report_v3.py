"""Board report v3: deterministic Camp Meeting Expense Goal selection when
multiple funds are flagged CAMP_EXPENSE, sentence-case fund names throughout
the HTML and Word exports, and Word chart images with AI-analysis captions."""
import datetime as dt
from decimal import Decimal
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from departments.models import Department
from giving.models import Transaction
from core.templatetags.treasury_extras import sentence_fund


def _tr():
    u = User.objects.create_user("tr_brv3", password="x", is_superuser=True)
    u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
    return u


class SentenceFundFilterTests(TestCase):
    def test_all_caps_becomes_sentence_case(self):
        self.assertEqual(sentence_fund("ADVENTIST POSSIBILITY MINISTRY"),
                         "Adventist Possibility Ministry")

    def test_short_acronym_kept_upper(self):
        self.assertEqual(sentence_fund("AMM"), "AMM")
        self.assertEqual(sentence_fund("AMM_CHOIR"), "AMM Choir")

    def test_mixed_case_left_alone(self):
        self.assertEqual(sentence_fund("Camp Meeting Expense"), "Camp Meeting Expense")

    def test_empty_safe(self):
        self.assertEqual(sentence_fund(""), "")
        self.assertIsNone(sentence_fund(None))


class CampExpenseGoalDeterminismTests(TestCase):
    """Regression: an unordered .first() on CAMP_EXPENSE-flagged funds could
    pick one with no year_goal set, making the goal silently vanish from every
    report even though it's really set on a different fund."""
    def test_prefers_fund_with_goal_set(self):
        Department.objects.create(name="StaleCampNoGoalV3", fund_type="LOCAL",
            category="MINISTRY", goal_type="CAMP_EXPENSE", year_goal=None)
        real = Department.objects.create(name="RealCampWithGoalV3", fund_type="LOCAL",
            category="MINISTRY", goal_type="CAMP_EXPENSE", year_goal=Decimal("730000"))
        from reports.views import _camp_goal_records
        rows = _camp_goal_records(2026)
        expense_row = next(r for r in rows if "Expense" in r["name"])
        self.assertEqual(expense_row["goal"], Decimal("730000"))


class ChartImageTests(TestCase):
    def test_bar_chart_returns_valid_png_data_uri(self):
        from reports.services.chart_image import bar_chart
        uri = bar_chart("Test", [("A", 100, (1, 2, 3)), ("B", 50, (4, 5, 6))])
        self.assertTrue(uri.startswith("data:image/png;base64,"))
        import base64
        raw = base64.b64decode(uri.split(",", 1)[1])
        self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
