"""An unrelated settings save must not reopen signup to the whole catalogue."""
from html.parser import HTMLParser

from django.test import TestCase, override_settings

from console.models import PlatformSettings
from console.tests import PLATFORM, make_staff, staff_client
from tenants.models import Plan


class CheckedOffers(HTMLParser):
    """Read the plan checkboxes that a browser would post back."""

    def __init__(self):
        super().__init__()
        self.codes = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and values.get("name") == "signup_plans" and "checked" in values:
            self.codes.append(values["value"])


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class SignupReadinessTests(TestCase):
    databases = {"control"}

    def setUp(self):
        self.client = staff_client(make_staff())
        self.ps = PlatformSettings.get()
        self.ps.signup_open = True
        self.ps.terms_version = "2026-12"
        self.ps.terms_text = self.ps.dpa_text = self.ps.privacy_text = "Published"
        self.ps.save(using="control")
        Plan.objects.using("control").create(code="paused", name="Paused", active=False)
        Plan.objects.using("control").create(code="parish-test", name="Parish offer")

    def test_retired_or_missing_selection_survives_unrelated_settings_save(self):
        self.ps.signup_plan_codes = ["paused", "former"]
        self.ps.save(using="control")
        response = self.client.get("/console/settings/")
        checked = CheckedOffers()
        checked.feed(response.content.decode())
        self.client.post("/console/settings/", {
            "signup_open": "1", "signup_plans": checked.codes, "alert_email": "ops@example.test",
        })
        self.ps.refresh_from_db()
        self.assertEqual(self.ps.alert_email, "ops@example.test")
        self.assertCountEqual(self.ps.signup_plan_codes, ["paused", "former"])
        self.assertNotContains(self.client.get("/signup/"), "Parish offer")
        self.assertContains(response, "No selected plan is active")

    def test_mixed_selection_keeps_only_active_offers_public(self):
        self.ps.signup_plan_codes = ["parish-test", "paused"]
        self.ps.save(using="control")
        response = self.client.get("/console/settings/")
        self.assertNotContains(response, "No selected plan is active")
        self.assertContains(response, "paused (unavailable)")
        public = self.client.get("/signup/")
        self.assertContains(public, "Parish offer")
        self.assertNotContains(public, "Paused")

    def test_empty_selection_still_means_all_active_plans(self):
        response = self.client.get("/console/settings/")
        self.assertNotContains(response, 'id="signup-review"')
        self.assertContains(self.client.get("/signup/"), "Parish offer")
        Plan.objects.using("control").update(active=False)
        self.assertContains(self.client.get("/console/settings/"), "Create or activate a plan")

    def test_missing_public_documents_and_draft_version_are_named(self):
        self.ps.terms_version = "Draft"
        self.ps.privacy_text = "   "
        self.ps.dpa_text = self.ps.terms_text = ""
        self.ps.save(using="control")
        response = self.client.get("/console/settings/")
        for text in ("draft version", "Terms of service", "Privacy policy",
                     "Data processing agreement"):
            self.assertContains(response, text)
        for path in ("terms", "privacy", "dpa"):
            self.assertContains(response, f'href="/{path}/"')
        self.assertContains(self.client.get("/signup/"), "Parish offer")

    def test_closed_signup_does_not_raise_public_alert(self):
        self.ps.signup_open = False
        self.ps.terms_version = "draft"
        self.ps.save(using="control")
        self.assertNotContains(self.client.get("/console/settings/"), 'id="signup-review"')
