"""Settings affect future work only. No live notifications are sent."""
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.urls import reverse

from benevolent.forms import SettingsForm
from benevolent.models import BenevolentScheme, BenevolentSettings, PolicyProfile, SchemePolicy
from benevolent.services import cases
from benevolent.test_benevolent import SchemeFixture
from cashbook.models import Expense, ExpenseCategory
from departments.models import Department


class SettingsControlTests(SchemeFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.treasurer)
        self.cfg = BenevolentSettings.get()
        self.url = reverse("benevolent_settings")

    def test_each_field_has_one_control_and_automation_has_its_own_form(self):
        response = self.client.get(self.url)
        for key in SettingsForm().fields:
            self.assertContains(response, f'id="id_{key}"', count=1)
        self.assertContains(response, 'form="automation-action"')
        self.assertContains(response, "sends due reminders")

    def test_confidence_errors_visible_and_role_of_retired_flags(self):
        form = SettingsForm(instance=self.cfg)
        data = {key: form[key].value() for key in form.fields
                if form[key].value() is not None and not form.fields[key].disabled}
        data["review_threshold"] = "101"
        data["auto_allocate_threshold"] = "80"
        response = self.client.post(self.url, data)
        self.assertContains(response, "Use a confidence score")
        self.assertEqual(BenevolentSettings.get().auto_allocate_threshold, 85)
        data["review_threshold"] = "50"
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.auto_allocate_threshold, 80)
        self.assertTrue(self.cfg.auto_refresh_arrears)

    def test_manual_automation_reports_real_outcome_even_without_standing_changes(self):
        with patch("benevolent.services.schemes.run_automation", return_value={
                "changed": 0, "summary": "Two reminders sent."}) as run:
            response = self.client.post(self.url, {"run_automation": "1"}, follow=True)
            run.assert_called_once_with(force=True)
        self.assertContains(response, "Two reminders sent.")

    def test_benefit_mapping_applies_to_new_vouchers_only(self):
        case = self._case()
        cases.submit_case(case, user=self.clerk)
        cases.assess_case(case, user=self.treasurer)
        cases.approve_case(case, amount=Decimal("20000"), user=self.treasurer)
        first = cases.record_payout(case, amount=Decimal("10000"), user=self.clerk)
        ExpenseCategory.objects.create(code="CARE", label="Member care")
        self.cfg.default_benefit_category = "CARE"
        self.cfg.save()
        second = cases.record_payout(case, amount=Decimal("5000"), user=self.clerk)
        first.expense.refresh_from_db()
        self.assertEqual(first.expense.category, Expense.Category.BENEVOLENCE)
        self.assertEqual(second.expense.category, "CARE")
        self.assertEqual(second.expense.status, Expense.Status.PENDING)
        self.assertEqual(second.expense.department, self.fund)
        self.cfg.default_benefit_category = Expense.Category.REMITTANCE
        self.cfg.save()
        with self.assertRaises(ValidationError):
            cases.record_payout(case, amount=Decimal("1000"), user=self.clerk)

    def _new(self):
        fund = Department.objects.create(name="District care", slug="district-care")
        self.cfg.default_profile = PolicyProfile.objects.create(
            name="District policy", config={"waiting_period_days": 72})
        self.cfg.save()
        return self.client.post(reverse("benevolent_scheme_new"), {
            "name": "District scheme", "kind": BenevolentScheme.Kind.BENEVOLENT,
            "fund": fund.pk, "code": "DIST"})

    def test_profile_seeds_a_draft_only(self):
        response = self._new()
        scheme = BenevolentScheme.objects.get(code="DIST")
        self.assertRedirects(response, reverse("benevolent_scheme_detail", args=[scheme.pk]))
        draft = SchemePolicy.objects.get(scheme=scheme)
        self.assertEqual((draft.status, draft.waiting_period_days), (SchemePolicy.Status.DRAFT, 72))

    def test_wizard_takes_precedence_without_creating_a_second_draft(self):
        self.cfg.require_wizard_for_new_schemes = True
        response = self._new()
        self.assertRedirects(response, reverse("benevolent_wizard_start"))
        scheme = BenevolentScheme.objects.get(code="DIST")
        self.assertEqual(self.client.session["benevolent_wizard_scheme"], scheme.pk)
        self.assertFalse(SchemePolicy.objects.filter(scheme=scheme).exists())
