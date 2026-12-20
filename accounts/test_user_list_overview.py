"""The users page as an access overview: who holds what (role defaults or a
permission profile), account health filters, the CSV for an access review,
and the quick suspend/reinstate actions that return to the list."""
import datetime as dt

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile, TwoFactor, UserProfile


def _user(name, role="Assistant", **kw):
    u = User.objects.create_user(name, password="x", **kw)
    if role:
        u.groups.add(Group.objects.get_or_create(name=role)[0])
    return u


def _names(resp):
    return {r["u"].username for r in resp.context["rows"]}


class UserListOverviewTests(TestCase):
    def setUp(self):
        self.tr = _user("ov_tr", "Treasurer", is_superuser=True)
        self.c = Client()
        self.c.force_login(self.tr)
        self.url = reverse("user_list")
        # never signed in; no UserProfile row at all
        self.fresh = _user("ov_fresh")
        UserProfile.objects.filter(user=self.fresh).delete()
        # signed in long ago
        self.old = _user("ov_old")
        User.objects.filter(pk=self.old.pk).update(
            last_login=timezone.now() - dt.timedelta(days=200))
        # signed in yesterday, with 2FA
        self.recent = _user("ov_recent", "Auditor")
        User.objects.filter(pk=self.recent.pk).update(
            last_login=timezone.now() - dt.timedelta(days=1))
        tf = TwoFactor(user=self.recent, method="TOTP", confirmed=True)
        tf.set_secret("JBSWY3DPEHPK3PXP")
        tf.save()
        self.counters = Profile.objects.create(
            name="Counting team", rights=["view_reports", "count_envelopes"])
        self.counters.users.add(self.old)

    def test_active_includes_accounts_without_a_profile_row(self):
        self.assertIn("ov_fresh", _names(self.c.get(self.url, {"status": "active"})))

    def test_health_filters(self):
        self.assertEqual(
            {"ov_fresh", "ov_old"} - _names(self.c.get(self.url, {"status": "no2fa"})),
            set())
        self.assertNotIn("ov_recent", _names(self.c.get(self.url, {"status": "no2fa"})))
        self.assertEqual(_names(self.c.get(self.url, {"status": "dormant"})),
                         {"ov_old"})
        never = _names(self.c.get(self.url, {"status": "never"}))
        self.assertIn("ov_fresh", never)
        self.assertNotIn("ov_old", never)

    def test_health_band_counts_open_their_filter(self):
        r = self.c.get(self.url)
        health = {h["key"]: h["n"] for h in r.context["health"]}
        self.assertEqual(health["dormant"], 1)
        self.assertContains(r, 'href="?status=dormant"')

    def test_access_filter_and_column(self):
        r = self.c.get(self.url, {"access": str(self.counters.id)})
        self.assertEqual(_names(r), {"ov_old"})
        self.assertContains(r, "Counting team")
        self.assertContains(r, "2/")          # rights held from the profile
        defaults = _names(self.c.get(self.url, {"access": "defaults"}))
        self.assertIn("ov_fresh", defaults)
        self.assertNotIn("ov_old", defaults)

    def test_csv_follows_the_filters(self):
        r = self.c.get(self.url, {"status": "dormant", "export": "csv"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r["Content-Type"])
        body = r.content.decode()
        self.assertIn("Username,Name,Email", body)
        self.assertIn("ov_old", body)
        self.assertIn("Counting team", body)
        self.assertNotIn("ov_recent", body)

    def test_csv_needs_the_page_right(self):
        c = Client()
        c.force_login(_user("ov_aud", "Auditor"))
        r = c.get(self.url, {"export": "csv"})
        self.assertNotIn("text/csv", r.get("Content-Type", ""))

    def test_quick_suspend_returns_to_the_list(self):
        back = self.url + "?status=active"
        r = self.c.post(reverse("user_account_action", args=[self.old.pk, "lock"]),
                        {"reason": "moved", "next": back})
        self.assertRedirects(r, back, fetch_redirect_response=False)
        self.assertTrue(UserProfile.for_user(self.old).locked)
        r = self.c.post(reverse("user_account_action", args=[self.old.pk, "unlock"]),
                        {"next": back})
        self.assertRedirects(r, back, fetch_redirect_response=False)
        self.assertFalse(UserProfile.for_user(self.old).locked)

    def test_next_to_another_site_is_ignored(self):
        r = self.c.post(reverse("user_account_action", args=[self.old.pk, "lock"]),
                        {"next": "https://evil.example/"})
        self.assertRedirects(r, reverse("user_edit", args=[self.old.pk]),
                             fetch_redirect_response=False)

    def test_no_suspend_button_on_your_own_row(self):
        r = self.c.get(self.url, {"q": "ov_tr"})
        self.assertNotContains(
            r, reverse("user_account_action", args=[self.tr.pk, "lock"]))
        self.assertContains(r, ">you<")
