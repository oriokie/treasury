"""Merging a duplicate must preserve profile/tag data and both users' records."""
from django.contrib.auth.models import User, Group
from django.test import TestCase
from django.urls import reverse

from benevolent.models_portal import MemberAccount
from core.roles import TREASURER
from members.models import Household, Member, MemberTag
from members.services.matching import MemberMergeConflict, merge_members


class MergeWorkflowAuditTests(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("member_merge_audit", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)
        self.keep = Member.objects.create(name="MARY DOE")
        self.absorb = Member.objects.create(name="DOE MARY")

    def test_merge_keeps_roles_household_and_contact_if_kept_record_lacks_them(self):
        board = MemberTag.objects.create(name="Board")
        choir = MemberTag.objects.create(name="Choir")
        self.keep.tags.add(board)
        self.absorb.tags.add(choir)
        family = Household.objects.create(name="Doe family")
        self.absorb.household = family
        self.absorb.email = "mary@example.test"
        self.absorb.save()
        self.client.post(reverse("member_merge"), {"keep": self.keep.pk, "absorb": self.absorb.pk})
        self.keep.refresh_from_db()
        self.assertEqual(set(self.keep.tags.all()), {board, choir})
        self.assertEqual(self.keep.household, family)
        self.assertEqual(self.keep.email, "mary@example.test")
        self.assertFalse(Member.objects.filter(pk=self.absorb.pk).exists())

    def test_merge_refuses_two_portal_accounts_without_deleting_either(self):
        a = MemberAccount.objects.create(member=self.keep, user=User.objects.create_user("mary1"))
        b = MemberAccount.objects.create(member=self.absorb, user=User.objects.create_user("mary2"))
        with self.assertRaises(MemberMergeConflict):
            merge_members(self.keep, self.absorb)
        response = self.client.post(reverse("member_merge"), {
            "keep": self.keep.pk, "absorb": self.absorb.pk}, follow=True)
        self.assertContains(response, "Both records have a member portal account")
        self.assertEqual(MemberAccount.objects.filter(pk__in=[a.pk, b.pk]).count(), 2)
        self.assertEqual(Member.objects.filter(pk__in=[self.keep.pk, self.absorb.pk]).count(), 2)
