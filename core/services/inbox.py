"""The treasurer's Inbox: everything waiting on the signed-in user, in one list.

Recommendation B1. The app has a dozen separate work queues, each with its own
page and its own sidebar badge (the giving review queue, Sabbath
confirmations, held gifts, gifts without a name, bank debits, pending
expenses, liability documents, awaiting receipts, contribution attempts,
envelope batches, pledge approvals, member portal requests, benevolent review
tasks and the benevolent intake queue). This module reads each of them and
returns one combined list, so nobody has to visit thirteen pages to find out
what needs doing.

Two rules keep it honest:

* **Same definition as the queue.** Every source filters exactly as its own
  page and sidebar badge do (the filters are copied from
  ``core.context_processors`` and the queue views, and the tests compare the
  counts). The Inbox never invents its own idea of "waiting".
* **Only what you may act on.** A source is shown only when the user passes
  the permission of the page where the item is actioned. For pages whose
  class gate is a read permission, the source also names the act it leads to
  (allocating, approving), because seeing a queue is not the same as being
  able to clear it. A leader's pledge approvals are scoped by
  ``approval.approvable_for`` as on their own approval page.

Each source returns at most ``per_source`` items for display plus its true
total, so a queue of 400 rows costs one COUNT and one short SELECT.
"""
import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from django.urls import reverse

from core import roles


@dataclass
class InboxItem:
    source: str
    title: str
    detail: str
    when: dt.date
    url: str
    action: str
    amount: Decimal | None = None

    @property
    def age_days(self):
        return max((dt.date.today() - self.when).days, 0) if self.when else None


@dataclass
class InboxSource:
    key: str
    label: str
    url: str
    action: str
    total: int = 0
    amount: Decimal = Decimal(0)
    items: list = field(default_factory=list)


