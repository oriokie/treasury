"""Notifications go to the people whose role lets them act on them, never to
every office user."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import Notification, SiteConfig
from core.roles import ASSISTANT, AUDITOR, ELDER, LEADER, MEMBER, TREASURER
from core.services.notifications import notify, unread_count


def _user(name, *groups, **kw):
    u = User.objects.create_user(name, password="x", **kw)
    for g in groups:
        u.groups.add(Group.objects.get_or_create(name=g)[0])
    return u


class RoleBasedNotificationTests(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.notify_email_enabled = False
        cfg.require_2fa_for_treasurers = False
        cfg.save()
        self.tr = _user("nr_tr", TREASURER)
        self.asst = _user("nr_asst", ASSISTANT)
        self.aud = _user("nr_aud", AUDITOR)
        self.lead = _user("nr_lead", LEADER)
        self.elder = _user("nr_elder", ELDER)
        self.member = _user("nr_member", MEMBER)

    def _got(self, kind):
        return set(Notification.objects.filter(kind=kind)
                   .values_list("recipient__username", flat=True))

    def test_approvals_go_only_to_treasurers(self):
        notify("APPROVAL", "Expense awaiting approval")
        self.assertEqual(self._got("APPROVAL"), {"nr_tr"})

    def test_a_superuser_outside_the_treasurer_group_is_told(self):
        admin = User.objects.create_superuser("nr_admin", password="x")
        notify("APPROVAL", "Expense awaiting approval")
        self.assertEqual(self._got("APPROVAL"), {"nr_tr", "nr_admin"})
        self.assertEqual(unread_count(admin), 1)

    def test_no_one_qualifying_writes_nothing_rather_than_broadcasting(self):
        self.tr.groups.clear()
        notify("APPROVAL", "Expense awaiting approval")
        self.assertFalse(Notification.objects.exists())
        for u in (self.asst, self.aud, self.lead, self.elder):
            self.assertEqual(unread_count(u), 0)

    def test_advance_notices_go_to_whoever_manages_advances(self):
        notify("advance_line_deleted", "A line was deleted")
        self.assertEqual(self._got("advance_line_deleted"), {"nr_tr", "nr_asst"})

    def test_benevolent_case_notices_go_to_case_officers(self):
        notify("BENEVOLENT_CASE_SUBMITTED", "Case submitted")
        got = self._got("BENEVOLENT_CASE_SUBMITTED")
        self.assertIn("nr_tr", got)
        self.assertNotIn("nr_lead", got)
        self.assertNotIn("nr_elder", got)
        self.assertNotIn("nr_aud", got)
        self.assertNotIn("nr_member", got)

    def test_exclude_skips_the_person_who_caused_it(self):
        notify("advance_line_deleted", "A line was deleted", exclude=self.asst)
        self.assertEqual(self._got("advance_line_deleted"), {"nr_tr"})

    def test_explicit_recipients_are_honoured(self):
        notify("REJECTION", "Your expense was rejected", recipients=[self.lead])
        self.assertEqual(self._got("REJECTION"), {"nr_lead"})

    def test_old_broadcast_rows_show_only_to_treasurers(self):
        Notification.objects.create(kind="GENERAL", message="legacy broadcast")
        self.assertEqual(unread_count(self.tr), 1)
        for u in (self.asst, self.aud, self.lead, self.elder):
            self.assertEqual(unread_count(u), 0)
        self.client.force_login(self.lead)
        r = self.client.get(reverse("notifications"))
        self.assertNotContains(r, "legacy broadcast")
        # marking all read as a leader leaves the treasurer's copy unread
        self.client.post(reverse("notifications"))
        self.assertEqual(unread_count(self.tr), 1)
