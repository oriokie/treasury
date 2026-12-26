from django.conf import settings
from . import roles
from .models import SiteConfig


def site_context(request):
    user = getattr(request, "user", None)
    cfg = SiteConfig.get()
    ctx = {
        "SITE_NAME": settings.SITE_NAME,
        "APP_VERSION": __import__("core.version", fromlist=["version_string"]).version_string(),
        "APP_WHATS_NEW": __import__("core.version", fromlist=["whats_new"]).whats_new(),
        "CHURCH_NAME": cfg.church_name or settings.CHURCH_NAME,
        "FIELD_NAME": cfg.field_name,
        "CHURCH_ADDRESS": cfg.church_address,
        "CHURCH_CONTACT": cfg.church_contact,
        "CURRENCY": cfg.currency_symbol or "KSh",
        "REPORT_FOOTER_NOTE": cfg.report_footer_note,
        "cfg": cfg,
        "show_mpesa_ref": cfg.show_mpesa_ref,
        "sms_enabled": cfg.sms_active,
        "enable_dev_groups": cfg.enable_dev_groups,
        "is_treasurer": roles.is_treasurer(user) if user else False,
        "can_enter_data": roles.can_enter_data(user) if user else False,
        "is_auditor": roles.is_auditor(user) if user else False,
        "is_leader": roles.is_leader(user) if user else False,
        "is_elder": roles.is_elder(user) if user else False,
        "is_staff_role": roles.is_staff_role(user) if user else False,
        # The member self-service portal. `is_portal_member` drives the whole
        # navigation branch, so a member never sees a link to a page the
        # confinement middleware would only bounce them away from.
        "is_portal_member": roles.is_portal_member(user) if user else False,
    }
    if ctx["is_portal_member"]:
        try:
            from benevolent.models import PortalRequest
            account = roles.member_account(user)
            ctx["portal_account"] = account
            ctx["portal_action_needed"] = PortalRequest.objects.filter(
                account=account,
                status=PortalRequest.Status.INFO_NEEDED).count()
        except Exception:
            ctx["portal_action_needed"] = 0
    elif user is not None and getattr(user, "is_authenticated", False):
        # The office's own counter: how much member post is waiting. Cheap, and
        # only computed for a login that could actually action it.
        try:
            if roles.can_manage_benevolent(user):
                from benevolent.models import PortalRequest
                ctx["portal_queue_count"] = PortalRequest.objects.filter(
                    status__in=[PortalRequest.Status.SUBMITTED,
                                PortalRequest.Status.UNDER_REVIEW]).count()
        except Exception:
            pass
    # The sidebar's top section (B4): the signed-in user's favourite reports,
    # and which "most used" set to show for their role.
    ctx["nav_favourites"] = []
    ctx["nav_role"] = ""
    # The user's own pinned pages (kept on their preferences row, already read
    # for this page) and whether the page shown is one of them, for the star.
    ctx["nav_fav_pages"] = []
    ctx["fav_here"] = False
    if user and getattr(user, "is_authenticated", False) and not ctx["is_portal_member"]:
        try:
            from .services.favourites import pages_for
            from .models import UserPreference as _UP
            from .modules import path_is_on
            # a pinned page of a switched-off module waits, hidden, until the
            # module comes back
            ctx["nav_fav_pages"] = [p for p in pages_for(user, _UP.get_for(user))
                                    if path_is_on(p["path"])]
            here = request.get_full_path()
            ctx["fav_here"] = any(p["path"] == here for p in ctx["nav_fav_pages"])
        except Exception:  # noqa: BLE001 — the sidebar must always render
            pass
    if ctx["is_staff_role"] and not ctx["is_leader"] and not ctx["is_elder"]:
        ctx["nav_role"] = ("treasurer" if ctx["is_treasurer"]
                           else "auditor" if ctx["is_auditor"] and not ctx["can_enter_data"]
                           else "entry")
        try:
            from core.reporting import registry
            from core.modules import report_allowed as _module_report_allowed
            from reports.models import ReportFavourite
            for key in ReportFavourite.objects.filter(user=user).values_list(
                    "report_key", flat=True)[:6]:
                r = registry.get(key)
                if r is None and key.startswith("def__"):
                    # Designed reports are registered lazily, per worker, the
                    # first time they are opened; resolve a starred one from
                    # its saved definition so it shows after a restart too.
                    from reports.views.engine import EngineReportView
                    r = EngineReportView._resolve_definition(key)
                if r is not None and _module_report_allowed(r):
                    ctx["nav_favourites"].append({"key": key, "title": r.title})
        except Exception:  # noqa: BLE001 — the sidebar must always render
            pass
    # Settings -> Modules: `mod.loans` is true when the Loans module can be
    # seen (on or read-only); `mod_writable.loans` when it can be changed.
    from . import modules as _modules
    ctx["mod"], ctx["mod_writable"] = _modules.context()
    from . import rights as _rights
    _granted = _rights.user_rights(user) if user else set()
    ctx["rights"] = _granted
    ctx["can"] = {k: (k in _granted) for k in _rights.RIGHT_KEYS}
    # The Reports group in the sidebar: the catalogue's short list, so the
    # sidebar and the /reports/ page never disagree about names or links.
    ctx["report_nav"] = []
    if ctx["is_staff_role"] and ctx["can"].get("view_reports"):
        try:
            from reports.catalogue import sidebar_items
            ctx["report_nav"] = sidebar_items(user)
        except Exception:  # noqa: BLE001 — the sidebar must always render
            pass
    # per-user workspace preferences (appearance, a11y, tables, notifications)
    try:
        from .models import UserPreference
        ctx["prefs"] = UserPreference.get_for(user)
    except Exception:  # noqa: BLE001 — table may not exist yet (migrations)
        ctx["prefs"] = None
    # for a leader who leads exactly one department, expose it so the nav can
    # label and link straight to that department
    ctx["leader_single_dept"] = None
    ctx["leader_primary_dept"] = None
    try:
        from core import roles as _roles
        if user and getattr(user, "is_authenticated", False) and _roles.is_leader(user):
            from departments.models import departments_led_by
            led = list(departments_led_by(user))
            if len(led) == 1:
                ctx["leader_single_dept"] = led[0]
            # primary = a root of the led set (parent not also led), else first
            if led:
                led_ids = {d.id for d in led}
                roots = [d for d in led if d.parent_id not in led_ids]
                ctx["leader_primary_dept"] = roots[0] if roots else led[0]
            # conditional Loans menu: only when the leader actually has a loan
            # on one of their funds (never show an empty loans page)
            try:
                from loans.services.loans import user_has_accessible_loans
                ctx["leader_has_loans"] = user_has_accessible_loans(user)
            except Exception:  # noqa: BLE001
                ctx["leader_has_loans"] = False
            # Pledges appear for a leader only when there is something to see:
            # a campaign open on one of their funds, or pledges already made to
            # one. An empty menu item is a promise the page cannot keep.
            try:
                from pledges.models import Pledge, PledgeCampaign
                led_all = {d.id for d in led}
                from departments.models import Department
                led_all |= set(Department.objects
                               .filter(parent_id__in=led_all)
                               .values_list("id", flat=True))
                ctx["leader_has_pledges"] = (
                    PledgeCampaign.objects.filter(
                        target_department_id__in=led_all,
                        status=PledgeCampaign.Status.ACTIVE).exists()
                    or Pledge.objects.filter(
                        campaign__target_department_id__in=led_all).exists())
                ctx["leader_pledge_approvals"] = Pledge.objects.filter(
                    campaign__target_department_id__in=led_all,
                    status=Pledge.Status.DRAFT).count()
            except Exception:  # noqa: BLE001
                ctx["leader_has_pledges"] = False
                ctx["leader_pledge_approvals"] = 0
    except Exception:  # noqa: BLE001
        pass
    ctx["phone_full"] = ("view_member_phone_full" in _granted) or bool(getattr(user, "is_superuser", False))
    # Every badge below counts something on an office page. A portal member can
    # reach none of those pages, so computing them was six queries per portal
    # render for numbers they must never be shown — `notif_badge` in particular
    # counted broadcast notifications naming other members' benevolent cases.
    if user and user.is_authenticated and not ctx["is_portal_member"]:
        if user.is_superuser or user.groups.filter(name="Treasurer").exists():
            try:
                from core.services.updates import platform_managed, update_available
                avail, tag, cur = (False, None, None) if platform_managed() \
                    else update_available()
                if avail:
                    ctx["update_available"] = tag
            except Exception:
                pass
        from django.db.models import Count, Q
        from giving.models import Transaction
        from cashbook.models import Expense
        # Consolidated badge counts. These used to be four separate COUNT queries
        # against Transaction and two against Expense — six fixed queries on every
        # page. They are now two grouped aggregates (one per model), which both
        # cuts the per-page query count AND leaves room for the benevolent task
        # badge below to be added without growing the total. This is the
        # consolidation docs/recommendations.md flagged as the right time to add a
        # benevolent badge.
        badge_filters = {
            "queue": Q(allocation_status=Transaction.Status.REVIEW,
                       direction=Transaction.Direction.CREDIT),
            "sabbath": Q(sabbath_confirm_pending=True),
            "debit": Q(allocation_status=Transaction.Status.REVIEW,
                       direction=Transaction.Direction.DEBIT,
                       channel=Transaction.Channel.BANK),
            # Feed gifts held for confirmation (no import batch to own them).
            "held": Q(confirmed=False, statement_import__isnull=True,
                      is_reversed=False, is_reversal=False),
            # STK / bank gifts with no member — exclude financing & dismissals.
            "nameless": Q(channel=Transaction.Channel.BANK,
                          direction=Transaction.Direction.CREDIT,
                          member__isnull=True,
                          name_not_required=False,
                          excluded_from_income=False,
                          is_banking=False,
                          loan_receipt__isnull=True,
                          is_reversed=False, is_reversal=False),
        }
        # Only rows that can count toward SOME badge are read. A row matching
        # none of the filters adds nothing to any count, so the numbers are
        # unchanged; but without this WHERE the aggregate read the whole
        # transactions table on every page, a cost that grew with every
        # statement imported. With it the database merges the indexes it
        # already has and touches a few hundred rows.
        any_badge = Q()
        for _f in badge_filters.values():
            any_badge |= _f
        txn_badges = Transaction.objects.filter(any_badge).aggregate(
            **{k: Count("pk", filter=f) for k, f in badge_filters.items()})
        ctx["queue_badge"] = txn_badges["queue"]
        ctx["sabbath_badge"] = txn_badges["sabbath"]
        ctx["debit_badge"] = txn_badges["debit"]
        ctx["held_badge"] = txn_badges["held"]
        ctx["nameless_badge"] = txn_badges["nameless"]
        if cfg.contrib_links_enabled and ctx.get("is_treasurer"):
            try:
                from giving.models import ContributionAttempt
                ctx["contrib_attempt_badge"] = (
                    ContributionAttempt.objects
                    .exclude(status=ContributionAttempt.Status.SUCCESS)
                    .filter(followed_up=False).count())
            except Exception:  # noqa: BLE001
                ctx["contrib_attempt_badge"] = 0
        # Both badges need status=PENDING, so read only those rows (indexed)
        # rather than the whole expense register; the counts are the same.
        exp_badges = Expense.objects.filter(
            status=Expense.Status.PENDING).aggregate(
            expense=Count("pk", filter=Q(
                status=Expense.Status.PENDING,
                doc_class=Expense.DocClass.EXPENSE)),
            liability=Count("pk", filter=Q(
                status=Expense.Status.PENDING,
                doc_class=Expense.DocClass.LIABILITY)))
        ctx["expense_badge"] = exp_badges["expense"]
        # pending liability documents surface on the Liability Register
        ctx["liability_badge"] = exp_badges["liability"]
        from core.services.notifications import unread_count
        ctx["notif_badge"] = unread_count(user)
        # Review-tasks badge: only queried for users who can actually see the
        # benevolent module, so it adds no cost to any other page render. With
        # the consolidation above this is well within the per-page query budget.
        if "view_benevolent" in _granted:
            from benevolent.models import BenevolentTask
            ctx["benevolent_task_badge"] = BenevolentTask.objects.filter(
                status=BenevolentTask.Status.OPEN).count()
    return ctx