def _d(value):
    """A date from a date or a datetime (local date for aware datetimes)."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        from django.utils import timezone
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.date()
    return value


def _view_allows(view_cls, request):
    """Ask the queue page's own permission check, so the Inbox can never offer
    an item the page would refuse."""
    view = view_cls()
    view.request = request
    view.args, view.kwargs = (), {}
    try:
        return bool(view.test_func())
    except Exception:  # noqa: BLE001 - a broken gate means "not for you"
        return False


def _txn_label(t):
    return t.payer_name or t.reference or t.mpesa_ref or "Bank transaction"


def _txn_detail(t):
    ref = t.mpesa_ref or t.core_ref or t.reference or ""
    return " · ".join(filter(None, [t.get_channel_display(), ref]))


# --------------------------------------------------------------------------
# Sources. Each returns (queryset-or-list, total, amount, to_item) or None
# when the user may not act on it.
# --------------------------------------------------------------------------

def _review_queue(request):
    from giving.views import ReviewQueueView
    from giving.models import Transaction
    if not (_view_allows(ReviewQueueView, request) and roles.can_allocate(request.user)):
        return None
    # Same rows as ReviewQueueView.get_queryset: credits already receipted by
    # envelope or marked as a paper receipt are done and not on that page.
    qs = Transaction.objects.filter(allocation_status=Transaction.Status.REVIEW,
                                    direction=Transaction.Direction.CREDIT,
                                    processed_via_envelope=False, manual_receipt=False)
    url = reverse("queue")
    return ("queue", "Review queue", url, "Allocate", qs, "date",
            lambda t: (_txn_label(t), _txn_detail(t), t.date, url, t.amount))


def _sabbath(request):
    from giving.views import SabbathConfirmQueueView
    from giving.models import Transaction
    if not _view_allows(SabbathConfirmQueueView, request):
        return None
    qs = Transaction.objects.filter(sabbath_confirm_pending=True)
    url = reverse("sabbath_queue")
    return ("sabbath", "Sabbath confirmations", url, "Confirm the Sabbath", qs, "date",
            lambda t: (_txn_label(t), _txn_detail(t), t.date, url, t.amount))


def _held(request):
    from statements.views import AutoAllocationReviewView
    from giving.models import Transaction
    if not _view_allows(AutoAllocationReviewView, request):
        return None
    qs = Transaction.objects.filter(confirmed=False, statement_import__isnull=True)
    url = reverse("held_gifts_review")
    return ("held", "Gifts awaiting confirmation", url, "Confirm", qs, "date",
            lambda t: (_txn_label(t), _txn_detail(t), t.date, url, t.amount))


def _nameless(request):
    from giving.views import NamelessGiftQueueView
    from giving.models import Transaction
    if not _view_allows(NamelessGiftQueueView, request):
        return None
    qs = Transaction.objects.filter(
        channel=Transaction.Channel.BANK, direction=Transaction.Direction.CREDIT,
        member__isnull=True, name_not_required=False, excluded_from_income=False,
        is_banking=False, loan_receipt__isnull=True,
        is_reversed=False, is_reversal=False)
    url = reverse("nameless_queue")
    return ("nameless", "Gifts without a name", url, "Name the giver", qs, "date",
            lambda t: (_txn_label(t), _txn_detail(t), t.date, url, t.amount))


def _debits(request):
    from giving.views import DebitQueueView
    from giving.models import Transaction
    if not _view_allows(DebitQueueView, request):
        return None
    qs = Transaction.objects.filter(allocation_status=Transaction.Status.REVIEW,
                                    direction=Transaction.Direction.DEBIT,
                                    channel=Transaction.Channel.BANK)
    url = reverse("debit_queue")
    return ("debits", "Bank debits", url, "Classify", qs, "date",
            lambda t: (_txn_label(t), _txn_detail(t), t.date, url, t.amount))


def _contrib_attempts(request):
    from core.models import SiteConfig
    from giving.models import ContributionAttempt
    from giving.views_contrib import ContributionAttemptsView
    if not (SiteConfig.get().contrib_links_enabled and roles.is_treasurer(request.user)
            and _view_allows(ContributionAttemptsView, request)):
        return None
    qs = (ContributionAttempt.objects
          .exclude(status=ContributionAttempt.Status.SUCCESS).filter(followed_up=False))
    url = reverse("contrib_attempts")
    return ("contrib", "Contribution attempts", url, "Follow up", qs, "created_at",
            lambda a: (a.giver_name or a.phone or "Unknown giver",
                       f"{a.get_status_display()}" + (f" · {a.fund}" if a.fund_id else ""),
                       _d(a.created_at), url, a.amount))


def _expenses(request):
    from cashbook.models import Expense
    if not (roles.is_staff_role(request.user) and roles.can_approve(request.user)):
        return None
    qs = (Expense.objects.filter(status=Expense.Status.PENDING,
                                 doc_class=Expense.DocClass.EXPENSE)
          .select_related("department"))
    return ("expenses", "Pending expenses", reverse("expense_list") + "?status=PENDING",
            "Approve or reject", qs, "date",
            lambda x: (x.description,
                       " · ".join(filter(None, [x.department.name, x.claimant or x.payee])),
                       x.date, reverse("expense_detail", args=[x.pk]), x.amount))


def _fund_requests(request):
    """Leader expense claims and advance requests (C1): waiting for a decision,
    or approved and waiting to be paid."""
    from cashbook.models import FundRequest
    if not (roles.is_staff_role(request.user) and roles.can_approve(request.user)):
        return None
    qs = (FundRequest.objects.filter(status__in=FundRequest.OPEN)
          .select_related("department"))
    return ("fund_requests", "Leader requests", reverse("fund_request_list"),
            "Approve, return or pay", qs, "created_at",
            lambda x: (x.description,
                       " · ".join([x.get_kind_display(), x.claimant, x.department.name,
                                   x.get_status_display()]),
                       x.created_at.date(), reverse("fund_request_detail", args=[x.pk]),
                       x.amount))


def _budget_proposals(request):
    """Leader budget proposals (C2) waiting for a treasurer."""
    from departments.models import BudgetProposal
    if not (roles.is_staff_role(request.user) and roles.can_approve(request.user)):
        return None
    qs = (BudgetProposal.objects.filter(status=BudgetProposal.Status.SUBMITTED)
          .select_related("department"))
    return ("budget_proposals", "Budget proposals", reverse("budget_proposal_list"),
            "Approve or return", qs, "submitted_at",
            lambda x: (f"{x.department.name} {x.year} budget (v{x.version})",
                       f"{x.total:,.2f} proposed",
                       (x.submitted_at or x.created_at).date(),
                       reverse("budget_proposal_detail", args=[x.pk]), x.total))


def _liabilities(request):
    from cashbook.liabilities import LiabilityRegisterView
    from cashbook.models import Expense
    if not (_view_allows(LiabilityRegisterView, request) and roles.can_approve(request.user)):
        return None
    qs = (Expense.objects.filter(status=Expense.Status.PENDING,
                                 doc_class=Expense.DocClass.LIABILITY)
          .select_related("department"))
    return ("liabilities", "Liability transactions", reverse("liability_register"),
            "Approve", qs, "date",
            lambda x: (x.description, x.department.name, x.date,
                       reverse("expense_detail", args=[x.pk]), x.amount))


def _missing_receipts(request):
    from cashbook.services.receipts import missing_receipts_queryset
    # attaching a receipt is data entry; an auditor can see the queue but not
    # clear it, so it isn't "waiting on" them
    if not (roles.is_staff_role(request.user) and roles.can_enter_data(request.user)):
        return None
    today = dt.date.today()
    start = dt.date(today.year, 1, 1)
    qs = missing_receipts_queryset(start, today)
    url = reverse("missing_receipts") + f"?start={start}&end={today}"
    return ("receipts", "Awaiting receipts", url, "Attach a receipt", qs, "date",
            lambda x: (x.description,
                       " · ".join(filter(None, [x.department.name, x.claimant or x.payee])),
                       x.date, reverse("expense_detail", args=[x.pk]), x.amount))


def _envelope_batches(request):
    from envelopes.models import EnvelopeBatch
    if not roles.can_approve(request.user):
        return None
    qs = EnvelopeBatch.objects.filter(status__in=[EnvelopeBatch.Status.REVIEW,
                                                  EnvelopeBatch.Status.APPROVED])

    def item(b):
        verb = "Approve or return" if b.status == EnvelopeBatch.Status.REVIEW else "Post"
        return (f"Envelope batch #{b.pk}",
                f"{b.get_status_display()} · Sabbath {b.sabbath_date:%d %b %Y} · {verb}",
                _d(b.submitted_at) or _d(b.updated_at),
                reverse("envelope_batch_detail", args=[b.pk]), None)
    return ("batches", "Envelope batches", reverse("envelope_batch_list"),
            "Approve, return or post", qs, "submitted_at", item)


def _pledges(request):
    from pledges.services.approval import approvable_for
    if not (roles.is_staff_role(request.user) and roles.can_approve(request.user)):
        return None   # leaders have their own approval page and dashboard
    qs = approvable_for(request.user)
    return ("pledges", "Pledge approvals", reverse("pledge_approvals"), "Approve", qs,
            "created_at",
            lambda p: (p.member.name if p.member_id else (p.submitted_contact or "Pledge"),
                       p.campaign.name if p.campaign_id else "",
                       _d(p.created_at), reverse("pledge_detail", args=[p.pk]), p.amount))


def _portal_requests(request):
    from benevolent.models import PortalRequest
    if not roles.can_manage_benevolent(request.user):
        return None
    qs = (PortalRequest.objects
          .filter(status__in=[PortalRequest.Status.SUBMITTED,
                              PortalRequest.Status.UNDER_REVIEW]))
    return ("portal", "Member requests", reverse("portal_admin_queue"), "Review", qs,
            "submitted_at",
            lambda r: (r.subject or r.get_kind_display(),
                       f"{r.reference} · {r.get_status_display()}",
                       _d(r.submitted_at) or _d(r.created_at),
                       reverse("portal_admin_review", args=[r.pk]), None))


def _benevolent_tasks(request):
    from benevolent.models import BenevolentTask
    from benevolent.views_exceptions import TaskListView
    # Auditors may read the task list but cannot resolve a task, so the tasks
    # are only work waiting on someone who can.
    if not (_view_allows(TaskListView, request) and roles.can_manage_benevolent(request.user)):
        return None
    qs = BenevolentTask.objects.filter(status=BenevolentTask.Status.OPEN)
    url = reverse("benevolent_task_list")
    return ("tasks", "Benevolent review tasks", url, "Decide", qs, "created_at",
            lambda t: (t.title, t.get_severity_display(), _d(t.created_at), url, None))


def _intake(request):
    from benevolent.models_contrib import ContributionIntake
    from benevolent.views_engine import IntakeQueueView
    if not _view_allows(IntakeQueueView, request):
        return None
    qs = (ContributionIntake.objects.filter(status__in=ContributionIntake.OPEN_STATUSES)
          .select_related("transaction"))

    def item(i):
        t = i.transaction
        return ((_txn_label(t) if t else "Contribution"), i.get_status_display(),
                (t.date if t else _d(i.created_at)),
                reverse("benevolent_intake_item", args=[i.pk]),
                (t.amount if t else None))
    return ("intake", "Benevolent intake", reverse("benevolent_intake_queue"),
            "Match", qs, "created_at", item)


SOURCES = (_review_queue, _sabbath, _held, _nameless, _debits, _contrib_attempts,
           _expenses, _fund_requests, _budget_proposals, _liabilities, _missing_receipts, _envelope_batches, _pledges,
           _portal_requests, _benevolent_tasks, _intake)


def path_is_on(url):
    from core.modules import path_is_on as _on
    return _on(url)


def build_inbox(request, per_source=50, count_only=False, order="oldest"):
    """Every source the user may act on, each with its true total and up to
    ``per_source`` items (oldest first). Sources with nothing waiting are
    left out. ``count_only`` skips the amounts and rows: one COUNT a source."""
    from django.db.models import Sum
    out = []
    for fn in SOURCES:
        try:
            spec = fn(request)
        except Exception:  # noqa: BLE001 - one broken source mustn't hide the rest
            import logging
            logging.getLogger("treasury").exception("inbox source %s failed", fn.__name__)
            spec = None
        if spec is None:
            continue
        key, label, url, action, qs, order_field, to_item = spec
        if not path_is_on(url):
            continue   # its queue page belongs to a switched-off module
        if hasattr(qs, "count"):
            total = qs.count()
        else:
            total = len(qs)
        if not total:
            continue
        src = InboxSource(key=key, label=label, url=url, action=action, total=total)
        if count_only:
            out.append(src)
            continue
        model = getattr(qs, "model", None)
        has_amount = model is not None and any(f.name == "amount" for f in model._meta.fields)
        if has_amount:
            src.amount = qs.aggregate(s=Sum("amount"))["s"] or Decimal(0)
        # The cap applies after the requested ordering, so "largest first"
        # lists a source's largest items, not the largest of its oldest 50.
        if hasattr(qs, "order_by"):
            keys = (order_field, "pk")
            if order == "largest" and has_amount:
                keys = ("-amount",) + keys
            rows = qs.order_by(*keys)[:per_source]
        else:
            rows = list(qs)[:per_source]
        for obj in rows:
            title, detail, when, item_url, amount = to_item(obj)
            src.items.append(InboxItem(source=key, title=title, detail=detail,
                                       when=when, url=item_url, action=action,
                                       amount=amount))
        out.append(src)
    return out


def sort_items(sources, how="oldest"):
    """One list across sources. ``oldest`` puts the longest-waiting first and,
    on the same day, the largest amount first; ``largest`` is amount first."""
    items = [i for s in sources for i in s.items]
    far = dt.date.max
    if how == "largest":
        items.sort(key=lambda i: (-(i.amount or 0), i.when or far))
    else:
        items.sort(key=lambda i: (i.when or far, -(i.amount or 0)))
    return items


def inbox_total(request):
    """The number for the sidebar: everything waiting, across every source the
    user may act on."""
    return sum(s.total for s in build_inbox(request, count_only=True))
