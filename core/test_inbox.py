"""Recommendation B1: one Inbox for every work queue.

Pins three things: each source counts exactly what its own queue badge counts,
a user only sees sources they may act on, and the combined list sorts oldest
(then largest) first.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import RequestFactory, TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.roles import ASSISTANT, AUDITOR, TREASURER
from core.services.inbox import build_inbox, inbox_total, sort_items
from departments.models import Department
from giving.models import Transaction


def _inbox_on(on=True):
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    cfg.inbox_enabled = on
    cfg.save()


class InboxTests(TestCase):
    def setUp(self):
        _inbox_on()
        self.tr = User.objects.create_user("ib_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.asst = User.objects.create_user("ib_as", password="x")
        self.asst.groups.add(Group.objects.get_or_create(name=ASSISTANT)[0])
        self.aud = User.objects.create_user("ib_au", password="x")
        self.aud.groups.add(Group.objects.get_or_create(name=AUDITOR)[0])
        self.fund = Department.objects.create(name="Building", fund_type="LOCAL")
        today = dt.date.today()
        # two review-queue credits, one older and smaller
        Transaction.objects.create(date=today - dt.timedelta(days=10), channel="BANK",
                                   direction="CREDIT", amount=Decimal("100"),
                                   payer_name="OLD GIVER", allocation_status="REVIEW")
        Transaction.objects.create(date=today - dt.timedelta(days=2), channel="BANK",
                                   direction="CREDIT", amount=Decimal("9000"),
                                   payer_name="BIG GIVER", allocation_status="REVIEW")
        # one bank debit awaiting classification
        Transaction.objects.create(date=today - dt.timedelta(days=5), channel="BANK",
                                   direction="DEBIT", amount=Decimal("700"),
                                   payer_name="KPLC", allocation_status="REVIEW")
        # one pending expense
        self.exp = Expense.objects.create(
            date=today - dt.timedelta(days=4), department=self.fund,
            description="Cement", amount=Decimal("2500"), claimant="Deacon Mutua",
            status=Expense.Status.PENDING, recorded_by=self.asst)

    def _request(self, user):
        r = RequestFactory().get("/inbox/")
        r.user = user
        return r

    def _by_key(self, user):
        return {s.key: s for s in build_inbox(self._request(user))}

    def test_counts_match_the_queue_badges(self):
        self.client.force_login(self.tr)
        ctx = self.client.get(reverse("dashboard")).context
        src = self._by_key(self.tr)
        self.assertEqual(src["queue"].total, ctx["queue_badge"])
        self.assertEqual(src["debits"].total, ctx["debit_badge"])
        self.assertEqual(src["expenses"].total, ctx["expense_badge"])

    def test_treasurer_sees_approval_sources(self):
        src = self._by_key(self.tr)
        self.assertIn("expenses", src)
        self.assertEqual(src["expenses"].items[0].url,
                         reverse("expense_detail", args=[self.exp.pk]))
        self.assertEqual(src["queue"].amount, Decimal("9100"))

    def test_assistant_sees_queues_but_not_approvals(self):
        src = self._by_key(self.asst)
        self.assertIn("queue", src)        # assistants allocate
        self.assertNotIn("expenses", src)  # but don't approve

    def test_auditor_sees_nothing_actionable(self):
        self.assertEqual(self._by_key(self.aud), {})

    def test_oldest_first_then_largest(self):
        items = sort_items(build_inbox(self._request(self.tr)), "oldest")
        self.assertEqual(items[0].title, "OLD GIVER")
        dates = [i.when for i in items]
        self.assertEqual(dates, sorted(dates))
        items = sort_items(build_inbox(self._request(self.tr)), "largest")
        self.assertEqual(items[0].title, "BIG GIVER")

    def test_page_lists_items_and_filters_by_queue(self):
        self.client.force_login(self.tr)
        r = self.client.get(reverse("inbox"))
        self.assertContains(r, "OLD GIVER")
        self.assertContains(r, "Cement")
        r = self.client.get(reverse("inbox") + "?source=debits")
        self.assertContains(r, "KPLC")
        self.assertNotContains(r, "Cement")

    def test_count_endpoint_and_sidebar_link(self):
        self.client.force_login(self.tr)
        r = self.client.get(reverse("inbox_count"))
        self.assertEqual(r.json()["total"], inbox_total(self._request(self.tr)))
        self.assertGreaterEqual(r.json()["total"], 4)
        self.assertContains(self.client.get(reverse("dashboard")), 'id="navInbox"')

    def test_empty_inbox_says_so(self):
        Transaction.objects.all().delete()
        Expense.objects.all().delete()
        self.client.force_login(self.tr)
        r = self.client.get(reverse("inbox"))
        self.assertContains(r, "All clear")

    def test_per_source_cap_keeps_true_total(self):
        src = {s.key: s for s in build_inbox(self._request(self.tr), per_source=1)}
        self.assertEqual(src["queue"].total, 2)
        self.assertEqual(len(src["queue"].items), 1)
        self.assertEqual(src["queue"].items[0].title, "OLD GIVER")

    def test_largest_first_is_applied_before_the_cap(self):
        src = {s.key: s for s in build_inbox(self._request(self.tr), per_source=1,
                                               order="largest")}
        self.assertEqual(src["queue"].items[0].title, "BIG GIVER")

    def test_receipted_credits_are_not_review_work(self):
        Transaction.objects.create(date=dt.date.today(), channel="BANK", direction="CREDIT",
                                   amount=Decimal("50"), payer_name="ENVELOPE DONE",
                                   allocation_status="REVIEW", processed_via_envelope=True)
        Transaction.objects.create(date=dt.date.today(), channel="BANK", direction="CREDIT",
                                   amount=Decimal("60"), payer_name="PAPER DONE",
                                   allocation_status="REVIEW", manual_receipt=True)
        src = self._by_key(self.tr)["queue"]
        self.assertEqual(src.total, 2)
        self.assertEqual(src.amount, Decimal("9100"))

    def test_auditor_is_not_given_benevolent_tasks(self):
        from benevolent.models import BenevolentScheme, BenevolentTask
        fund = Department.objects.create(name="Welfare", slug="ib-welfare", fund_type="LOCAL")
        scheme = BenevolentScheme.objects.create(name="Welfare", code="IBW", fund=fund,
                                                 created_by=self.tr)
        BenevolentTask.objects.create(scheme=scheme, title="Check claim",
                                      status=BenevolentTask.Status.OPEN)
        self.assertNotIn("tasks", self._by_key(self.aud))
        self.assertIn("tasks", self._by_key(self.tr))


class InboxOnDemoDataTests(TestCase):
    """Every source must run against a full demo database without falling
    back to its error path (build_inbox logs and skips a broken source, which
    would otherwise hide a queue silently)."""

    def test_no_source_fails_on_seeded_data(self):
        _inbox_on()
        from django.core.management import call_command
        import io
        call_command("seed_demo", stdout=io.StringIO())
        call_command("seed_benevolent_demo", stdout=io.StringIO())
        u = User.objects.filter(is_superuser=True).first() or User.objects.create_superuser(
            "ib_su", "su@example.invalid", "x")
        r = RequestFactory().get("/inbox/")
        r.user = u
        with self.assertNoLogs("treasury", level="ERROR"):
            sources = build_inbox(r)
        self.assertTrue(sources)
        for s in sources:
            self.assertEqual(len(s.items), min(s.total, 50), s.key)
        self.client.force_login(u)
        self.assertEqual(self.client.get(reverse("inbox")).status_code, 200)


class InboxSettingTests(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("ibs_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)

    def test_off_by_default_hides_menu_and_page(self):
        from core.models import SiteConfig
        self.assertFalse(SiteConfig.get().inbox_enabled)
        self.assertNotContains(self.client.get(reverse("dashboard")), 'id="navInbox"')
        self.assertEqual(self.client.get(reverse("inbox")).status_code, 404)
        self.assertEqual(self.client.get(reverse("inbox_count")).json(), {"total": 0})

    def test_turned_on_shows_menu_and_page(self):
        _inbox_on()
        self.assertContains(self.client.get(reverse("dashboard")), 'id="navInbox"')
        self.assertEqual(self.client.get(reverse("inbox")).status_code, 200)

    def test_setting_is_on_the_settings_page(self):
        r = self.client.get(reverse("settings"))
        self.assertContains(r, 'name="inbox_enabled"')
