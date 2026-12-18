"""Pages that mask phones or giver names must not pay a query per row.

Every other performance guard in this repository logs in as a superuser, and a
superuser holds every right without reading anything — so ``user_rights()``
never touched the database in those tests. An ordinary treasurer with a Profile
read their profiles again on every call, and ``display_phone`` calls it once
per row: the envelope ledger embeds every active member, so for a real office
user one page made ~1,500 identical queries (1.9 s on a mid-size register)
while the superuser tests saw 21.

These tests use exactly that kind of user. They also pin down the memo's
invalidation: a rights change made mid-request must be seen at once, the same
promise ``core.roles.user_roles`` makes for groups.
"""
from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext

from accounts.models import Profile
from core import roles
from core.rights import RIGHT_KEYS, has_right, user_rights
from members.models import Member


def _office_user(username="perf_rights_treasurer"):
    """A treasurer who is NOT a superuser and whose access comes from a
    Profile — the shape every real office login has."""
    user = User.objects.create_user(username, password="office-pass-1")
    user.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
    profile = Profile.objects.create(name=f"{username} profile",
                                     rights=list(RIGHT_KEYS))
    profile.users.add(user)
    return user, profile


class RightsMemoTests(TestCase):
    def setUp(self):
        self.user, self.profile = _office_user()

    def test_one_read_answers_every_call_on_the_same_instance(self):
        user_rights(self.user)  # first call reads profiles (and roles)
        with self.assertNumQueries(0):
            for _ in range(50):
                has_right(self.user, "view_member_phone_full")

    def test_callers_get_their_own_copy(self):
        mine = user_rights(self.user)
        mine.clear()
        self.assertTrue(user_rights(self.user))

    def test_editing_a_profile_mid_request_is_seen_at_once(self):
        self.assertTrue(has_right(self.user, "view_member_phone_full"))
        self.profile.rights = [r for r in RIGHT_KEYS if r != "view_member_phone_full"]
        self.profile.save()
        self.assertFalse(has_right(self.user, "view_member_phone_full"))

    def test_removing_the_user_from_a_profile_is_seen_at_once(self):
        self.assertTrue(has_right(self.user, "view_member_phone_full"))
        self.profile.users.remove(self.user)
        # back to the role-group fallback: a treasurer still holds it
        self.assertEqual(user_rights(self.user),
                         user_rights(User.objects.get(pk=self.user.pk)))

    def test_deleting_a_profile_is_seen_at_once(self):
        self.profile.rights = ["view_reports"]
        self.profile.save()
        self.assertEqual(user_rights(self.user), {"view_reports"})
        self.profile.delete()
        self.assertEqual(user_rights(self.user),
                         user_rights(User.objects.get(pk=self.user.pk)))

    def test_a_role_change_is_seen_at_once_for_a_user_without_profiles(self):
        user = User.objects.create_user("perf_rights_norole", password="office-pass-1")
        self.assertEqual(user_rights(user), set())
        user.groups.add(Group.objects.get_or_create(name=roles.AUDITOR)[0])
        self.assertIn("view_audit", user_rights(user))


class OfficeUserPagesStayFlat(TestCase):
    """The envelope ledger, member list and member search, measured as a
    non-superuser treasurer: adding members must not add queries."""

    ADDED = 40

    def setUp(self):
        self.user, _ = _office_user("perf_rights_pages")
        self._add_members("Base", 10)
        self.client = Client()
        self.client.force_login(self.user)

    def _add_members(self, prefix, n):
        for i in range(n):
            Member.objects.create(name=f"{prefix} Giver {i}",
                                  phone=f"2547{hash(prefix) % 100:02d}{i:06d}")

    def _queries(self, url):
        self.client.get(url)  # warm templates
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return len(ctx.captured_queries)

    def _assert_flat(self, url):
        before = self._queries(url)
        self._add_members("Growth", self.ADDED)
        after = self._queries(url)
        self.assertEqual(
            after, before,
            f"{url} went from {before} to {after} queries after adding "
            f"{self.ADDED} members — a query per row has crept back in.")
        return after

    def test_envelope_ledger_grid(self):
        n = self._assert_flat("/envelopes/ledger/")
        # was ~1,500 on a 1,500-member register before user_rights was memoised
        self.assertLess(n, 40)

    def test_member_list(self):
        self._assert_flat("/members/")

    def test_member_search(self):
        self._assert_flat("/members/search/?q=Giver")
