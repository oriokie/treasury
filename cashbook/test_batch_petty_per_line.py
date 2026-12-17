"""Batch entry: each line says whether it was paid from petty cash.

A stack of receipts is often mixed — some paid out of the tin, some by M-Pesa.
A petty-cash expense is recorded as already paid and reduces the float, so the
choice has to be per line, not one checkbox for the whole stack.
"""
from decimal import Decimal

from django.urls import reverse

from .models import Expense
from .test_expense_batch_import import Base, TODAY


class PerLinePettyCashTests(Base):
    def setUp(self):
        super().setUp()
        # These tests are about the per-line choice, not the float: the tin is
        # empty in this fixture, and the float check (#139) has its own tests
        # in test_petty_float_enforced.
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.enforce_petty_float = False
        cfg.save()

    def _post(self, **over):
        data = {
            "date": TODAY.isoformat(), "department": self.fund.pk,
            "claimant": "J. Mwangi", "method": "CASH", "category": "TRANSPORT",
            "line_description": ["Fuel", "Water", "Airtime", ""],
            "line_amount": ["1,200", "300", "500", ""],
            "line_claimant": ["", "A. Otieno", "", ""],
            "line_category": ["", "", "", ""],
            "line_charge": ["", "", "", ""],
            "line_petty_cash": ["1", "0", "1", "0"],
        }
        data.update(over)
        return self.client.post(reverse("expense_batch"), data)

    def test_each_line_keeps_its_own_petty_cash_choice(self):
        self.assertEqual(self._post().status_code, 302)
        rows = {e.description: e for e in Expense.objects.all()}
        self.assertTrue(rows["Fuel"].paid_from_petty_cash)
        self.assertFalse(rows["Water"].paid_from_petty_cash)
        self.assertTrue(rows["Airtime"].paid_from_petty_cash)
        # Petty cash money is already out of the tin: paid on entry.
        self.assertEqual(rows["Fuel"].status, Expense.Status.PAID)
        self.assertNotEqual(rows["Water"].status, Expense.Status.PAID)

    def test_line_claimant_overrides_and_blank_keeps_the_usual(self):
        self._post()
        rows = {e.description: e for e in Expense.objects.all()}
        self.assertEqual(rows["Water"].claimant, "A. Otieno")
        self.assertEqual(rows["Fuel"].claimant, "J. Mwangi")

    def test_amount_with_thousands_separator_is_accepted(self):
        self._post()
        self.assertEqual(Expense.objects.get(description="Fuel").amount,
                         Decimal("1200"))

    def test_a_line_can_say_no_even_when_the_header_says_yes(self):
        self._post(paid_from_petty_cash="on")
        self.assertFalse(Expense.objects.get(description="Water").paid_from_petty_cash)

    def test_missing_line_values_fall_back_to_the_header(self):
        data = {"line_petty_cash": [], "paid_from_petty_cash": "on"}
        self._post(**data)
        self.assertTrue(all(e.paid_from_petty_cash for e in Expense.objects.all()))

    def test_shared_charge_is_petty_only_when_every_line_is(self):
        self._post(shared_charge="45")
        fee = Expense.objects.get(category=Expense.Category.BANK_CHARGE)
        self.assertFalse(fee.paid_from_petty_cash)
        Expense.objects.all().delete()
        self._post(shared_charge="45", line_petty_cash=["1", "1", "1", "1"],
                   submit_token="")
        fee = Expense.objects.get(category=Expense.Category.BANK_CHARGE)
        self.assertTrue(fee.paid_from_petty_cash)

    def test_failed_save_echoes_each_lines_petty_choice(self):
        r = self._post(department="", department_label="")
        self.assertEqual(r.status_code, 200)
        lines = r.context["batch_draft"]["lines"]
        self.assertEqual([l["petty_cash"] for l in lines[:3]], ["1", "0", "1"])

    def test_page_shows_the_claimant_column_and_petty_toggle(self):
        r = self.client.get(reverse("expense_batch"))
        self.assertContains(r, 'name="line_claimant"')
        self.assertContains(r, 'name="line_petty_cash"')
        self.assertIn("petty_balance", r.context)
