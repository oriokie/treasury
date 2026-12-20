"""The assistant answers within the asker's rights: giver names follow
"See giver identities", one person's giving follows "See individual member
giving statements", and report-context questions follow the report's own
access (including a profile's report groups). Also checks the page itself."""
import datetime as dt
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Profile
from core import roles
from core.models import SiteConfig
from core.rights import GROUP_RIGHTS
from core.services.assistant import _answer_rules, answer, suggestions_for
from departments.models import Department
from giving.models import Transaction
from members.models import Member


def _assistant_user(name, drop=(), **profile):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=roles.ASSISTANT)[0])
    rights = sorted(set(GROUP_RIGHTS[roles.ASSISTANT]) - set(drop))
    p = Profile.objects.create(name=f"{name} profile", rights=rights, **profile)
    p.users.add(u)
    return User.objects.get(pk=u.pk)


class _Books(TestCase):
    def setUp(self):
        self.fund = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.member = Member.objects.create(name="Grace Wanjiru")
        today = dt.date.today()
        Transaction.objects.create(
            date=today, service_sabbath=today, amount=Decimal("500"),
            direction="CREDIT", channel="CASH", confirmed=True,
            allocation_status="MANUAL", department=self.fund,
            member=self.member, payer_name="Grace Wanjiru")


class GiverIdentityTests(_Books):
    def test_names_shown_with_the_right(self):
        u = _assistant_user("full")
        d = _answer_rules("top givers this year", u)
        self.assertIn("GRACE WANJIRU", json.dumps(d).upper())

    def test_names_hidden_without_the_right(self):
        u = _assistant_user("masked", drop=("view_giver_identity",))
        d = _answer_rules("top givers this year", u)
        self.assertNotIn("GRACE", json.dumps(d).upper())
        self.assertIn("Giver 1", json.dumps(d))
        self.assertIn("hidden", d["text"])
        recent = _answer_rules("recent activity", u)
        self.assertNotIn("GRACE", json.dumps(recent).upper())

    def test_ai_routing_keeps_the_asker(self):
        cfg = SiteConfig.get()
        cfg.llm_enabled, cfg.llm_api_key = True, "k"
        cfg.save()
        u = _assistant_user("masked2", drop=("view_giver_identity",))
        with mock.patch("core.services.assistant._llm_call",
                        return_value=('{"intent": "top_givers", "period": "this year"}', None)):
            d = answer("who are our most generous people", u)
        self.assertEqual(d["source"], "ai_routed")
        self.assertNotIn("GRACE", json.dumps(d).upper())

    def test_suggestions_leave_out_what_would_be_refused(self):
        items = [i for g in suggestions_for(_assistant_user(
            "masked3", drop=("view_giver_identity",))) for i in g["items"]]
        self.assertFalse(any("giver" in i.lower() for i in items))
        items = [i for g in suggestions_for(_assistant_user("full2")) for i in g["items"]]
        self.assertTrue(any("giver" in i.lower() for i in items))


class MemberStatementTests(_Books):
    def test_individual_giving_with_the_right(self):
        d = _answer_rules("how much did grace give this year",
                          _assistant_user("stm"))
        self.assertIn("GRACE WANJIRU GAVE", d["text"].upper())

    def test_individual_giving_refused_without_the_right(self):
        u = _assistant_user("nostm", drop=("view_member_statements",))
        d = _answer_rules("how much did grace give this year", u)
        self.assertNotIn("500", json.dumps(d))
        self.assertIn("individual member giving statements", d["text"])
        # nor does a stray first name reveal the member's full name
        d = _answer_rules("grace", u)
        self.assertNotIn("WANJIRU", json.dumps(d).upper())


class ReportContextTests(TestCase):
    def test_a_report_outside_the_profile_groups_is_not_discussed(self):
        u = _assistant_user("scoped", report_groups=["cycle"])
        c = Client(); c.force_login(u)
        r = c.post(reverse("assistant_ask"), json.dumps(
            {"q": "summarise this", "report_key": "income_statement_v2"}),
            content_type="application/json")
        self.assertEqual(r.json()["source_label"], "No access")
        page = c.get(reverse("assistant") + "?report_key=income_statement_v2")
        self.assertNotContains(page, 'id="ctxBanner"')

    def test_page_names_the_open_report_by_title(self):
        u = User.objects.create_user("t", password="x", is_superuser=True)
        c = Client(); c.force_login(u)
        page = c.get(reverse("assistant") + "?report_key=daily_v2")
        self.assertContains(page, 'id="ctxBanner"')
        self.assertContains(page, "Answering about <strong>Daily")

    def test_question_is_capped(self):
        u = User.objects.create_user("t2", password="x", is_superuser=True)
        c = Client(); c.force_login(u)
        with mock.patch("core.services.assistant.answer",
                        return_value={"text": "ok"}) as ans:
            c.post(reverse("assistant_ask"), json.dumps({"q": "x" * 5000}),
                   content_type="application/json")
        self.assertEqual(len(ans.call_args[0][0]), 1000)
