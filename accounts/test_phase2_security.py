"""Regressions for the phase 2 authentication and tenant-security audit."""
from unittest.mock import patch

import pyotp
from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import TwoFactor, UserProfile
from accounts.twofactor import (PENDING_USER, PENDING_SINCE, PENDING_TTL_SECONDS,
                                VERIFIED)


@override_settings(AXES_ENABLED=False)
class SecondFactorBoundaryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            "factor_boundary", email="owner@example.com", password="StrongPass1234!")
        self.tf = TwoFactor(user=self.user, confirmed=True)
        self.secret = pyotp.random_base32()
        self.tf.set_secret(self.secret)
        self.codes = self.tf.reset_recovery_codes()
        self.tf.save()

    def _start(self, client=None):
        c = client or Client()
        response = c.post(reverse("login"), {"username": self.user.username,
                                             "password": "StrongPass1234!"})
        self.assertRedirects(response, reverse("twofactor_verify"),
                             fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", c.session)
        return c

    def test_password_only_session_cannot_disable_or_change_second_factor(self):
        # Django admin authenticates staff with password before the next
        # request traverses the Treasury 2FA gate. The CSRF-protected direct
        # settings POST is not a substitute for that gate.
        for route, data in (
                ("twofactor_disable", {}),
                ("twofactor_recovery_regen", {}),
                ("twofactor_setup", {"action": "send_email",
                                     "email": "replacement@example.com"})):
            with self.subTest(route=route):
                c = Client()
                c.force_login(self.user)
                response = c.post(reverse(route), data)
                self.assertRedirects(response, reverse("twofactor_verify"),
                                     fetch_redirect_response=False)
                self.assertNotIn("_auth_user_id", c.session)
                self.tf.refresh_from_db()
                self.assertTrue(self.tf.confirmed)
                self.assertEqual(self.tf.method, TwoFactor.Method.TOTP)
                self.assertEqual(self.tf.get_recovery_codes(), self.codes)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_confirmed_enrollment_post_cannot_overwrite_method(self):
        c = self._start()
        c.post(reverse("twofactor_verify"), {"token": pyotp.TOTP(self.secret).now()})
        self.assertTrue(c.session[VERIFIED])
        with patch("accounts.models.TwoFactor.send_code") as send:
            response = c.post(reverse("twofactor_setup"),
                              {"action": "send_email",
                               "email": "replacement@example.com"})
        self.assertRedirects(response, reverse("twofactor_setup"),
                             fetch_redirect_response=False)
        send.assert_not_called()
        self.tf.refresh_from_db()
        self.assertEqual(self.tf.method, TwoFactor.Method.TOTP)
        self.assertEqual(self.tf.get_recovery_codes(), self.codes)

    def test_password_change_invalidates_pending_factor(self):
        c = self._start()
        self.user.set_password("DifferentPass1234!")
        self.user.save()
        response = c.post(reverse("twofactor_verify"),
                          {"token": pyotp.TOTP(self.secret).now()})
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", c.session)
        self.assertNotIn(PENDING_USER, c.session)

    def test_pending_factor_expires(self):
        c = self._start()
        session = c.session
        session[PENDING_SINCE] = timezone.now().timestamp() - PENDING_TTL_SECONDS - 1
        session.save()
        response = c.post(reverse("twofactor_verify"),
                          {"token": pyotp.TOTP(self.secret).now()})
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", c.session)

    def test_new_password_sessions_share_one_app_limit_and_allow_recovery(self):
        for _ in range(2):
            client = self._start()
            for _ in range(5):
                client.post(reverse("twofactor_verify"), {"token": "invalid"})
        client = self._start()
        with patch.object(TwoFactor, "verify") as verify:
            response = client.post(reverse("twofactor_verify"), {"token": "invalid"})
            verify.assert_not_called()
        self.assertContains(response, "temporarily paused")
        self.assertNotIn("_auth_user_id", client.session)
        client.post(reverse("twofactor_verify"), {"token": self.codes[0]})
        self.assertTrue(client.session[VERIFIED])
        self.tf.refresh_from_db()
        self.assertEqual(self.tf.otp_attempts, 0)
        self.assertNotIn(self.codes[0], self.tf.get_recovery_codes())

    def test_stale_instances_respect_the_limit_and_expired_window(self):
        stale = TwoFactor.objects.get(pk=self.tf.pk)
        self.tf.otp_attempts = self.tf.APP_ATTEMPTS + self.tf.RECOVERY_ATTEMPTS
        self.tf.otp_expires_at = timezone.now() + timezone.timedelta(minutes=1)
        self.tf.save(update_fields=["otp_attempts", "otp_expires_at"])
        self.assertFalse(stale.authenticate(self.codes[0]))
        self.tf.otp_expires_at = timezone.now() - timezone.timedelta(seconds=1)
        self.tf.save(update_fields=["otp_expires_at"])
        self.assertTrue(stale.authenticate(pyotp.TOTP(self.secret).now()))
        self.tf.refresh_from_db()
        self.assertIsNone(self.tf.otp_expires_at)
        self.assertIn(self.codes[0], self.tf.get_recovery_codes())

    def test_suspended_account_cannot_complete_pending_factor(self):
        c = self._start()
        profile = UserProfile.for_user(self.user)
        profile.locked = True
        profile.save(update_fields=["locked"])
        response = c.post(reverse("twofactor_verify"), {"token": self.codes[0]})
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", c.session)
        self.tf.refresh_from_db()
        self.assertIn(self.codes[0], self.tf.get_recovery_codes())

    def test_successful_normal_login_clears_different_pending_account(self):
        c = self._start()
        User.objects.create_user("other_account", password="AnotherPass1234!")
        c.post(reverse("login"), {"username": "other_account",
                                  "password": "AnotherPass1234!"})
        self.assertNotIn(PENDING_USER, c.session)
        response = c.post(reverse("twofactor_verify"), {"token": self.codes[0]})
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertNotEqual(c.session.get("_auth_user_id"), str(self.user.pk))


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class DurableCodeConsumptionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("otp_concurrency", email="test@example.com")
        self.tf = TwoFactor.objects.create(user=self.user, confirmed=True,
                                          method=TwoFactor.Method.EMAIL,
                                          delivery_email=self.user.email)

    def _send(self):
        with patch("secrets.randbelow", return_value=123456):
            self.tf.send_code()
        return "223456"

    def test_delivered_code_cannot_be_reused_by_a_second_stale_request(self):
        code = self._send()
        first = TwoFactor.objects.get(pk=self.tf.pk)
        second = TwoFactor.objects.get(pk=self.tf.pk)
        self.assertTrue(first.verify_code(code))
        self.assertFalse(second.verify_code(code))

    def test_concurrent_stale_guesses_cannot_erase_attempts(self):
        code = self._send()
        stale = [TwoFactor.objects.get(pk=self.tf.pk) for _ in range(6)]
        for copy in stale[:5]:
            self.assertFalse(copy.verify_code("bad"))
        self.assertFalse(stale[5].verify_code(code))
        self.tf.refresh_from_db()
        self.assertEqual(self.tf.otp_attempts, 5)

    def test_recovery_code_cannot_be_reused_by_a_second_stale_request(self):
        self.tf.recovery_codes = '["abcd-ef12", "abcd-ef13"]'
        self.tf.save(update_fields=["recovery_codes"])
        first = TwoFactor.objects.get(pk=self.tf.pk)
        second = TwoFactor.objects.get(pk=self.tf.pk)
        self.assertTrue(first.consume_recovery_code("abcd-ef12"))
        self.assertFalse(second.consume_recovery_code("abcd-ef12"))
        self.tf.refresh_from_db()
        self.assertEqual(self.tf.get_recovery_codes(), ["abcd-ef13"])

    @override_settings(ENCRYPTION_ENABLED=True)
    def test_new_recovery_codes_are_encrypted(self):
        codes = self.tf.reset_recovery_codes()
        self.tf.save(update_fields=["recovery_codes"])
        self.tf.refresh_from_db()
        self.assertNotIn(codes[0], self.tf.recovery_codes)
        self.assertEqual(self.tf.get_recovery_codes(), codes)


class PasswordResetRequestBoundaryTests(TestCase):
    def test_email_delivery_is_rate_limited_and_targets_only_requested_username(self):
        from django.core import mail
        from accounts.models import PasswordResetCode
        from accounts.password_reset import MAX_REQUESTS_PER_WINDOW
        user = User.objects.create_user("email_target", email="shared@example.com",
                                        password="StrongPass1234!")
        User.objects.create_user("email_other", email=user.email, password="OtherPass1234!")
        with patch("accounts.password_reset._email_really_configured", return_value=True):
            for _ in range(MAX_REQUESTS_PER_WINDOW + 2):
                response = Client().post(reverse("self_reset_request"),
                                         {"username": user.username})
                self.assertRedirects(response, reverse("self_reset_verify"),
                                     fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), MAX_REQUESTS_PER_WINDOW)
        self.assertEqual(PasswordResetCode.objects.filter(user=user).count(),
                         MAX_REQUESTS_PER_WINDOW)
        self.assertTrue(all("email_target" in message.body for message in mail.outbox))

    def test_reset_responses_do_not_disclose_sms_account(self):
        user = User.objects.create_user("phone_target", password="StrongPass1234!")
        profile = UserProfile.for_user(user)
        profile.phone = "254712345678"
        profile.save(update_fields=["phone"])
        clients = [Client(), Client()]
        with patch("accounts.password_reset._sms_really_configured", return_value=True), \
                patch("core.services.sms.send_sms"):
            for c, username in zip(clients, [user.username, "not_a_user"]):
                response = c.post(reverse("self_reset_request"), {"username": username})
                self.assertRedirects(response, reverse("self_reset_verify"),
                                     fetch_redirect_response=False)
                self.assertContains(c.get(reverse("self_reset_verify")), "Enter your code")
        for attempt in range(4, 0, -1):
            for c in clients:
                response = c.post(reverse("self_reset_verify"), {"code": "wrong"})
                word = "try" if attempt == 1 else "tries"
                self.assertContains(response, f"{attempt} more {word}")
        for c in clients:
            response = c.post(reverse("self_reset_verify"), {"code": "wrong"})
            self.assertRedirects(response, reverse("self_reset_request"),
                                 fetch_redirect_response=False)

    def test_sms_reset_claim_is_single_use_for_stale_verified_rows(self):
        from accounts.models import PasswordResetCode
        user = User.objects.create_user("sms_claim", password="StrongPass1234!")
        _, code = PasswordResetCode.issue(user)
        first = PasswordResetCode.verify(user, code)
        second = PasswordResetCode.verify(user, code)
        self.assertTrue(first.mark_used())
        self.assertFalse(second.mark_used())


