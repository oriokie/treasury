"""Console operator regressions run entirely on the disposable control DB."""
from datetime import timedelta
from django.test import TestCase, override_settings
from django.utils import timezone
from console.models import Announcement, PlatformSettings, StaffUser
from console.tests import PLATFORM, make_staff, staff_client
from tenants.models import Church


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class OperatorTests(TestCase):
    databases = {"control"}

    def setUp(self):
        self.owner = make_staff("nina")
        self.client = staff_client(self.owner)

    def test_empty_code_list_cannot_become_a_broadcast(self):
        for codes in [", ,", "unknown,other"]:
            self.client.post("/console/announcements/", {"title": "Demo", "churches": codes})
        self.assertFalse(Announcement.objects.exists())
        self.client.post("/console/announcements/", {"title": "General", "churches": ""})
        self.assertTrue(Announcement.objects.get().all_churches)

    def test_invalid_schedule_never_publishes(self):
        for name in ["starts_at", "ends_at"]:
            self.client.post("/console/announcements/", {"title": "Demo", name: "2026-13-02T09:45"})
        self.assertFalse(Announcement.objects.exists())

    def test_scheduled_notice_is_not_reported_as_live(self):
        when = timezone.localtime() + timedelta(days=2)
        response = self.client.post("/console/announcements/", {
            "title": "Demo", "starts_at": when.strftime("%Y-%m-%dT%H:%M")}, follow=True)
        self.assertContains(response, "Scheduled for")
        self.assertNotContains(response, "Published. Churches see")

    def test_archived_hold_is_not_an_outstanding_release(self):
        Church.objects.create(code="hill", name="Hill", status=Church.ARCHIVED, update_held=True)
        from console.views import _nav
        items = [item for group, rows in _nav(self.owner) for item in rows]
        self.assertEqual(next(r["count"] for r in items if r["key"] == "releases"), 0)

    def test_account_rejects_incomplete_setup_and_stale_confirmation(self):
        for key in ["invalid!", ""]:
            r = self.client.post("/console/account/", {
                "action": "totp_confirm", "secret": key, "code": "111111"}, follow=True)
            self.assertContains(r, "Start again.")
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.totp_secret)

    def test_staff_management_cannot_disable_own_code(self):
        import pyotp
        self.owner.totp_secret = pyotp.random_base32()
        self.owner.save()
        response = self.client.get("/console/staff/")
        self.assertNotContains(response, 'value="reset_totp"')
        self.assertNotContains(response, 'value="off"')
        self.client.post("/console/staff/", {"action": "reset_totp", "id": self.owner.pk})
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.totp_secret)

    def test_expired_lock_is_not_displayed_as_current(self):
        staff = make_staff("helper", owner=False, locked_until=timezone.now()-timedelta(hours=1))
        self.assertNotContains(self.client.get("/console/staff/"), 'value="unlock"')
        staff.locked_until = timezone.now()+timedelta(minutes=10)
        staff.save()
        self.assertContains(self.client.get("/console/staff/"), 'value="unlock"')

    def test_staff_errors_do_not_write_bad_contacts_or_long_usernames(self):
        for changes in [{"username": "a"*61}, {"email": "not-an-email"}]:
            r = self.client.post("/console/staff/", dict(
                {"action": "add", "password": "Example-Demo-775", "username": "helper"},
                **changes), follow=True)
            self.assertContains(r, "flash error")
        self.assertEqual(StaffUser.objects.count(), 1)
        self.client.post("/console/staff/", {"action": "edited", "id": self.owner.pk,
                                             "email": "wrong"})
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.email, "")

    def test_sign_out_everywhere_ends_current_owner_session(self):
        r = self.client.post("/console/staff/", {"action": "signout", "id": self.owner.pk})
        self.assertEqual(r.url, "/console/login/")
        self.assertEqual(self.client.get("/console/").status_code, 302)

    def test_saved_settings_are_validated_and_tested_separately(self):
        self.assertContains(self.client.get("/console/settings/"), 'target="_blank"')
        self.client.post("/console/settings/", {"alert_email": "bad", "signup_open": "1"})
        self.assertFalse(PlatformSettings.get().signup_open)
        self.client.post("/console/settings/", {"alert_email": "admin@example.test", "signup_open": "1"})
        self.assertTrue(PlatformSettings.get().signup_open)
        staff = staff_client(make_staff("assistant", owner=False))
        self.assertContains(staff.get("/console/settings/"), 'class="settings-fields" disabled')
