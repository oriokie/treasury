"""Presentation contracts shared across the finance dashboards and entry pages."""
import datetime as dt
import json
import re
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.models import UserPreference
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction


class FinanceUiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("finance-ui")
        cls.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        cls.fund = Department.objects.create(name="Choir </script> & music",
                                             fund_type="LOCAL", category="MINISTRY")
        cls.gift = Transaction.objects.create(
            date=dt.date(2026, 6, 2), department=cls.fund, amount=Decimal("314.55"),
            direction="CREDIT", confirmed=True, channel="BANK", allocation_status="AUTO")
        cls.expense = Expense.objects.create(
            date=dt.date(2026, 6, 5), department=cls.fund, amount=Decimal("21.35"),
            description="Choir books", recorded_by=cls.user, status=Expense.Status.APPROVED)

    def setUp(self):
        self.client.force_login(self.user)

    def test_executive_chart_data_decodes_once_and_fund_names_are_safe(self):
        response = self.client.get(reverse("executive"), {"start": "2026-06-01", "end": "2026-06-30"})
        source = re.search(r'<script type="application/json" id="chartData">(.*?)</script>',
                           response.content.decode(), re.DOTALL).group(1)
        payload = json.loads(source)
        self.assertIsInstance(payload, dict)
        self.assertEqual(payload["receipts_vs_expenses_year"]["receipts"][-1], 314.55)
        self.assertIn(self.fund.name, payload["department_spending"]["labels"])
        self.assertIn("finance-charts", response.content.decode())

    def test_keyboard_reaches_quick_actions_before_attention_links(self):
        self.expense.status = Expense.Status.PENDING
        self.expense.save(update_fields=["status"])
        html = self.client.get(reverse("dashboard")).content.decode()
        self.assertLess(html.index('aria-label="Quick actions"'), html.index('data-w="attention"'))

    def test_hidden_charts_not_initialized_when_data_exists(self):
        pref = UserPreference.get_for(self.user)
        pref.dashboard_widgets = [{"key": "charts", "visible": False}]
        pref.save()
        response = self.client.get(reverse("dashboard"), {"start": "2026-06-01", "end": "2026-06-30"})
        self.assertTrue(response.context["has_topfunds"])
        self.assertNotContains(response, "topFundsChart")
        self.assertNotContains(response, "localTrustChart")
        self.assertContains(response, 'data-w="kpis"')

    def test_row_actions_have_separate_forms_from_transaction_bulk_actions(self):
        response = self.client.get(reverse("transaction_list"),
                                   {"date_from": "2026-06-01", "date_to": "2026-06-30"})
        html = response.content.decode()
        start = html.index('<form id="txbulk"')
        self.assertLess(html.index("</form>", start), html.index('<table class="ledger tx-table"'))
        self.assertContains(response, 'class="txchk" form="txbulk"')
        self.assertContains(response, 'data-amount="314.55"')
        self.assertContains(response, reverse("transaction_reverse", args=[self.gift.id]))

    def test_expenses_label_date_scope_and_carry_cents_to_selection(self):
        self.assertContains(self.client.get(reverse("expense_list")), "Status totals cover all dates.")
        response = self.client.get(reverse("expense_list"), {"start": "2026-06-01", "end": "2026-06-30"})
        self.assertNotContains(response, "Status totals cover all dates.")
        self.assertContains(response, 'data-amount="21.35"')
        self.assertContains(response, 'aria-label="Selected expenses"')

    def test_invalid_cash_entry_links_amount_error_and_preserves_fund(self):
        response = self.client.post(reverse("cash_new"), {
            "date": "2026-06-02", "channel": "CASH", "fund": f"d:{self.fund.pk}",
            "amount": "14.678"})
        self.assertContains(response, 'href="#id_amount"')
        self.assertContains(response, 'value="Choir &lt;/script&gt; &amp; music"')
        self.assertEqual(Transaction.objects.count(), 1)
