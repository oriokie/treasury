"""A page whose door is a READ permission must not quietly accept writes.

Recommendation #137d. A one-off sweep once found three real permission holes:
views gated by a read-only mixin (Auditors and other read-only roles pass it)
that also handled POST and changed data — the reconciliation worksheet, the bank
register's opening balance, and the register-exceptions actions. In every case
the template hid the buttons behind ``can_enter_data``, so the screen looked
right. A hidden button is not a permission.

This test makes that sweep permanent. It walks every routed class-based view,
finds the class that actually supplies its ``test_func`` (the permission the
mixin enforces), and lists those whose permission is one of the read mixins and
which also define ``post``/``put``/``patch``/``delete``. Each one must be in
``REVIEWED`` with the reason its write path is safe. A new one fails the build
until someone reads its ``post`` and either gates it properly or records why it
is fine. An entry that no longer applies also fails, so the list stays true.

Resolving the permission through the MRO, rather than reading base-class names
in the source, matters: a view can inherit a read mixin through a local base
class, or list a write mixin first so the read mixin's ``test_func`` never runs.
"""
from django.test import SimpleTestCase
from django.urls import URLResolver, get_resolver

from core import permissions as perm

READ_MIXINS = {
    perm.ReadAccessMixin, perm.ExecutiveAccessMixin, perm.ReportAccessMixin,
    perm.LoanViewMixin, perm.LiabilityViewMixin, perm.PaymentViewMixin,
    perm.PaymentReportMixin, perm.BenevolentViewMixin, perm.ElderRequiredMixin,
}
WRITE_METHODS = ("post", "put", "patch", "delete")

# dotted path -> why its write path is safe for a read-only user
REVIEWED = {
    "reports.views.budget_docs.BudgetReviewView":
        "post() saves only the review's notes and recommendations text, and "
        "refuses unless roles.can_approve (Treasurer); never a financial figure.",
    "reports.views.budget_docs.BudgetEstimatesView":
        "post() refuses unless roles.can_approve (Treasurer), and refuses when next "
        "year's budget is approved; it only copies this year's budget lines into "
        "next year's draft budget.",
    "assets.views.DepreciationRunsView":
        "post() refuses unless roles.can_approve (Treasurer) before any action.",
    "core.intelligence_views.InsightStatusView":
        "Dismisses or snoozes an insight: an audit-trailed annotation for the "
        "viewer, never a financial figure.",
    "core.views.AssistantAskView":
        "Answers a question; writes no durable state.",
    "core.views.ExecutiveDashboardView":
        "post() only redirects back to the page; writes nothing.",
    "core.views.TelegramSetPinView":
        "Writes only request.user's own Telegram PIN (self-service).",
    "pledges.views.PledgeApprovalQueueView":
        "approve_many() checks approval.may_approve per pledge and skips the rest.",
    "reports.admin_views.ToggleFavouriteView":
        "Writes only request.user's own favourite reports.",
    "reports.views.engine.EngineReportView":
        "Saving a dated copy requires a treasurer with export rights, current report "
        "and section access, and a matching preview.",
    "reports.views.dev_groups.DevGroupMembersView":
        "Emails the same read-only report to the group's leader; changes no data.",
    "reports.views.funds.FundThankSmsView":
        "post() checks is_treasurer itself before sending.",
    "statements.views.ReconciliationDetailView":
        "post() refuses unless roles.can_enter_data, before any action.",
    "statements.views_register.RegisterExceptionsView":
        "post() refuses unless can_enter_data, before any branch.",
    "statements.views_register.RegisterView":
        "post() refuses unless can_enter_data, before any branch.",
}


def _walk(patterns):
    for p in patterns:
        if isinstance(p, URLResolver):
            yield from _walk(p.url_patterns)
        else:
            yield p


def read_gated_writers():
    found = {}
    for pattern in _walk(get_resolver().url_patterns):
        cls = getattr(pattern.callback, "view_class", None)
        if cls is None:
            continue
        owner = next((k for k in cls.__mro__ if "test_func" in k.__dict__), None)
        if owner not in READ_MIXINS:
            continue
        if any(hasattr(cls, m) for m in WRITE_METHODS):
            found[f"{cls.__module__}.{cls.__qualname__}"] = owner.__name__
    return found


class ReadGatedWriteSweepTests(SimpleTestCase):
    def test_every_read_gated_writer_has_been_reviewed(self):
        found = read_gated_writers()
        new = sorted(set(found) - set(REVIEWED))
        self.assertEqual(new, [], (
            "These views are gated by a READ permission but accept writes. "
            "Gate the write inside post() (or use a write mixin), then add the "
            "view to REVIEWED with the reason it is safe:\n  "
            + "\n  ".join(f"{n} ({found[n]})" for n in new)))

    def test_reviewed_list_has_no_stale_entries(self):
        stale = sorted(set(REVIEWED) - set(read_gated_writers()))
        self.assertEqual(stale, [], (
            "These REVIEWED entries no longer match a read-gated view that "
            "writes; strike them off so the list stays true:\n  "
            + "\n  ".join(stale)))

    def test_every_entry_gives_a_reason(self):
        for name, reason in REVIEWED.items():
            self.assertTrue(reason.strip(), name)

    def test_the_sweep_can_see_a_violation(self):
        """Guard the guard: a read-gated class with post() must be detected."""
        from django.views import View

        class Planted(perm.ReadAccessMixin, View):
            def post(self, request):  # pragma: no cover - never routed
                return None

        owner = next(k for k in Planted.__mro__ if "test_func" in k.__dict__)
        self.assertIn(owner, READ_MIXINS)

        class WriteFirst(perm.DataEntryRequiredMixin, perm.ReadAccessMixin, View):
            def post(self, request):  # pragma: no cover
                return None

        owner = next(k for k in WriteFirst.__mro__ if "test_func" in k.__dict__)
        self.assertNotIn(owner, READ_MIXINS)