class SingletonSecurityConfigTests(TestCase):
    def test_direct_save_preserves_singleton_and_security_setting(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.require_2fa_for_treasurers = True
        cfg.pk = 42
        cfg.save()
        self.assertEqual(cfg.pk, 1)
        self.assertEqual(SiteConfig.objects.count(), 1)
        self.assertTrue(SiteConfig.get().require_2fa_for_treasurers)


class SensitiveSmsLogTests(TestCase):
    def test_secret_is_delivered_but_never_logged_even_when_provider_echoes(self):
        from core.models import SiteConfig, SmsLog
        from core.services.sms import send_sms
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.sms_api_key = "fixture"
        cfg.sms_partner_id = "fixture"
        cfg.sms_shortcode = "T"
        cfg.save()
        message = "Your code is 234567"
        with patch("core.services.net.post_json", return_value=(200, message)) as gateway:
            log = send_sms("254712345678", message, cfg, system=True, sensitive=True)
        self.assertEqual(gateway.call_args.args[1]["message"], message)
        self.assertEqual(log.status, SmsLog.Status.SENT)
        log.refresh_from_db()
        self.assertNotIn("234567", log.message)
        self.assertNotIn("234567", log.response)

    def test_non_success_http_response_is_not_marked_sent(self):
        from core.models import SiteConfig, SmsLog
        from core.services.sms import send_sms
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.sms_api_key = "fixture"
        cfg.sms_partner_id = "fixture"
        cfg.sms_shortcode = "T"
        cfg.save()
        with patch("core.services.net.post_json", return_value=(403, "Denied")):
            log = send_sms("254712345678", "Your code is 234567", cfg,
                           system=True, sensitive=True)
        self.assertEqual(log.status, SmsLog.Status.FAILED)
        self.assertEqual(log.response, "HTTP 403")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EnrollmentDeliveryTests(TestCase):
    def test_enrollment_resends_are_throttled(self):
        from django.core import mail
        user = User.objects.create_user("enrollment", email="test@example.com")
        self.client.force_login(user)
        first = self.client.post(reverse("twofactor_setup"),
                                 {"action": "send_email", "email": user.email})
        self.assertEqual(first.status_code, 200)
        second = self.client.post(reverse("twofactor_setup"), {"action": "send_email",
                                   "email": "alternate@example.com"})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(TwoFactor.objects.get(user=user).delivery_email, user.email)

    @override_settings(DEBUG=False, EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_production_console_backend_cannot_issue_login_codes(self):
        user = User.objects.create_user("no_smtp", email="test@example.com")
        tf = TwoFactor.objects.create(user=user, method=TwoFactor.Method.EMAIL,
                                      delivery_email=user.email)
        with patch("django.core.mail.send_mail") as send:
            ok, _ = tf.send_code()
        self.assertFalse(ok)
        send.assert_not_called()
        tf.refresh_from_db()
        self.assertFalse(tf.otp_hash)
