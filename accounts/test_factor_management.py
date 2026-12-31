import re
from unittest.mock import patch

import pyotp
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import TwoFactor
from accounts.twofactor import VERIFIED


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class FactorManagementTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("member", email="member@example.test")
        self.client.force_login(self.user)
        self.url = reverse("twofactor_setup")

    def test_retry_stays_on_the_same_method_and_restart_discards_the_old_code(self):
        self.client.post(self.url, {"action": "send_email"})
        delivered = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()
        response = self.client.post(self.url, {"token": "000000"}, follow=True)
        self.assertContains(response, "Choose another method")
        self.assertNotContains(response, "Manual key")
        response = self.client.post(self.url, {"action": "restart"}, follow=True)
        self.assertContains(response, "Manual key")
        tf = TwoFactor.objects.get(user=self.user)
        self.assertFalse(tf.verify_code(delivered))
        self.assertEqual(tf.method, "TOTP")
        self.assertFalse(tf.can_resend())

    @patch("django.core.mail.send_mail", return_value=0)
    def test_unsent_code_is_discarded(self, send):
        response = self.client.post(self.url, {"action": "send_email"})
        self.assertContains(response, "failed")
        self.assertNotContains(response, "Confirm &amp; turn on")
        self.assertFalse(TwoFactor.objects.get(user=self.user).otp_hash)

    def test_app_interval_is_consumed_once_including_during_setup(self):
        page = self.client.get(self.url)
        self.assertIn("no-store", page.headers["Cache-Control"])
        stale = TwoFactor.objects.get(user=self.user)
        code = pyotp.TOTP(stale.secret).now()
        response = self.client.post(self.url, {"token": code})
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertTrue(self.client.session[VERIFIED])
        self.assertFalse(stale.verify(code))
        self.assertFalse(stale.authenticate(code))

    def test_management_requires_a_fresh_code_and_shows_the_enrolled_method(self):
        self.client.post(self.url, {"action": "send_email"})
        token = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()
        self.client.post(self.url, {"token": token})
        tf = TwoFactor.objects.get(user=self.user)
        codes = tf.get_recovery_codes()
        self.assertContains(self.client.get(self.url), tf.destination_masked)
        regen = reverse("twofactor_recovery_regen")
        disable = reverse("twofactor_disable")
        self.client.post(disable)
        self.client.post(regen, {"token": token})
        tf.refresh_from_db()
        self.assertEqual(tf.get_recovery_codes(), codes)
        updated = self.client.post(regen, {"token": codes[0]})
        self.assertContains(updated, "New recovery codes")
        self.assertIn("no-store", updated.headers["Cache-Control"])
        tf.refresh_from_db()
        self.assertTrue(set(codes).isdisjoint(tf.get_recovery_codes()))
        self.client.post(disable, {"token": tf.get_recovery_codes()[0]})
        self.assertFalse(TwoFactor.objects.filter(user=self.user).exists())
        self.assertFalse(self.client.session.get(VERIFIED))
