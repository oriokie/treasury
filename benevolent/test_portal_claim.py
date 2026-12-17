"""Bulk portal invitations with a dry run, and members claiming their own
login with an SMS code (D2)."""
import datetime as dt
import re
from unittest import mock

from django.contrib.auth.models import Group, User
from django.contrib.messages import get_messages
from django.test import Client, TestCase
from django.urls import reverse

from core import roles
from core.models import SiteConfig
from departments.models import Department
from members.models import Member

from .models import (BenevolentScheme, MemberAccount, PortalAccessLog,
                     PortalClaimCode, SchemeMembership)
from .services import portal as portal_svc
from .services import portal_claim as claim_svc
from .services import registry as reg_svc


class ClaimFixture(TestCase):
    def setUp(self):
        fund = Department.objects.create(
            name="Benevolent Fund", slug="ben-fund",
            fund_type=Department.FundType.LOCAL, category=Department.Category.MINISTRY)
        self.officer = User.objects.create_superuser("tess", "t@x.test", "office-pass-1")
        self.officer.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
        self.scheme = BenevolentScheme.objects.create(
            name="Benevolent Scheme", code="BEN", fund=fund, created_by=self.officer,
            status=BenevolentScheme.Status.ACTIVE)
        self.ruth = self._enrol("Ruth Kerubo Momanyi", "0790301470")
        self.kevin = self._enrol("Kevin Ogega", "0716804186")
        self.nophone = self._enrol("Mary Nyaboke", "")
        self.outsider = Member.objects.create(name="Not Enrolled", phone="0711000000")

    def _enrol(self, name, phone):
        m = Member.objects.create(name=name, phone=phone)
        ms = reg_svc.register(self.scheme, m, joined_on=dt.date(2024, 1, 1))
        if ms.status != SchemeMembership.Status.ACTIVE:
            reg_svc.admit(ms, notify=False)
        return m


