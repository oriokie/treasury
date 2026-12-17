"""Member email, giving summaries with a cost estimate (D3), and households
with a family statement (D4)."""
import datetime as dt
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core.models import SiteConfig, SmsLog
from departments.models import Department
from giving.models import Transaction

from .models import GivingSummaryLog, Household, Member
from .services import giving_summaries as gs


def gift(member, amount, date, fund):
    return Transaction.objects.create(
        date=date, channel=Transaction.Channel.BANK,
        direction=Transaction.Direction.CREDIT, amount=Decimal(amount),
        confirmed=True, department=fund, member=member,
        allocation_status=Transaction.Status.MANUAL)


class Fixture(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("tr_gs", password="x", is_superuser=True)
        self.tr.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.tithe = Department.objects.create(name="Tithe", fund_type="LOCAL",
                                               category="MINISTRY")
        self.ruth = Member.objects.create(name="Ruth Momanyi", phone="0790301470")
        self.john = Member.objects.create(name="John Momanyi", phone="0716804186",
                                          email="john@example.org")
        self.nobody = Member.objects.create(name="No Contact")
        gift(self.ruth, "1500", dt.date(2026, 2, 3), self.tithe)
        gift(self.john, "2500", dt.date(2026, 3, 3), self.tithe)
        gift(self.nobody, "100", dt.date(2026, 3, 3), self.tithe)
        gift(self.ruth, "999", dt.date(2026, 5, 3), self.tithe)     # Q2: not in Q1
        self.c = Client()
        self.c.force_login(self.tr)


class SummaryTests(Fixture):
    def test_period_and_parts(self):
        self.assertEqual(gs.period_for("quarter", 2026, 1)[:2],
                         (dt.date(2026, 1, 1), dt.date(2026, 3, 31)))
        self.assertEqual(gs.period_for("quarter", 2026, 4)[:2],
                         (dt.date(2026, 10, 1), dt.date(2026, 12, 31)))
        self.assertEqual(gs.sms_parts("a" * 160), 1)
        self.assertEqual(gs.sms_parts("a" * 161), 2)
        self.assertEqual(gs.sms_parts("ş" * 71), 2)
        # GSM extension characters take two places each
        self.assertEqual(gs.sms_parts("a" * 158 + "{}"), 2)
        self.assertEqual(gs.sms_parts("a" * 156 + "{}"), 1)
        # an emoji outside the basic plane is two UTF-16 units
        self.assertEqual(gs.sms_parts("😀" * 35), 1)
        self.assertEqual(gs.sms_parts("😀" * 36), 2)

    def test_a_reserved_summary_is_not_sent_twice(self):
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.sms_api_key, cfg.sms_partner_id, cfg.sms_shortcode = "k", "p", "C"
        cfg.save()
        start, end, label = gs.period_for("quarter", 2026, 1)
        # Another Send has already claimed Ruth and is talking to the provider.
        GivingSummaryLog.objects.create(member=self.ruth, start=start, end=end,
                                        channel="SMS", total=Decimal("1500"),
                                        ok=False, detail=gs.SENDING)
        sent = SmsLog(to="x", message="m", status=SmsLog.Status.SENT)
        with mock.patch("core.services.sms.send_sms", return_value=sent) as send:
            gs.send(start, end, label, gs.CHANNEL_SMS, [self.ruth.pk], cfg=cfg)
        send.assert_not_called()

    def test_a_failed_send_can_be_retried(self):
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.sms_api_key, cfg.sms_partner_id, cfg.sms_shortcode = "k", "p", "C"
        cfg.save()
        start, end, label = gs.period_for("quarter", 2026, 1)
        failed = SmsLog(to="x", message="m", status=SmsLog.Status.FAILED)
        ok = SmsLog(to="x", message="m", status=SmsLog.Status.SENT)
        with mock.patch("core.services.sms.send_sms", return_value=failed):
            self.assertEqual(gs.send(start, end, label, gs.CHANNEL_SMS, [self.ruth.pk],
                                     cfg=cfg), (0, 1))
        with mock.patch("core.services.sms.send_sms", return_value=ok) as send:
            self.assertEqual(gs.send(start, end, label, gs.CHANNEL_SMS, [self.ruth.pk],
                                     cfg=cfg), (1, 0))
        self.assertEqual(send.call_count, 1)

    def test_plan_routes_counts_and_costs_without_sending(self):
        cfg = SiteConfig.get()
        cfg.sms_cost_per_message = Decimal("0.80")
        cfg.save()
        start, end, label = gs.period_for("quarter", 2026, 1)
        p = gs.plan(start, end, label, gs.CHANNEL_PREFER_EMAIL)
        by = {r["member"].pk: r for r in p["rows"]}
        self.assertEqual(by[self.ruth.pk]["channel"], "SMS")
        self.assertEqual(by[self.ruth.pk]["total"], Decimal("1500"))
        self.assertEqual(by[self.john.pk]["channel"], "EMAIL")
        self.assertEqual([m.pk for m, _ in p["skipped"]], [self.nobody.pk])
        self.assertEqual(p["sms_cost"], Decimal("0.80") * p["sms_parts"])
        self.assertFalse(SmsLog.objects.exists())

    def test_page_previews_then_sends_once(self):
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.sms_api_key, cfg.sms_partner_id, cfg.sms_shortcode = "k", "p", "C"
        cfg.save()
        r = self.c.get(reverse("giving_summaries"), {
            "preview": 1, "kind": "quarter", "year": 2026, "quarter": 1, "channel": "sms"})
        self.assertContains(r, 'id="summaryPlan"')
        self.assertContains(r, "1,500")
        self.assertFalse(GivingSummaryLog.objects.exists())
        sent = SmsLog(to="x", message="m", status=SmsLog.Status.SENT)
        with mock.patch("core.services.sms.send_sms", return_value=sent) as send:
            self.c.post(reverse("giving_summaries"), {
                "kind": "quarter", "year": 2026, "quarter": 1, "channel": "sms",
                "member": [self.ruth.pk, self.john.pk]})
            self.assertEqual(send.call_count, 2)
            self.assertIn("1,500", send.call_args_list[0][0][1] + send.call_args_list[1][0][1])
            # pressing again sends nothing more
            self.c.post(reverse("giving_summaries"), {
                "kind": "quarter", "year": 2026, "quarter": 1, "channel": "sms",
                "member": [self.ruth.pk, self.john.pk]})
            self.assertEqual(send.call_count, 2)
        self.assertEqual(GivingSummaryLog.objects.filter(ok=True).count(), 2)

    def test_email_summary(self):
        cfg = SiteConfig.get()
        cfg.email_enabled, cfg.email_host, cfg.email_from = True, "smtp.test", "t@x.test"
        cfg.save()
        with mock.patch("core.services.email.send_email", return_value=(True, "ok")) as send:
            sent, failed = gs.send(*gs.period_for("quarter", 2026, 1), gs.CHANNEL_EMAIL,
                                   [self.john.pk, self.ruth.pk])
        self.assertEqual((sent, failed), (1, 0))
        subject, body, to = send.call_args[0][:3]
        self.assertEqual(to, "john@example.org")
        self.assertIn("2,500", body)

    def test_only_treasurers(self):
        u = User.objects.create_user("viewer", password="x")
        c = Client()
        c.force_login(u)
        self.assertNotEqual(c.get(reverse("giving_summaries")).status_code, 200)

    def test_email_on_the_member_form(self):
        r = self.c.post(reverse("member_edit", args=[self.ruth.pk]), {
            "name": "Ruth Momanyi", "phone": "0790301470", "email": "ruth@example.org",
            "active": "on"})
        self.assertEqual(r.status_code, 302)
        self.ruth.refresh_from_db()
        self.assertEqual(self.ruth.email, "ruth@example.org")


class HouseholdTests(Fixture):
    def test_start_join_statement_and_leave(self):
        self.c.post(reverse("member_household", args=[self.ruth.pk]),
                    {"action": "new", "name": "Momanyi family"})
        self.ruth.refresh_from_db()
        hh = self.ruth.household
        self.assertEqual(hh.name, "Momanyi family")
        self.c.post(reverse("member_household", args=[self.john.pk]),
                    {"action": "join", "with_member": self.ruth.pk})
        self.john.refresh_from_db()
        self.assertEqual(self.john.household, hh)

        r = self.c.get(reverse("household_detail", args=[hh.pk]),
                       {"start": "2026-01-01", "end": "2026-12-31"})
        self.assertEqual(r.context["st"]["total"], Decimal("4999"))
        people = {row["member"].pk: row["total"] for row in r.context["st"]["people"]}
        self.assertEqual(people, {self.ruth.pk: Decimal("2499"), self.john.pk: Decimal("2500")})
        self.assertContains(r, 'id="givingStatement"')

        # a member's own figures are unchanged by being in a household
        self.assertEqual(Transaction.objects.filter(member=self.ruth).count(), 2)
        self.c.post(reverse("member_household", args=[self.john.pk]), {"action": "leave"})
        self.john.refresh_from_db()
        self.assertIsNone(self.john.household)
        self.assertEqual(Household.objects.count(), 1)

    def test_pages_render(self):
        hh = Household.objects.create(name="Test family")
        self.ruth.household = hh
        self.ruth.save()
        self.assertContains(self.c.get(reverse("household_list")), "Test family")
        self.assertContains(self.c.get(reverse("member_detail", args=[self.ruth.pk])),
                            'id="householdCard"')
        self.assertEqual(self.c.get(reverse("household_detail", args=[hh.pk])).status_code, 200)
