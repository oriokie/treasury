"""Recommendation #9: the Bank Position page must say when its starting point
was never set, and let a treasurer set it there.

The system bank balance starts from ``SiteConfig.opening_bank_balance``. At its
default of zero the report showed a "difference" equal to the whole real
opening balance, with nothing on the page to say the figure wasn't a real gap.
"""
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import SiteConfig
from core.roles import AUDITOR, TREASURER
from reports.legacy_redirects import report_url
from reports.services.balances import bank_position


class BankOpeningPromptTests(TestCase):
    def setUp(self):
        self.treasurer = User.objects.create_user("bo_tr", password="x")
        self.treasurer.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.auditor = User.objects.create_user("bo_aud", password="x")
        self.auditor.groups.add(Group.objects.get_or_create(name=AUDITOR)[0])

    def _page(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("report_bank_position"), follow=True)

    def test_prompt_shows_while_never_set(self):
        r = self._page(self.treasurer)
        self.assertContains(r, 'id="openingPrompt"')
        self.assertContains(r, reverse("report_bank_opening"))

    def test_read_only_user_sees_the_warning_but_no_form(self):
        r = self._page(self.auditor)
        self.assertContains(r, 'id="openingPrompt"')
        self.assertNotContains(r, reverse("report_bank_opening"))

    def test_saving_sets_the_balance_and_removes_the_prompt(self):
        self.client.force_login(self.treasurer)
        r = self.client.post(reverse("report_bank_opening"),
                             {"opening_bank_balance": "125,000.50"})
        self.assertRedirects(r, report_url("report_bank_position"))
        cfg = SiteConfig.get()
        self.assertEqual(cfg.opening_bank_balance, Decimal("125000.50"))
        self.assertTrue(cfg.opening_bank_balance_confirmed)
        self.assertTrue(bank_position()["opening_configured"])
        self.assertNotContains(self._page(self.treasurer), 'id="openingPrompt"')

    def test_not_a_number_is_refused_not_a_server_error(self):
        self.client.force_login(self.treasurer)
        before = SiteConfig.get().opening_bank_balance
        for raw in ("NaN", "sNaN", "Infinity", "-inf"):
            r = self.client.post(reverse("report_bank_opening"),
                                 {"opening_bank_balance": raw})
            self.assertRedirects(r, report_url("report_bank_position"),
                                 fetch_redirect_response=False)
        cfg = SiteConfig.get()
        self.assertEqual(cfg.opening_bank_balance, before)

    def test_a_confirmed_zero_counts_as_configured(self):
        self.client.force_login(self.treasurer)
        self.client.post(reverse("report_bank_opening"),
                         {"opening_bank_balance": "0"})
        self.assertEqual(SiteConfig.get().opening_bank_balance, 0)
        self.assertTrue(bank_position()["opening_configured"])
        self.assertNotContains(self._page(self.treasurer), 'id="openingPrompt"')

    def test_a_balance_set_in_settings_counts_without_the_tick(self):
        cfg = SiteConfig.get()
        cfg.opening_bank_balance = Decimal("5000")
        cfg.save()
        self.assertTrue(bank_position()["opening_configured"])

    def test_bad_input_changes_nothing(self):
        self.client.force_login(self.treasurer)
        for bad in ("abc", "12.345", ""):
            self.client.post(reverse("report_bank_opening"),
                             {"opening_bank_balance": bad})
        cfg = SiteConfig.get()
        self.assertEqual(cfg.opening_bank_balance, 0)
        self.assertFalse(cfg.opening_bank_balance_confirmed)

    def test_only_a_treasurer_can_save(self):
        self.client.force_login(self.auditor)
        r = self.client.post(reverse("report_bank_opening"),
                             {"opening_bank_balance": "999"})
        self.assertIn(r.status_code, (302, 403))
        self.assertEqual(SiteConfig.get().opening_bank_balance, 0)
