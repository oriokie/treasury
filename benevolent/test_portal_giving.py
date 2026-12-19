"""The portal's "My giving" and "My pledges" (D1), and the statement the
member sees matching the office's copy (D5)."""
import datetime as dt
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core import roles
from core.models import SiteConfig
from departments.models import Department
from giving.models import ContributionAttempt, Transaction
from members.models import Member
from pledges.models import Pledge, PledgeCampaign, PledgePayment

from .models import PortalAccessLog
from .test_portal_pages import PortalPageTestBase


def gift(member, amount, date, fund, **kw):
    return Transaction.objects.create(
        date=date, channel=Transaction.Channel.BANK,
        direction=Transaction.Direction.CREDIT, amount=Decimal(amount),
        confirmed=True, department=fund, member=member, **kw)


class PortalGivingTests(PortalPageTestBase):
    def setUp(self):
        super().setUp()
        self.tithe = Department.objects.create(
            name="Tithe", slug="tithe", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY)
        self.g1 = gift(self.ruth, "1500", dt.date(2025, 3, 2), self.tithe, mpesa_ref="RC1")
        self.g2 = gift(self.ruth, "500", dt.date(2025, 6, 8), self.fund, mpesa_ref="RC2")
        self.old = gift(self.ruth, "700", dt.date(2024, 5, 5), self.tithe, mpesa_ref="RC3")
        self.kevin = Member.objects.create(name="Kevin Ogega", phone="254716804186")
        self.other = gift(self.kevin, "9999", dt.date(2025, 3, 2), self.tithe,
                          mpesa_ref="RC4")
        gift(self.ruth, "300", dt.date(2025, 7, 1), self.tithe, mpesa_ref="RC5",
             excluded_from_income=True)

    def test_defaults_to_the_latest_year_with_giving_and_totals_it(self):
        r = self.client.get(reverse("portal_giving"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["year"], "2025")
        self.assertEqual(r.context["st"]["total"], Decimal("2000"))
        self.assertEqual([g.pk for g in r.context["page"]], [self.g2.pk, self.g1.pk])
        self.assertContains(r, 'id="givingStatement"')
        self.assertNotContains(r, "9,999")

    def test_all_years_and_a_past_year(self):
        r = self.client.get(reverse("portal_giving"), {"year": "all"})
        self.assertEqual(r.context["st"]["total"], Decimal("2700"))
        r = self.client.get(reverse("portal_giving"), {"year": "2024"})
        self.assertEqual(r.context["st"]["total"], Decimal("700"))

    def test_the_member_statement_matches_the_office_copy(self):
        r = self.client.get(reverse("portal_giving"), {"year": "2025"})
        office = User.objects.create_user("boss", password="x")
        office.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
        self.client.force_login(office)
        o = self.client.get(reverse("report_member", args=[self.ruth.pk]),
                            {"start": "2025-01-01", "end": "2025-12-31"}, follow=True)
        self.assertEqual(o.status_code, 200)
        # the office copy is the member_statement_v2 registry report
        sec = o.context["rendered"].sections[0]
        self.assertEqual(sec.total.cells["total"], r.context["st"]["total"])
        self.assertEqual(
            [(row.cells["fund"], row.cells["n"], row.cells["total"])
             for row in sec.rows],
            [(x["department__name"], x["n"], x["total"])
             for x in r.context["st"]["by_fund"]])

    def test_export_is_scoped_and_logged(self):
        r = self.client.get(reverse("portal_giving"), {"year": "2025", "export": "csv"})
        body = r.content.decode()
        self.assertIn("1500", body)
        self.assertNotIn("9999", body)
        self.assertTrue(PortalAccessLog.objects.filter(
            account=self.account, action=PortalAccessLog.Action.DOWNLOAD_STATEMENT).exists())
        r = self.client.get(reverse("portal_giving"), {"year": "2025", "export": "xlsx"})
        self.assertEqual(r.status_code, 200)

    def test_receipt_for_own_gift_only(self):
        r = self.client.get(reverse("portal_gift_receipt", args=[self.g1.pk]))
        self.assertContains(r, "RC1")
        r = self.client.get(reverse("portal_gift_receipt", args=[self.other.pk]))
        self.assertEqual(r.status_code, 403)

    def test_the_page_view_is_logged(self):
        self.client.get(reverse("portal_giving"))
        self.assertTrue(PortalAccessLog.objects.filter(
            account=self.account, action=PortalAccessLog.Action.VIEW_GIVING).exists())

    def test_office_users_cannot_open_the_portal_pages(self):
        self.client.force_login(self.treasurer)
        r = self.client.get(reverse("portal_giving"))
        self.assertNotEqual(r.status_code, 200)

    def test_nav_links_show_for_members(self):
        r = self.client.get(reverse("portal_home"))
        self.assertContains(r, 'id="navPortalGiving"')
        self.assertContains(r, 'id="navPortalPledges"')


class PortalPledgeTests(PortalPageTestBase):
    def setUp(self):
        super().setUp()
        self.building = Department.objects.create(
            name="Building", slug="building", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY)
        self.campaign = PledgeCampaign.objects.create(
            name="New sanctuary", target_department=self.building)
        self.pledge = Pledge.objects.create(
            campaign=self.campaign, member=self.ruth, amount=Decimal("10000"),
            status=Pledge.Status.ACTIVE)
        PledgePayment.objects.create(pledge=self.pledge, amount=Decimal("4000"))
        self.draft = Pledge.objects.create(
            campaign=self.campaign, member=self.ruth, amount=Decimal("999"),
            status=Pledge.Status.DRAFT)
        self.kevin = Member.objects.create(name="Kevin Ogega", phone="254716804186")
        self.kevins = Pledge.objects.create(
            campaign=self.campaign, member=self.kevin, amount=Decimal("5000"),
            status=Pledge.Status.ACTIVE)

    def _daraja_ready(self):
        cfg = SiteConfig.get()
        cfg.site_base_url = "https://church.example"
        cfg.pledge_match_mode = SiteConfig.PledgeMatchMode.AUTO
        cfg.save()
        return [mock.patch("giving.services.contrib_link.stk_ready",
                           return_value=(True, "")),
                mock.patch("giving.services.contrib_link.stk_push",
                           return_value=({"CheckoutRequestID": "ws_1",
                                          "ResponseCode": "0"}, None)),
                mock.patch("giving.services.contrib_link.stk_query",
                           return_value=(None, "offline"))]

    def test_shows_own_recognised_pledges_with_balances(self):
        r = self.client.get(reverse("portal_pledges"))
        self.assertEqual(r.status_code, 200)
        pks = [row["p"].pk for row in r.context["rows"]]
        self.assertEqual(pks, [self.pledge.pk])
        self.assertEqual(r.context["total_outstanding"], Decimal("6000"))
        self.assertEqual(r.context["total_paid"], Decimal("4000"))
        # No M-Pesa set up: no pay form, but the code to pay with.
        self.assertNotContains(r, "Pay by M-Pesa")
        self.assertContains(r, self.pledge.match_code)

    def test_pay_sends_a_prompt_to_the_campaign_fund_with_the_pledge_code(self):
        patches = self._daraja_ready()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        r = self.client.get(reverse("portal_pledges"))
        self.assertContains(r, "Pay by M-Pesa")
        r = self.client.post(reverse("portal_pledges"), {
            "pledge": self.pledge.pk, "amount": "2500", "phone": "0790301470"})
        self.assertRedirects(r, reverse("portal_pledges"))
        attempt = ContributionAttempt.objects.get()
        self.assertEqual(attempt.code, self.pledge.match_code)
        self.assertEqual(attempt.fund_id, self.building.pk)
        self.assertEqual(attempt.member, self.ruth)
        self.assertEqual(attempt.status, ContributionAttempt.Status.SENT)
        self.assertTrue(PortalAccessLog.objects.filter(
            account=self.account, action=PortalAccessLog.Action.PAY_PLEDGE).exists())
        # When the payment is confirmed it lands on this pledge.
        from giving.services.contrib_link import _book
        txn = _book(attempt, "RCPLEDGE1")
        self.assertEqual(txn.department_id, self.building.pk)
        self.assertEqual(txn.reference, self.pledge.match_code)
        self.assertEqual(self.pledge.paid, Decimal("6500"))
        r = self.client.get(reverse("portal_pledges"))
        self.assertEqual(len(r.context["attempts"]), 1)

    def test_cannot_pay_more_than_the_balance(self):
        patches = self._daraja_ready()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        self.client.post(reverse("portal_pledges"), {
            "pledge": self.pledge.pk, "amount": "6001", "phone": "0790301470"})
        self.assertFalse(ContributionAttempt.objects.exists())

    def test_cannot_pay_someone_elses_or_a_draft_pledge(self):
        patches = self._daraja_ready()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        for pk in (self.kevins.pk, self.draft.pk, "nonsense"):
            r = self.client.post(reverse("portal_pledges"), {
                "pledge": pk, "amount": "100", "phone": "0790301470"})
            self.assertEqual(r.status_code, 403)
        self.assertFalse(ContributionAttempt.objects.exists())

    def test_contribution_links_off_does_not_block_pledge_payment(self):
        cfg = SiteConfig.get()
        cfg.contrib_links_enabled = False
        cfg.contrib_fund_id = None
        cfg.save()
        patches = self._daraja_ready()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        from giving.services import contrib_link
        self.assertFalse(contrib_link.payment_ready(SiteConfig.get())[0])
        self.assertTrue(contrib_link.payment_ready(SiteConfig.get(), for_pledge=True)[0])

    # --- review follow-ups -------------------------------------------------

    def _start_attempt(self, mode):
        patches = self._daraja_ready()
        cfg = SiteConfig.get()
        cfg.pledge_match_mode = mode
        cfg.save()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        self.client.post(reverse("portal_pledges"), {
            "pledge": self.pledge.pk, "amount": "2500", "phone": "0790301470"})
        return ContributionAttempt.objects.get()

    def test_a_directed_payment_credits_the_pledge_in_suggest_mode(self):
        from giving.services.contrib_link import _book
        attempt = self._start_attempt(SiteConfig.PledgeMatchMode.SUGGEST)
        _book(attempt, "RCPLEDGE2")
        self.assertEqual(self.pledge.paid, Decimal("6500"))
        # booking the same receipt again credits nothing more
        _book(attempt, "RCPLEDGE2")
        self.assertEqual(self.pledge.paid, Decimal("6500"))

    def test_balances_reflect_a_payment_confirmed_on_this_page(self):
        attempt = self._start_attempt(SiteConfig.PledgeMatchMode.SUGGEST)
        from giving.services import contrib_link

        def confirm(a):
            contrib_link._book(a, "RCPLEDGE3")
            a.status = ContributionAttempt.Status.SUCCESS
            a.save()
            return a
        with mock.patch("giving.services.contrib_link.refresh_from_daraja", side_effect=confirm):
            r = self.client.get(reverse("portal_pledges"))
        self.assertEqual(r.context["total_paid"], Decimal("6500"))
        self.assertEqual(r.context["total_outstanding"], Decimal("3500"))
        self.assertEqual(attempt.pk, r.context["attempts"][0].pk)
