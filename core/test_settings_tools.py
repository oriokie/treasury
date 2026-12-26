"""Round trips for the specialised settings pages."""
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core import modules
from core.models import SiteConfig
from core.roles import TREASURER
from core.services import allocation_priority as priority
from departments.models import Department
from giving.models import AllocationRule
from giving.services.allocation import allocate, normalize_reference


class SettingsToolsTests(TestCase):
    def setUp(self):
        user = User.objects.create_user("settings-treasurer", is_superuser=True)
        user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(user)
        self.cfg = SiteConfig.get()

    def test_allocation_form_writes_only_its_two_fields(self):
        self.cfg.church_name = "Hill Church"
        self.cfg.email_enabled = True
        self.cfg.save()
        fund = Department.objects.create(name="CAMP_4", slug="camp4")
        url = reverse("allocation_settings")
        data = {"numbered_fund_families": "camp, exp = CAMP_{n}",
                "dev_group_builder_apply": "on", "church_name": "Unrelated"}
        self.assertRedirects(self.client.post(url, data), url)
        self.cfg.refresh_from_db()
        self.assertEqual(self.cfg.church_name, "Hill Church")
        self.assertTrue(self.cfg.email_enabled)
        self.assertTrue(self.cfg.dev_group_builder_apply)
        self.assertEqual(allocate("EXP4")[0], fund)
        data.pop("dev_group_builder_apply")
        self.client.post(url, data)
        self.assertFalse(SiteConfig.get().dev_group_builder_apply)

    def test_invalid_fund_line_preserves_saved_rules(self):
        self.cfg.numbered_fund_families = "exp = CAMP_{n}"
        self.cfg.save()
        response = self.client.post(reverse("allocation_settings"), {
            "numbered_fund_families": "exp = CAMP_{n}\nbad rule"})
        self.assertContains(response, "Check line 2")
        self.assertEqual(SiteConfig.get().numbered_fund_families, "exp = CAMP_{n}")

    def test_preview_uses_unsaved_order_and_keeps_the_live_order_intact(self):
        fund = Department.objects.create(name="Project", slug="project")
        AllocationRule.objects.create(reference=normalize_reference("DEVGR7"),
                                      match_type=AllocationRule.MatchType.EXACT,
                                      department=fund, source=AllocationRule.Source.SEED)
        order = priority.default_order()
        order.remove("exact_rules")
        order.insert(2, "exact_rules")
        url = reverse("allocation_priority")
        preview = self.client.post(url, {"action": "test", "order": order,
                                         "reference": "DEVGR7"})
        self.assertEqual(preview.context["probe"]["winner"].key, "exact_rules")
        self.assertTrue(preview.context["draft"])
        empty = self.client.post(url, {"action": "test", "order": order, "reference": ""})
        self.assertEqual(empty.context["order"], order)
        self.assertEqual(allocate("DEVGR7")[0], "DEV_GROUP_7")
        self.client.post(url, {"order": order + ["removed_rule"]})
        self.assertEqual(SiteConfig.get().allocation_priority, "")

    def test_missing_and_disabled_module_states_are_preserved(self):
        self.cfg.module_states = {"loans": modules.OFF, "assets": modules.READONLY}
        self.cfg.save()
        with patch("core.modules.licensed_modules", return_value={"pledges", "assets"}):
            self.client.post(reverse("module_settings"), {
                "state_loans": modules.ON, "state_pledges": modules.OFF})
        self.assertEqual(SiteConfig.get().module_states, {
            "loans": modules.OFF, "assets": modules.READONLY, "pledges": modules.OFF})

    def test_malformed_module_choice_saves_nothing(self):
        self.cfg.module_states = {"loans": modules.OFF}
        self.cfg.save()
        self.client.post(reverse("module_settings"), {
            "state_loans": [modules.ON, modules.READONLY], "state_assets": modules.OFF})
        self.assertEqual(SiteConfig.get().module_states, self.cfg.module_states)

    def test_board_layout_rejects_duplicate_rows_and_preserves_long_notes_for_editing(self):
        url = reverse("board_settings")
        self.client.post(url, {"order": ["notes", "notes"], "notes": "duplicate"})
        body = self.client.post(url, {"order": ["notes"], "notes": "a" * 4001})
        self.assertContains(body, "Shorten the notes")
        self.assertContains(body, "a" * 4001)
        self.assertEqual(SiteConfig.get().board_config, {})

    def test_setup_never_overwrites_missing_address_or_conference(self):
        self.cfg.field_name = "Valley"
        self.cfg.church_address = "1 Market Road"
        self.cfg.save()
        self.client.post(reverse("church_setup"), {
            "action": "details", "church_name": "Hillside Church"})
        self.cfg.refresh_from_db()
        self.assertEqual((self.cfg.church_name, self.cfg.field_name, self.cfg.church_address),
                         ("Hillside Church", "Valley", "1 Market Road"))
