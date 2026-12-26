"""Validation of operator settings using a disposable platform database."""
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from billing.models import BillingSettings
from console.models import PlatformSettings
from console.tests import PLATFORM, make_staff, staff_client


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class SettingsValidationTests(TestCase):
    databases = {"control"}

    def setUp(self):
        self.client = staff_client(make_staff("ops"))
        self.platform = PlatformSettings.get()
        self.billing = BillingSettings.get()

    def test_support_hours_and_domain_are_validated_before_any_changes(self):
        for key, value in (("support_hours", "25"), ("case_hours_normal", "0"),
                           ("case_hours_urgent", "tomorrow"),
                           ("product_domain", "https://example.org/path")):
            with self.subTest(key=key):
                self.client.post("/console/settings/", {key: value, "signup_open": "1"})
                self.assertFalse(PlatformSettings.get().signup_open)
        self.client.post("/console/settings/", {
            "support_hours": "7", "case_hours_urgent": "8", "case_hours_normal": "24",
            "product_domain": "Treasury.Example.org.", "cloudflare_token": "example-token"})
        self.client.post("/console/settings/", {"cloudflare_token": "   "})
        self.platform.refresh_from_db()
        self.assertEqual((self.platform.support_hours, self.platform.case_hours_urgent,
                          self.platform.case_hours_normal, self.platform.product_domain,
                          self.platform.cloudflare_token),
                         (7, 8, 24, "treasury.example.org", "example-token"))

    def test_invalid_billing_fields_reject_the_entire_save(self):
        for key, value in (("invoice_days_before", "0"), ("reminder_days", "1 4,7"),
                           ("default_term", "weekly"), ("business_email", "bad"),
                           ("public_base_url", "bad"), ("mpesa_environment", "test"),
                           ("invoice_prefix", "long-prefix-12345")):
            with self.subTest(key=key):
                self.client.post("/console/billing/settings/", {key: value,
                                                                "business_name": "Unsaved"})
                self.assertEqual(BillingSettings.get().business_name, "")

    def test_prices_and_schedule_persist_until_explicitly_changed(self):
        url = "/console/billing/settings/"
        self.client.post(url, {"vat_rate": "16.00", "module_loans_annual": "1,000.25",
                               "extra_staff_monthly": "14.35", "reminder_days": "-7, 0, 7",
                               "mpesa_passkey": "bank-key"})
        self.client.post(url, {"mpesa_passkey": "  ", "module_loans_monthly": "89.10"})
        self.billing.refresh_from_db()
        self.assertEqual(self.billing.module_price("loans", "annual"), Decimal("1000.25"))
        self.assertEqual(self.billing.module_price("loans", "monthly"), Decimal("89.10"))
        self.assertEqual(self.billing.extra_staff_monthly, Decimal("14.35"))
        self.assertEqual(self.billing.mpesa_passkey, "bank-key")
        self.assertEqual(self.billing.schedule(), [-7, 0, 7])
        self.client.post(url, {"module_loans_annual": ""})
        self.assertEqual(BillingSettings.get().module_price("loans", "annual"), 0)

    def test_invalid_retention_does_not_save_or_connect(self):
        with patch("console.offsite_copy.save") as save, patch("console.offsite_copy.test") as test:
            self.client.post("/console/settings/offsite/", {
                "action": "save", "kind": "S3", "keep_days": "2"})
            save.assert_not_called()
            test.assert_not_called()
