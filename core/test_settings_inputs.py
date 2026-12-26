"""Round trips through the real, multi-tab church settings view."""
from decimal import Decimal
from html.parser import HTMLParser
from unittest.mock import patch

from django import forms
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from departments.models import Department

from . import modules
from .fields import EncryptedCharField
from .forms import SiteConfigForm
from .models import SiteConfig, TelegramProfile
from .roles import TREASURER
from .settings_inputs import settings_revision


class Controls(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.names = []
        self.feed(page.content.decode())

    def handle_starttag(self, tag, attrs):
        if tag in ("input", "textarea", "select"):
            self.names.append(dict(attrs).get("name"))


class SettingsInputsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("treasurer_inputs")
        cls.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        cls.local = Department.objects.create(name="Kijani Hall")
        cls.trust = Department.objects.create(name="Sight Offering", fund_type="TRUST")

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse("settings")
        self.cfg = SiteConfig.get()

    def data(self, **updates):
        form = SiteConfigForm(instance=SiteConfig.get())
        values = {"settings_revision": settings_revision(form)}
        for name, field in form.fields.items():
            if field.disabled:
                continue
            current = form[name].value()
            if isinstance(field.widget, forms.PasswordInput):
                values[name] = ""
            elif isinstance(field.widget, forms.CheckboxInput):
                if current:
                    values[name] = "on"
            elif current is not None:
                values[name] = current
            else:
                values[name] = ""
        values.update(updates)
        return values

    def saved(self, data):
        response = self.client.post(self.url, data)
        if response.status_code == 200:
            self.fail(response.context["form"].errors.as_text())
        self.assertEqual(response.status_code, 302)
        return SiteConfig.get()

    def test_every_visible_control_changes_the_intended_model_field(self):
        page = self.client.get(self.url)
        controls = Controls(page)
        form = page.context["form"]
        values = {"settings_revision": page.context["settings_revision"]}
        samples = {
            "camp_offering_fund": self.trust.pk, "contrib_fund": self.local.pk,
            "telegram_envelope_funds": [self.local.pk, self.trust.pk],
            "lcb_departments": [self.local.pk], "telegram_pin": "87021",
            "dev_live_period_start": "2026-02-01", "dev_live_period_end": "2026-03-01",
            "site_base_url": "https://kijani.example.test",
            "email_from": "Church <treasurer@example.test>",
            "backup_email": "one@example.test, two@example.test",
            "email_port": "2525", "pledge_match_fuzzy_threshold": "0.90",
            "contrib_quick_amounts": "25, 100, 700", "currency_symbol": "TZS",
        }
        expected = {}
        for name, field in form.fields.items():
            with self.subTest(name=name):
                count = controls.names.count(name)
                if isinstance(field.widget, forms.CheckboxSelectMultiple):
                    self.assertGreater(count, 0)
                else:
                    self.assertEqual(count, 1)
                self.assertFalse(field.disabled)
                if name in samples:
                    value = samples[name]
                elif isinstance(field, forms.BooleanField):
                    value = not form[name].value()
                elif isinstance(field, forms.ChoiceField):
                    value = next(k for k, _ in field.choices if k and k != form[name].value())
                elif isinstance(field, forms.DecimalField):
                    value = "7.5"
                elif isinstance(field, forms.IntegerField):
                    value = "20"
                elif name.endswith("_url"):
                    value = "https://api.example.test"
                else:
                    value = "Research"[:field.max_length]
                if value is not False:
                    values[name] = "on" if value is True else value
                expected[name] = field.clean(value)
        cfg = self.saved(values)
        for name, value in expected.items():
            with self.subTest(name=name):
                field = form.fields[name]
                actual = getattr(cfg, name)
                if isinstance(field, forms.ModelMultipleChoiceField):
                    self.assertCountEqual(actual.all(), value)
                else:
                    self.assertEqual(actual, value)

    def test_initially_hidden_and_readonly_controls_survive_other_edits(self):
        self.cfg.module_states = {"messaging": modules.OFF, "assistant": modules.READONLY,
                                  "pledges": modules.OFF, "assets": modules.READONLY}
        self.cfg.sms_enabled = self.cfg.llm_enabled = self.cfg.pledge_public_form_enabled = True
        self.cfg.asset_depr_rate = Decimal("10.5")
        self.cfg.sms_api_key = "keep-it"
        self.cfg.whatsapp_provider = ""
        self.cfg.telegram_envelope_funds.add(self.local)
        self.cfg.save()
        data = self.data(church_name="Kijani", sms_api_key_clear="on",
                         llm_enabled="", asset_depr_rate="90", sms_enabled="")
        cfg = self.saved(data)
        self.assertEqual(cfg.church_name, "Kijani")
        self.assertEqual(cfg.sms_api_key, "keep-it")
        self.assertEqual(cfg.whatsapp_provider, "")
        self.assertTrue(cfg.sms_enabled and cfg.llm_enabled and cfg.pledge_public_form_enabled)
        self.assertEqual(cfg.asset_depr_rate, Decimal("10.5"))
        self.assertEqual(list(cfg.telegram_envelope_funds.all()), [self.local])

    def test_secrets_are_write_only_with_deliberate_clear(self):
        keys = [f.name for f in SiteConfig._meta.fields if isinstance(f, EncryptedCharField)]
        secrets = {name: f"private-{name}-credentials" for name in keys}
        secrets["telegram_pin"] = "564812"
        self.saved(self.data(**secrets))
        page = self.client.get(self.url)
        for key, value in secrets.items():
            self.assertNotContains(page, value)
            self.assertContains(page, f'name="{key}_clear"')
        cfg = self.saved(self.data(church_name="Kijani"))
        for key, value in secrets.items():
            self.assertEqual(getattr(cfg, key), value)
        response = self.client.post(self.url, self.data(
            sms_api_key="never-echo-this", sms_api_key_clear="on"))
        self.assertNotContains(response, "never-echo-this")
        self.assertIn("sms_api_key", response.context["form"].errors)
        cfg = self.saved(self.data(**{key + "_clear": "on" for key in secrets}))
        for key in secrets:
            self.assertEqual(getattr(cfg, key), "")

    def test_clear_shared_pin_does_not_restore_the_default(self):
        from core.services.telegram_bot import handle_update
        self.saved(self.data(telegram_enabled="on", telegram_pin_clear="on"))
        reply = handle_update({"message": {"chat": {"id": 5887}, "text": "1234"}})
        self.assertIn("enter your PIN", reply[0]["text"])

    def test_pin_update_and_clear_are_explicit(self):
        url = reverse("telegram_set_pin")
        self.assertRedirects(self.client.post(url, {"pin": "863123"}),
                             self.url + "?tab=telegram", fetch_redirect_response=False)
        self.assertNotContains(self.client.get(self.url), "863123")
        self.client.post(url, {"pin": ""})
        self.assertEqual(TelegramProfile.objects.get(user=self.user).pin, "863123")
        self.client.post(url, {"clear_pin": "1"})
        self.assertFalse(TelegramProfile.objects.get(user=self.user).pin)

    def test_invalid_post_preserves_context_and_never_sends(self):
        with patch("core.services.email.test_email") as send:
            response = self.client.post(self.url, self.data(
                test_email="1", email_test_to="treasurer@example.test",
                email_port="65536", email_host_password="do-not-display",
                email_from="broken", church_name="Not saved",
                backup_email="a@example.test, invalid", site_base_url="not a URL",
                trust_remit_due_day=32, asset_depr_rate="102", petty_cash_float="-10",
                dev_live_period_start="2026-05-01", dev_live_period_end="2026-04-01",
                pledge_match_fuzzy_threshold="1.1", contrib_quick_amounts="25, -2"))
            send.assert_not_called()
        self.assertNotContains(response, "do-not-display")
        self.assertContains(response, "Re-enter this value")
        self.assertEqual(response.context["form"]["church_name"].value(), "Not saved")
        for name in ("email_port", "email_from", "backup_email", "site_base_url",
                     "trust_remit_due_day", "asset_depr_rate", "petty_cash_float",
                     "dev_live_period_end", "pledge_match_fuzzy_threshold", "contrib_quick_amounts"):
            self.assertIn(name, response.context["form"].errors)
        for name in ("offsite_level", "web_restore_allowed", "cbs_webhook_url",
                     "telegram_users", "unplaced_settings"):
            self.assertIn(name, response.context)
        self.assertNotEqual(SiteConfig.get().church_name, "Not saved")

    def test_test_actions_validate_recipients_and_use_saved_form(self):
        with patch("core.services.sms.send_sms") as sms:
            self.client.post(self.url, {"send_test": "1", "test_to": "hello"})
            sms.assert_not_called()
        with patch("core.services.email.test_email", return_value=(True, "ok")) as send:
            self.client.post(self.url, self.data(test_email="1", email_test_to="wrong"))
            send.assert_not_called()
            self.saved(self.data(test_email="1", email_test_to="hello@example.test",
                                 email_host="smtp.example.test", email_port=465))
            sender = send.call_args.args[1]
            self.assertEqual(sender.email_host, "smtp.example.test")
            self.assertTrue(sender.email_use_ssl)
            self.assertFalse(sender.email_use_tls)

    def test_concurrent_edits_are_not_overwritten(self):
        original = self.data(church_name="Outdated form")
        self.cfg.allocation_priority = "exact_rules"
        self.cfg.save(update_fields=["allocation_priority"])
        response = self.client.post(self.url, original)
        self.assertContains(response, "Settings changed since")
        self.assertEqual(SiteConfig.get().allocation_priority, "exact_rules")
        self.assertNotEqual(SiteConfig.get().church_name, "Outdated form")

    def test_retired_selected_fund_is_kept_until_removed(self):
        self.cfg.contrib_fund = self.local
        self.cfg.telegram_envelope_funds.add(self.local)
        self.cfg.save()
        Department.objects.filter(pk=self.local.pk).update(active=False)
        cfg = self.saved(self.data())
        self.assertEqual(cfg.contrib_fund, self.local)
        self.assertEqual(list(cfg.telegram_envelope_funds.all()), [self.local])
        cfg = self.saved(self.data(contrib_fund="", telegram_envelope_funds=[]))
        self.assertIsNone(cfg.contrib_fund)
        self.assertFalse(cfg.telegram_envelope_funds.exists())

    def test_callback_urls_and_precision_match_saved_configuration(self):
        self.saved(self.data(site_base_url="https://kijani.example.test/",
                             camp_offering_fund=self.trust.pk, camp_offering_goal="2031.54"))
        response = self.client.get(self.url)
        for name in ("stk_callback_url", "cbs_webhook_url", "stk_giver_update_url"):
            self.assertTrue(response.context[name].startswith("https://kijani.example.test/"))
        self.assertContains(response, "2031.54")

    def test_connection_tests_use_validated_values_and_leave_no_partial_saves(self):
        for action, provider, field in (
            ("test_daraja", "core.services.daraja.test_connection", "daraja_consumer_key"),
            ("test_llm", "core.services.assistant.test_llm", "llm_api_key"),
        ):
            with self.subTest(action=action), patch(provider, return_value=(True, "ok")) as service:
                self.client.post(self.url, self.data(**{action: "1", field: "discard",
                                                        "trust_remit_due_day": "32"}))
                service.assert_not_called()
                self.assertFalse(getattr(SiteConfig.get(), field))
                cfg = self.saved(self.data(**{action: "1", field: "replace"}))
                service.assert_called_once()
                self.assertEqual(getattr(service.call_args.args[0], field), "replace")
                self.assertEqual(getattr(cfg, field), "replace")

    def test_native_date_and_url_inputs_and_stored_pin_requirements(self):
        response = self.client.get(self.url)
        form = response.context["form"]
        for name in ("site_base_url", "sms_api_url", "whatsapp_api_url", "llm_base_url"):
            self.assertIn('type="url"', str(form[name]))
        for name in ("dev_live_period_start", "dev_live_period_end"):
            self.assertIn('type="date"', str(form[name]))
        response = self.client.post(self.url, self.data(telegram_enabled="on"))
        self.assertIn("telegram_pin", response.context["form"].errors)
        self.assertFalse(SiteConfig.get().telegram_enabled)