# url_name -> (section label, page label) for a consistent breadcrumb trail.
_BREADCRUMBS = {
    "claimant_list": ("Expenses", "Claimants"),
    "fund_request_list": ("Expenses", "Leader requests"),
    "budget_proposal_list": ("Funds", "Budget proposals"),
    "budget_proposal_detail": ("Funds", "Budget proposal"),
    "leader_budget_proposals": ("My departments", "Budget proposals"),
    "leader_budget_proposal": ("My departments", "Budget proposal"),
    "fund_request_detail": ("Expenses", "Leader request"),
    "leader_requests": ("My departments", "My requests"),
    "leader_request_detail": ("My departments", "Request"),
    "claimant_detail": ("Expenses", "Claimant"),
    "claimant_suggestions": ("Expenses", "Set up claimants"),
    "inbox": ("Home", "Inbox"),
    # Giving
    "transaction_list": ("Giving", "Transactions"),
    "envelope_list": ("Giving", "Envelopes"),
    "envelope_detail": ("Giving", "Envelopes"),
    "count_list": ("Giving", "Cash counts"),
    "queue": ("Giving", "Review queue"),
    "queue_inquiry_sms": ("Giving", "Queue inquiry SMS"),
    "queue_inquiry_sms_send": ("Giving", "Queue inquiry SMS"),
    "sabbath_queue": ("Giving", "Sabbath confirmations"),
    # Banking
    "statement_list": ("Banking", "Statement imports"),
    "nameless_queue": ("Banking", "Gifts without a name"),
    "debit_queue": ("Banking", "Bank debits"),
    "reconciliation_list": ("Banking", "Bank reconciliation"),
    "reconciliation_detail": ("Banking", "Bank reconciliation"),
    "payment_register": ("Banking", "Payment register"),
    "payment_outstanding": ("Banking", "Outstanding payments"),
    # Expenses
    "expense_list": ("Expenses", "Expenses"),
    "expense_detail": ("Expenses", "Expenses"),
    "refund_list": ("Expenses", "Refunds"),
    "refund_from_bank": ("Expenses", "Refund from the bank"),
    "recurring_list": ("Expenses", "Recurring"),
    "petty_cash": ("Expenses", "Petty cash"),
    "accruals": ("Expenses", "Payables & accruals"),
    "advance_list": ("Expenses", "Staff advances"),
    # People
    "member_list": ("People", "Members"),
    "member_detail": ("People", "Members"),
    "member_contrib_sms": ("People", "Members"),
    "contrib_attempts": ("Giving", "Contribution attempts"),
    "pledge_dashboard": ("People", "Pledges"),
    "campaign_list": ("People", "Campaigns"),
    # Funds & setup
    "department_list": ("Funds & setup", "Funds & departments"),
    "transfer_list": ("Funds & setup", "Fund transfers"),
    "budget": ("Funds & setup", "Budgeting"),
    "fund_budget": ("Funds & setup", "Fund budget"),
    "asset_list": ("Funds & setup", "Fixed assets"),
    "rule_list": ("Funds & setup", "Allocation rules"),
    "dev_patterns": ("Funds & setup", "Development-group patterns"),
    # Accounting
    "chart_of_accounts": ("Accounting", "Chart of accounts"),
    "general_ledger": ("Accounting", "General ledger"),
    "trial_balance": ("Accounting", "Trial balance"),
    "journal": ("Accounting", "Journal"),
    "ledger_reconciliation": ("Accounting", "Ledger integrity"),
    # Reports
    "report_index": ("Reports", "All reports"),
    "report_monthly": ("Reports", "Fund movement summary"),
    "remittance_dashboard": ("Banking", "Trust remittance"),
    "remittance_calendar": ("Reports", "Remittance calendar"),
    "report_remittance": ("Reports", "Conference remittance"),
    "report_envelope_sabbath": ("Reports", "Sabbath statement"),
    "report_collections_summary": ("Reports", "Collections summary"),
    "report_dev_groups": ("Reports", "Development groups"),
    "dev_share_control": ("Reports", "Development share"),
    "report_audit": ("Reports", "Audit log"),
    "report_reconciliation": ("Reports", "Reconciliation summary"),
    "report_pastor": ("Reports", "Pastor's report"),
    "report_conference": ("Reports", "Conference submission"),
    # Administration
    "user_list": ("Administration", "Users & roles"),
    "profile_list": ("Administration", "Profiles & rights"),
    "controls": ("Administration", "Period locks & controls"),
    "settings": ("Administration", "Settings"),
    "board_settings": ("Reports", "Board report settings"),
    "preferences": ("Account", "Preferences"),
}


def breadcrumb(request):
    """Provide (section, page) breadcrumb labels for the current view."""
    m = getattr(request, "resolver_match", None)
    if not m:
        return {}
    section, page = _BREADCRUMBS.get(m.url_name, (None, None))
    return {"crumb_section": section, "crumb_page": page}