class BulkInviteTests(ClaimFixture):
    def test_plan_lists_who_and_why_not(self):
        portal_svc.invite(self.kevin)
        plan = claim_svc.bulk_plan()
        self.assertEqual([m.pk for m in plan["invite"]], [self.ruth.pk])
        skipped = {m.pk: why for m, why in plan["skipped"]}
        self.assertIn(self.nophone.pk, skipped)
        self.assertNotIn(self.kevin.pk, skipped)          # has a login: not listed
        self.assertNotIn(self.outsider.pk, skipped)       # not enrolled: not listed

    def test_dry_run_sends_nothing_and_the_run_invites_the_ticked(self):
        c = Client()
        c.force_login(self.officer)
        r = c.get(reverse("portal_admin_accounts"), {"bulk": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Dry run")
        self.assertEqual(MemberAccount.objects.count(), 0)
        r = c.post(reverse("portal_admin_accounts"), {
            "action": "bulk_invite",
            "member": [self.ruth.pk, self.kevin.pk, self.nophone.pk, self.outsider.pk]})
        self.assertRedirects(r, reverse("portal_admin_accounts"))
        self.assertEqual(set(MemberAccount.objects.values_list("member_id", flat=True)),
                         {self.ruth.pk, self.kevin.pk})

    def test_rechecks_at_invite_time(self):
        portal_svc.invite(self.ruth)
        invited, refused = claim_svc.bulk_invite([self.ruth.pk], actor=self.officer)
        self.assertEqual(invited, [])
        self.assertEqual(refused[0][1], "Already has a login")


@mock.patch("core.services.sms.send_sms")
class ClaimTests(ClaimFixture):
    def setUp(self):
        super().setUp()
        cfg = SiteConfig.get()
        cfg.portal_self_claim_enabled = True
        cfg.sms_enabled = True
        cfg.sms_api_key, cfg.sms_partner_id, cfg.sms_shortcode = "k", "p", "CHURCH"
        cfg.save()
        self.c = Client()

    def _code(self, send_sms):
        return re.search(r"\b(\d{6})\b", send_sms.call_args[0][1]).group(1)

    def test_off_by_default(self, send_sms):
        cfg = SiteConfig.get()
        cfg.portal_self_claim_enabled = False
        cfg.save()
        self.assertRedirects(self.c.get(reverse("portal_claim_start")), reverse("login"),
                             fetch_redirect_response=False)
        self.assertNotContains(self.c.get(reverse("login")), "portalClaimLink")

    def test_login_page_offers_it_when_on(self, send_sms):
        self.assertContains(self.c.get(reverse("login")), "portalClaimLink")

    def test_full_claim(self, send_sms):
        r = self.c.post(reverse("portal_claim_start"),
                        {"phone": "0790 301 470", "name": "ruth momanyi"})
        self.assertRedirects(r, reverse("portal_claim_verify"))
        self.assertEqual(send_sms.call_args[0][0], "254790301470")
        r = self.c.post(reverse("portal_claim_verify"), {
            "code": self._code(send_sms), "new_password": "Sabbath-Morning-77",
            "confirm_password": "Sabbath-Morning-77"})
        self.assertContains(r, 'id="claimUsername"')
        account = MemberAccount.objects.get(member=self.ruth)
        self.assertEqual(account.status, MemberAccount.Status.ACTIVE)
        self.assertTrue(account.user.check_password("Sabbath-Morning-77"))
        self.assertTrue(PortalAccessLog.objects.filter(
            account=account, action=PortalAccessLog.Action.CLAIMED).exists())
        self.assertTrue(self.c.login(username=account.user.username,
                                     password="Sabbath-Morning-77"))
        self.assertEqual(self.c.get(reverse("portal_giving")).status_code, 200)

    def test_same_answer_and_no_sms_when_nothing_matches(self, send_sms):
        for phone, name in [("0790301470", "Someone Else"),      # wrong name
                            ("0700999999", "Ruth Momanyi"),      # wrong phone
                            ("0790301470", "Ruth"),              # one word only
                            ("0711000000", "Not Enrolled")]:     # not in a scheme
            r = self.c.post(reverse("portal_claim_start"), {"phone": phone, "name": name},
                            follow=True)
            self.assertContains(r, "If those details match")
        send_sms.assert_not_called()
        self.assertFalse(PortalClaimCode.objects.exists())

    def test_wrong_code_answers_the_same_for_a_member_and_for_no_one(self, send_sms):
        def wrong_code_responses(phone, name):
            c = Client()
            c.post(reverse("portal_claim_start"), {"phone": phone, "name": name})
            out = []
            for _ in range(PortalClaimCode.MAX_VERIFY_ATTEMPTS):
                r = c.post(reverse("portal_claim_verify"), {
                    "code": "000000", "new_password": "x", "confirm_password": "x"})
                out.append((r.status_code, r.get("Location"),
                            [m.message for m in get_messages(r.wsgi_request)]))
            return out
        real = wrong_code_responses("0790301470", "Ruth Momanyi")
        nobody = wrong_code_responses("0700999999", "Nobody Here")
        if self._code(send_sms) == "000000":
            self.skipTest("the issued code happened to be 000000")
        self.assertEqual(real, nobody)

    def test_member_with_a_login_cannot_claim_again(self, send_sms):
        portal_svc.invite(self.ruth)
        self.c.post(reverse("portal_claim_start"),
                    {"phone": "0790301470", "name": "Ruth Momanyi"})
        send_sms.assert_not_called()

    def test_wrong_codes_run_out(self, send_sms):
        self.c.post(reverse("portal_claim_start"),
                    {"phone": "0790301470", "name": "Ruth Momanyi"})
        good = self._code(send_sms)
        bad = "000000" if good != "000000" else "111111"
        for _ in range(PortalClaimCode.MAX_VERIFY_ATTEMPTS):
            r = self.c.post(reverse("portal_claim_verify"), {
                "code": bad, "new_password": "x", "confirm_password": "x"})
        self.assertRedirects(r, reverse("portal_claim_start"))
        r = self.c.post(reverse("portal_claim_verify"), {
            "code": good, "new_password": "Sabbath-Morning-77",
            "confirm_password": "Sabbath-Morning-77"})
        self.assertFalse(MemberAccount.objects.filter(member=self.ruth).exists())

    def test_codes_per_phone_are_rate_limited(self, send_sms):
        for _ in range(claim_svc.MAX_CODES_PER_PHONE + 2):
            self.c.post(reverse("portal_claim_start"),
                        {"phone": "0790301470", "name": "Ruth Momanyi"})
        self.assertEqual(send_sms.call_count, claim_svc.MAX_CODES_PER_PHONE)

    def test_a_weak_password_is_refused_and_the_code_still_works(self, send_sms):
        self.c.post(reverse("portal_claim_start"),
                    {"phone": "0790301470", "name": "Ruth Momanyi"})
        code = self._code(send_sms)
        self.c.post(reverse("portal_claim_verify"), {
            "code": code, "new_password": "123", "confirm_password": "123"})
        self.assertFalse(MemberAccount.objects.filter(member=self.ruth).exists())
        r = self.c.post(reverse("portal_claim_verify"), {
            "code": code, "new_password": "Sabbath-Morning-77",
            "confirm_password": "Sabbath-Morning-77"})
        self.assertContains(r, 'id="claimUsername"')
