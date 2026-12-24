"""The Django admin (core/admin_site.py): branded, every project model
reachable with a working list page, and security records shown read-only."""
from django.apps import apps
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from accounts.models import TwoFactor, UserAdminLogEntry
from core.models import SiteConfig
from tenants.router import PLATFORM_APPS


def _project_models():
    base = str(settings.BASE_DIR)
    return [m for m in apps.get_models()
            if m._meta.app_config.path.startswith(base)
            # the platform's church list is never in a church's own admin
            and m._meta.app_label not in PLATFORM_APPS
            and not m.__name__.startswith("Historical") and not m._meta.proxy]


class AdminSiteTests(TestCase):
    def setUp(self):
        self.su = User.objects.create_superuser("root", "r@example.org", "x")
        self.client.force_login(self.su)
        cfg = SiteConfig.get()
        cfg.church_name = "Hillside Church"
        cfg.save()

    def test_every_project_model_is_registered(self):
        admin.site.complete_registry()
        missing = [m._meta.label for m in _project_models()
                   if m not in admin.site._registry]
        self.assertEqual(missing, [])

    def test_every_list_page_opens(self):
        admin.site.complete_registry()
        broken = []
        for model in _project_models():
            url = reverse(f"admin:{model._meta.app_label}_"
                          f"{model._meta.model_name}_changelist")
            r = self.client.get(url)
            if r.status_code != 200:
                broken.append((model._meta.label, r.status_code))
        self.assertEqual(broken, [])

    def test_bare_registrations_get_columns(self):
        from cashbook.models import FundTransfer
        admin.site.complete_registry()
        ma = admin.site._registry[FundTransfer]
        self.assertGreater(len(ma.list_display), 2)
        self.assertIn("source", ma.raw_id_fields)
        self.assertEqual(ma.date_hierarchy, "date")

    def test_home_is_branded_with_banner_and_shortcuts(self):
        body = self.client.get(reverse("admin:index")).content.decode()
        self.assertIn("Hillside Church · Treasury admin", body)
        self.assertIn("This is the raw database.", body)
        self.assertIn("Back to Treasury", body)
        self.assertIn('id="treasury-shortcuts"', body)
        self.assertIn(reverse("profile_list"), body)
        self.assertEqual(body.count('id="content-related"'), 1)

    def test_two_factor_is_read_only_and_hides_secrets(self):
        other = User.objects.create_user("alice", password="x")
        tf = TwoFactor.objects.create(user=other, secret_enc="SEKRIT-VALUE",
                                      confirmed=True)
        url = reverse("admin:accounts_twofactor_change", args=[tf.pk])
        body = self.client.get(url).content.decode()
        self.assertNotIn("SEKRIT-VALUE", body)
        self.assertEqual(self.client.post(url, {"confirmed": ""}).status_code, 403)
        tf.refresh_from_db()
        self.assertTrue(tf.confirmed)
        self.assertEqual(
            self.client.get(reverse("admin:accounts_twofactor_add")).status_code, 403)

    def test_user_admin_log_cannot_be_edited(self):
        e = UserAdminLogEntry.objects.create(target_user=self.su, action="CREATED")
        self.assertEqual(self.client.get(
            reverse("admin:accounts_useradminlogentry_add")).status_code, 403)
        self.assertEqual(self.client.post(
            reverse("admin:accounts_useradminlogentry_delete", args=[e.pk]),
            {"post": "yes"}).status_code, 403)
        self.assertTrue(UserAdminLogEntry.objects.filter(pk=e.pk).exists())

    def test_user_list_shows_roles_and_profiles(self):
        body = self.client.get(reverse("admin:auth_user_changelist")).content.decode()
        self.assertIn("Role defaults", body)
