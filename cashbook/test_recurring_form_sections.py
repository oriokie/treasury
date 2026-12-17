"""Recommendation #127a-ii: the recurring-expense form uses the expense form's
numbered sections, and renders every field the form carries.

Before, the template hand-placed nine fields and silently left out six that
RecurringExpenseForm already had (supplier, payee, voucher, petty cash, budget
item, recurrent/capital), so a schedule could never carry them even though the
expenses it generates can.
"""
import datetime as dt
import pathlib
import re
from decimal import Decimal

from django import forms
from django.contrib.auth.models import Group, User
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.roles import TREASURER
from departments.models import Department

from .forms import RecurringExpenseForm
from .models import RecurringExpense

TEMPLATE = pathlib.Path("templates/cashbook/recurring_form.html")


class RecurringFormPageTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("rfs_tr", password="x")
        self.u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.u)
        self.fund = Department.objects.create(
            name="Youth", slug="rfs-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)

    def test_page_has_the_sections_and_every_field(self):
        r = self.client.get(reverse("recurring_create"))
        h = r.content.decode()
        for marker in ("xf-shell", "xf-group", "xf-amount", "xf-fallback", "xf-rail"):
            self.assertIn(marker, h)
        for name, field in RecurringExpenseForm().fields.items():
            if isinstance(field.widget, forms.HiddenInput):
                continue
            self.assertIn(f'name="{name}"', h, f"field '{name}' is missing")

    def test_each_field_renders_once(self):
        h = self.client.get(reverse("recurring_create")).content.decode()
        for name in RecurringExpenseForm().fields:
            self.assertEqual(len(re.findall(rf'name="{name}"', h)), 1, name)

    def test_saving_keeps_the_newly_shown_fields(self):
        r = self.client.post(reverse("recurring_create"), {
            "description": "Caretaker allowance", "department": self.fund.pk,
            "category": "ALLOWANCE", "expenditure_type": "RECURRENT",
            "amount": "3000", "claimant": "John Caretaker", "payee": "John Caretaker",
            "method": "MPESA", "voucher_no": "RV-1", "frequency": "MONTHLY",
            "day_of_month": "5", "start_date": "2026-07-01", "end_date": "",
            "active": "on"})
        self.assertEqual(r.status_code, 302, getattr(r, "context", None)
                         and r.context["form"].errors)
        s = RecurringExpense.objects.get(description="Caretaker allowance")
        self.assertEqual(s.payee, "John Caretaker")
        self.assertEqual(s.voucher_no, "RV-1")
        self.assertEqual(s.amount, Decimal("3000"))

    def test_edit_page_renders(self):
        s = RecurringExpense.objects.create(
            description="Rent", department=self.fund, amount=Decimal("100"),
            frequency="MONTHLY", start_date=dt.date(2026, 1, 1), created_by=self.u)
        r = self.client.get(reverse("recurring_edit", args=[s.pk]))
        self.assertContains(r, "Edit recurring expense")


class RecurringFormTemplateSourceTests(SimpleTestCase):
    def test_fallback_exclusion_list_has_no_holes(self):
        src = TEMPLATE.read_text()
        self.assertNotRegex(src, r"f\.name (?:not )?in '")
        lists = re.findall(r"f\.name\|in_names:'([^']+)'", src)
        *groups, exclusion = lists
        grouped = set()
        for g in groups:
            grouped |= set(g.split())
        self.assertEqual(set(exclusion.split()), grouped | {"active"})


class InNamesFilterTests(SimpleTestCase):
    def _render(self, name, names):
        return Template("{% load treasury_extras %}{% if n|in_names:names %}y{% else %}n{% endif %}"
                        ).render(Context({"n": name, "names": names}))

    def test_whole_names_only(self):
        self.assertEqual(self._render("date", "amount date"), "y")
        self.assertEqual(self._render("at", "amount date"), "n")
        self.assertEqual(self._render("t d", "amount date"), "n")
        self.assertEqual(self._render("start_date", "amount date"), "n")
        self.assertEqual(self._render("x", ""), "n")
