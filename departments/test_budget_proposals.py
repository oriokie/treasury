"""C2: leaders propose a fund's budget; a treasurer approves or returns it;
approved and revised versions are kept."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import Notification, YearEndClose
from core.roles import LEADER, TREASURER

from . import budget_proposals as svc
from .models import Budget, BudgetLine, BudgetProposal, Department, DepartmentLeadership

NEXT = dt.date.today().year + 1
S = BudgetProposal.Status


class BudgetProposalTests(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("bp_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.lead = User.objects.create_user("bp_ld", password="x")
        self.lead.groups.add(Group.objects.get_or_create(name=LEADER)[0])
        self.fund = Department.objects.create(
            name="Youth", slug="bp-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY)
        self.other = Department.objects.create(
            name="Choir", slug="bp-choir", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY)
        DepartmentLeadership.objects.create(user=self.lead, department=self.fund)
        b = Budget.objects.create(year=NEXT - 1, department=self.fund, amount=Decimal("900"))
        BudgetLine.objects.create(budget=b, name="Camp", amount=Decimal("600"))
        BudgetLine.objects.create(budget=b, name="Snacks", amount=Decimal("300"))

    def _open(self, dept=None):
        self.client.force_login(self.lead)
        r = self.client.post(reverse("leader_budget_proposals"),
                             {"department": (dept or self.fund).pk, "year": NEXT})
        return r

    def _lines(self, action="submit", **extra):
        p = BudgetProposal.objects.get(status__in=[S.DRAFT, S.RETURNED, S.SUBMITTED])
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {
            "action": action, "line_name": ["Camp", "Snacks", ""],
            "line_amount": ["700", "1,200", ""], "line_category": ["", "", ""],
            "line_quarter": ["Q2", "", ""], "line_note": ["", "", ""], "note": "More youth",
            **extra})
        p.refresh_from_db()
        return p

    def test_new_proposal_starts_from_last_years_lines(self):
        self._open()
        p = BudgetProposal.objects.get()
        self.assertEqual(p.year, NEXT)
        self.assertEqual(sorted(p.lines.values_list("name", flat=True)), ["Camp", "Snacks"])
        self.assertEqual(p.total, Decimal("900"))
        self.assertFalse(Budget.objects.filter(year=NEXT).exists())  # nothing written

    def test_leader_cannot_propose_for_another_fund(self):
        self._open(dept=self.other)
        self.assertFalse(BudgetProposal.objects.exists())

    def test_submit_notifies_and_locks_editing(self):
        self._open()
        p = self._lines()
        self.assertEqual(p.status, S.SUBMITTED)
        self.assertEqual(p.total, Decimal("1900"))
        self.assertTrue(Notification.objects.filter(recipient=self.tr, kind="APPROVAL").exists())
        with self.assertRaises(svc.ProposalError):
            svc.save(p, [])

    def test_bad_amount_is_refused_without_losing_lines(self):
        self._open()
        p = BudgetProposal.objects.get()
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {
            "action": "save", "line_name": ["Camp"], "line_amount": ["lots"]})
        self.assertEqual(p.lines.count(), 2)

    def test_approve_writes_budget_and_keeps_versions(self):
        self._open()
        p = self._lines()
        self.client.force_login(self.tr)
        self.client.post(reverse("budget_proposal_act", args=[p.pk]), {"action": "approve"})
        p.refresh_from_db()
        self.assertEqual(p.status, S.APPROVED)
        b = Budget.objects.get(year=NEXT, department=self.fund)
        self.assertEqual(b.amount, Decimal("1900"))
        self.assertEqual(b.lines_total, Decimal("1900"))
        self.assertTrue(Notification.objects.filter(recipient=self.lead,
                                                    message__icontains="approved").exists())
        # a revision: v2 starts from the approved figures, approval supersedes v1
        self.client.force_login(self.lead)
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {"action": "revise"})
        v2 = BudgetProposal.objects.get(version=2)
        self.assertEqual(v2.total, Decimal("1900"))
        self.client.post(reverse("leader_budget_proposal", args=[v2.pk]), {
            "action": "submit", "line_name": ["Camp"], "line_amount": ["500"]})
        svc.approve(BudgetProposal.objects.get(pk=v2.pk), self.tr)
        p.refresh_from_db()
        self.assertEqual(p.status, S.SUPERSEDED)
        self.assertEqual(p.total, Decimal("1900"))  # the old version is intact
        b.refresh_from_db()
        self.assertEqual(b.amount, Decimal("500"))
        self.assertEqual(BudgetProposal.objects.get(pk=v2.pk).replaced_total, Decimal("1900"))

    def test_return_requires_note_then_resubmit(self):
        self._open()
        p = self._lines()
        self.client.force_login(self.tr)
        url = reverse("budget_proposal_act", args=[p.pk])
        self.client.post(url, {"action": "return", "note": ""})
        p.refresh_from_db()
        self.assertEqual(p.status, S.SUBMITTED)
        self.client.post(url, {"action": "return", "note": "Camp is too high"})
        p.refresh_from_db()
        self.assertEqual(p.status, S.RETURNED)
        self.client.force_login(self.lead)
        p = self._lines()
        self.assertEqual(p.status, S.SUBMITTED)

    def test_recall_back_to_draft(self):
        self._open()
        p = self._lines()
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {"action": "recall"})
        p.refresh_from_db()
        self.assertEqual(p.status, S.DRAFT)

    def test_guards(self):
        self._open()
        p = self._lines()
        # leader can't approve
        self.client.post(reverse("budget_proposal_act", args=[p.pk]), {"action": "approve"})
        p.refresh_from_db()
        self.assertEqual(p.status, S.SUBMITTED)
        # nobody approves their own
        own = svc.start(self.fund, NEXT - 1, self.tr)
        svc.submit(own)
        with self.assertRaises(svc.ProposalError):
            svc.approve(own, self.tr)
        # closed years can't change
        YearEndClose.objects.create(year=NEXT, closed_by=self.tr)
        with self.assertRaises(svc.ProposalError):
            svc.approve(p, self.tr)

    def test_inbox_nav_and_pages(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.inbox_enabled = True
        cfg.save()
        self._open()
        p = self._lines()
        self.client.force_login(self.tr)
        r = self.client.get(reverse("inbox"))
        self.assertContains(r, "Budget proposals")
        r = self.client.get(reverse("budget_proposal_detail", args=[p.pk]))
        self.assertContains(r, 'id="approveProposal"')
        self.assertContains(r, 'id="proposalCompare"')
        self.assertContains(self.client.get(reverse("budget")), 'id="budgetProposalsLink"')
        self.client.force_login(self.lead)
        r = self.client.get(reverse("leader_budget_proposals"))
        self.assertContains(r, 'id="navLeaderBudget"')
        self.assertContains(self.client.get(reverse("leader_budget_proposal", args=[p.pk])),
                            'id="recallProposal"')


class BudgetProposalFollowUpTests(BudgetProposalTests):
    """Review follow-ups: funding sources survive approval, an over-long
    proposal is refused rather than cut, and a stale recall can't reopen an
    approved version."""

    def test_funding_source_is_kept_through_approval(self):
        lcb = Department.objects.create(name="Local Church Budget", slug="bp-lcb",
                                        fund_type=Department.FundType.LOCAL)
        BudgetLine.objects.filter(name="Camp").update(source_fund=lcb)
        self._open()
        p = BudgetProposal.objects.get()
        camp = p.lines.get(name="Camp")
        self.assertEqual(camp.source_fund, lcb)
        # the leader's form carries it through a save
        page = self.client.get(reverse("leader_budget_proposal", args=[p.pk]))
        self.assertContains(page, f'name="line_source" value="{lcb.pk}"')
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {
            "action": "submit", "line_name": ["Camp", "Snacks"],
            "line_amount": ["600", "300"], "line_category": ["", ""],
            "line_quarter": ["", ""], "line_note": ["", ""],
            "line_source": [str(lcb.pk), ""], "note": ""})
        p.refresh_from_db()
        self.client.force_login(self.tr)
        svc.approve(p, self.tr)
        line = BudgetLine.objects.get(budget__year=NEXT, name="Camp")
        self.assertEqual(line.source_fund, lcb)
        self.assertIsNone(BudgetLine.objects.get(budget__year=NEXT, name="Snacks").source_fund)

    def test_too_many_lines_are_refused_not_dropped(self):
        self._open()
        p = BudgetProposal.objects.get()
        n = svc.MAX_LINES + 1
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {
            "action": "save", "line_name": [f"L{i}" for i in range(n)],
            "line_amount": ["1"] * n, "line_category": [""] * n,
            "line_quarter": [""] * n, "line_note": [""] * n, "note": ""})
        self.assertEqual(sorted(p.lines.values_list("name", flat=True)), ["Camp", "Snacks"])

    def test_stale_recall_cannot_reopen_an_approved_version(self):
        self._open()
        p = self._lines()
        stale = BudgetProposal.objects.get(pk=p.pk)      # loaded before approval
        svc.approve(BudgetProposal.objects.get(pk=p.pk), self.tr)
        with self.assertRaises(svc.ProposalError):
            svc.recall(stale)
        self.assertEqual(BudgetProposal.objects.get(pk=p.pk).status, S.APPROVED)
