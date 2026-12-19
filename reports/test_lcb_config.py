"""Configurable LCB departments in Settings (with name-match fallback)."""
import datetime as dt
from decimal import Decimal
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from core.models import SiteConfig
from departments.models import Department, lcb_fund
from cashbook.models import Expense


class LcbConfigTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("lc", password="x", is_superuser=True)
        self.u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.c = Client(); self.c.force_login(self.u)
        # a fund that does NOT contain 'LCB' in its name
        self.parent = Department.objects.create(name="Church Operating",
            fund_type="LOCAL", category="OFFERING", show_in_expenses=True)
        self.child = Department.objects.create(name="Operating – Utilities",
            fund_type="LOCAL", category="OFFERING", parent=self.parent,
            show_in_expenses=True)

    def test_settings_has_picker(self):
        b = self.c.get("/settings/").content.decode()
        self.assertIn("Local Church Budget (LCB) funds", b)
        self.assertIn("lcb-picker", b)

    def test_lcb_fund_respects_config(self):
        cfg = SiteConfig.get()
        cfg.lcb_departments.set([self.parent])
        self.assertEqual(lcb_fund().id, self.parent.id)
