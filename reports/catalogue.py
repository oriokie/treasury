"""The reports menu: one list of every report and report-related page,
grouped by the job it does, read by the /reports/ index and the sidebar.

Each item points at a registry report (``engine``) or a named page (``url``).
``kind`` tells the reader what they are opening: a report, a workflow (a page
where work is done, e.g. remittance batches), a document (a print-ready
board document), or a tool. ``need`` lists what the user must have to see it:
``treasurer``, ``dev_groups`` (development groups switched on) or
``right:<key>`` (a right from core.rights).
"""
from dataclasses import dataclass, field
from functools import lru_cache

from django.urls import NoReverseMatch, reverse


@dataclass(frozen=True)
class Item:
    label: str
    blurb: str
    icon: str = "▤"
    engine: str = ""
    url: str = ""
    kind: str = "report"            # report | workflow | document | tool
    need: tuple = ()

    @property
    def href(self):
        try:
            return (reverse("engine_report", args=[self.engine]) if self.engine
                    else reverse(self.url))
        except NoReverseMatch:
            return ""


@dataclass(frozen=True)
class Group:
    key: str
    title: str
    blurb: str
    icon: str
    items: tuple = field(default_factory=tuple)
    need: tuple = ()


def E(label, blurb, key, icon="▤", **kw):
    return Item(label, blurb, icon, engine=key, **kw)


def U(label, blurb, name, icon="▤", **kw):
    return Item(label, blurb, icon, url=name, **kw)


GROUPS = (
    Group("cycle", "Treasurer's cycle", "The day, the week and the month: what "
          "came in, what went out and where each fund stands.", "★", (
        E("Treasurer's Report", "Board-ready: summary, statements, income, "
          "expenditure, budget, funds and trust.", "treasurer_report", "★"),
        E("Daily summary", "Income and expenses for one day, by fund.",
          "daily_v2", "☀"),
        E("Weekly summary", "The week to a Sabbath: receipts and payments by "
          "fund.", "weekly_v2", "▤"),
        E("Fund movement summary", "Opening, receipts, expenses and closing "
          "for every fund.", "monthly_v2", "⇅"),
        E("Cash book", "Every receipt and payment with a running balance.",
          "cash_book_v2", "≣"),
        E("Collections summary", "Collections, trust and expenditure per "
          "month.", "collections_summary_v2", "∑"),
        E("Collections detail", "Collections by fund for any period.",
          "collections_detail_v2", "≣"),
    )),
    Group("giving", "Giving & offerings", "Who gave, to what, and how giving "
          "is going across Sabbaths, groups and members.", "♥", (
        E("Offering summary", "Each fund across the Sabbaths of the period.",
          "offering_summary_v2", "▦"),
        E("Envelope offering summary", "Envelope funds across the Sabbaths, "
          "trust then local, with the signed workbook.", "envelope_summary_v2",
          "✉"),
        E("Sabbath envelope statement", "Each contributor's split across funds "
          "for one Sabbath.", "envelope_sabbath_v2", "✉"),
        E("Giving by group", "Youth, AMM, AWM, Ambassadors and Children.",
          "giving_by_group_v2", "☺"),
        E("Pastor's report", "Tithe, offerings, giving by group and "
          "participation.", "pastor_v2", "✝"),
        E("Member giving statement", "One member's giving by fund.",
          "member_statement_v2", "☺", need=("right:view_member_statements",)),
        E("Fund giving by member", "Who gave to a fund and its sub-accounts.",
          "fund_members_v2", "☺"),
        E("Development groups", "Each group's progress against its target.",
          "dev_groups_v2", "◈", need=("dev_groups",)),
        E("Development group members", "One group's members and what each "
          "gave.", "dev_group_members_v2", "◈", need=("dev_groups",)),
        U("Development share", "How development offering is shared across "
          "groups.", "dev_share_control", "◈", kind="workflow",
          need=("treasurer", "dev_groups")),
    )),
    Group("trust", "Trust & remittance", "Trust money collected, what is due "
          "to the conference, and the remittance workflow.", "⛨", (
        E("Trust fund collection", "Collected, remitted and outstanding per "
          "trust fund.", "trust_v2", "⛨"),
        E("Trust funds by month", "The Trust Fund and sub-accounts, collected "
          "per month.", "trust_monthly_v2", "⛨"),
        E("Remittance advice", "What to send to the conference, with Remit & "
          "pay.", "remittance_v2", "➶"),
        E("Remittance outstanding", "Outstanding per trust account and days "
          "outstanding.", "remittance_dashboard_v2", "⏳"),
        U("Remittance batches", "Create, approve and pay remittance batches; "
          "deadline countdown.", "remittance_dashboard", "⤴", kind="workflow"),
        U("Remittance calendar", "Deadlines per year and the reporting Sabbath "
          "each maps to.", "remittance_calendar", "🗓", kind="workflow"),
        E("Conference submission", "Outstanding trust schedule for upward "
          "submission, with signatures.", "conference_v2", "🏛"),
    )),
    Group("statements", "Financial statements", "The formal statements for "
          "the board, the conference and the auditor.", "§", (
        E("Income & expenditure statement", "Operating income less "
          "expenditure: surplus or deficit for the period.",
          "income_statement_v2", "§"),
        E("Statement of financial position", "Assets, liabilities and net "
          "assets as at a date.", "financial_position_v2", "⚖"),
        E("Statement of changes in net assets", "How general, designated and "
          "property net assets moved.", "changes_net_assets_v2", "↻"),
        E("Statement of cash flows", "Operating, investing and financing cash "
          "movements.", "cash_flow_v2", "≋"),
        E("Statement of fund balances", "Every fund's closing balance.",
          "fund_balances_v2", "▥"),
        E("Income & expenditure (cash)", "Local income against expenditure on "
          "a cash basis, with memoranda.", "income_expenditure_cash_v2", "⇅"),
        E("Annual summary", "Income, expenditure and net by year.",
          "annual_v2", "▥"),
        E("Board report", "The board's statement set with commentary.",
          "board_report_v2", "★"),
    )),
    Group("budget", "Budget", "Plan, track and review the year's budget.",
          "▦", (
        E("Budget vs actual", "Budget, actual and variance: monthly, "
          "quarterly, annual.", "budget_vs_actual_v2", "▦"),
        E("Board budget summary", "Budget by department and source of funds.",
          "budget_board_v2", "▤"),
        U("Annual budget document", "The year's budget as presented to the "
          "board: introduction, approval, charts, every line.",
          "report_budget_document", "▥", kind="document"),
        U("Budget review", "Projected vs actual by fund as at any date, with "
          "review notes and recommendations.", "report_budget_review", "▧",
          kind="document"),
        E("Next year's estimates", "This year's outturn with suggested figures "
          "for next year.", "budget_estimates_v2", "⇥"),
    )),
    Group("cash", "Cash & bank", "Does the cash agree with the bank, and "
          "where is it heading?", "⚖", (
        E("Bank position check", "The system's bank balance against the "
          "statement, with the lines likely to explain a gap.",
          "bank_position_v2", "⚖"),
        E("Reconciliation summary", "The latest bank reconciliation.",
          "reconciliation_v2", "⇄"),
        U("Reconciliation sheet", "Unpresented cheques, cash at hand and other "
          "items.", "reconciliation_list", "⇄", kind="workflow"),
        U("Auto-reconciliation", "Confidence-scored matches of debits to "
          "expenses.", "auto_reconcile", "⟳", kind="workflow"),
        U("Payment register", "Cheques and other payments: approval, clearing "
          "and outstanding.", "payment_register", "▤", kind="workflow"),
        E("Department spending", "Spending by fund, category and claimant, "
          "plus outstanding.", "expenses_v2", "⊟"),
        E("Cash flow by month", "Monthly inflow, outflow, net and running "
          "position.", "cash_flow_monthly_v2", "≈"),
        E("Cash flow forecast", "Projected cash at 30 days, a quarter and a "
          "year.", "forecast_v2", "⤴"),
        E("Fund ledger", "One fund's ledger with a running balance.",
          "fund_ledger_v2", "≣"),
    )),
    Group("loans", "Loans", "What the church owes, to whom, and when it "
          "falls due.", "🤝", (
        E("Loan liability schedule", "Principal and interest outstanding per "
          "loan as at a date.", "loan_liability_v2", "🤝"),
        E("Outstanding loans", "Loans with principal still owed, overdue "
          "marked.", "loans_outstanding_v2", "🤝"),
        E("Loan ageing", "Outstanding loans by age.", "loan_ageing_v2", "⏳"),
        E("Loan maturity schedule", "Overdue, due within a year, and "
          "long-term.", "loan_maturity_v2", "🗓"),
        E("Loans by fund", "Received, repaid and outstanding per fund.",
          "loans_by_fund_v2", "▤"),
        E("Loans by lender", "Received, repaid and outstanding per lender.",
          "loans_by_lender_v2", "▤"),
        E("Loan repayments", "Principal repaid, by date.",
          "loan_repayments_v2", "⇄"),
        E("Loan interest", "Interest paid, by date.", "loan_interest_v2", "%"),
        E("Loans converted to donations", "Conversions and write-offs.",
          "loans_converted_v2", "♥"),
        E("Cash flow from financing", "Loan receipts, repayments and interest "
          "for the period.", "financing_v2", "≋"),
    ), need=("right:view_loans",)),
    Group("ledger", "General ledger", "The double-entry books behind every "
          "figure.", "⚖", (
        U("Trial balance", "Every account's balance: proves the books "
          "balance.", "trial_balance", "⚖", kind="report"),
        U("General ledger", "Every posting to an account with a running "
          "balance.", "general_ledger", "≣", kind="report"),
        U("Journal", "The balanced postings behind every record.", "journal",
          "✎", kind="report"),
        U("Chart of accounts", "Assets, liabilities, equity, income and "
          "expenses.", "chart_of_accounts", "▦", kind="report"),
        U("Ledger reconciliation", "Proof the ledger ties to the fund reports.",
          "ledger_reconciliation", "✓", kind="report"),
    )),
    Group("oversight", "Oversight & audit", "Checks, history and the big "
          "picture.", "⚿", (
        E("Audit log", "Every change to transactions, expenses, members and "
          "rules.", "audit_log_v2", "⚿", need=("right:view_audit",)),
        E("Consistency audit", "Cross-checks that every statement agrees.",
          "consistency_audit", "✓"),
        U("Executive dashboard", "Live KPIs, charts and alerts.", "executive",
          "📊", kind="workflow"),
        U("Asset register", "Fixed assets with depreciation and net book "
          "value.", "asset_list", "▤", kind="workflow"),
        U("Board report (classic)", "The earlier board report with budget and "
          "goal tracking.", "report_board_classic", "▤"),
    )),
    Group("benevolent", "Benevolent", "The benevolent schemes: members, "
          "contributions, cases and payments.", "◈", (
        E("Overview & KPIs", "Headline figures, scheme summary and cases by "
          "status.", "benevolent_overview", "◈"),
        E("Contribution summary", "Contributions received, by kind.",
          "benevolent_contributions", "∑"),
        E("Membership & households", "The register and its households.",
          "benevolent_membership_households", "☺"),
        E("Member directory", "Every member with their dependants.",
          "benevolent_member_directory_report", "☺"),
        E("Committee report", "Rosters, roles and activity.",
          "benevolent_committee_report", "⛨"),
        E("Case report", "Every case, its status, approved and paid.",
          "benevolent_case_report", "✉"),
        E("Financial statement", "Fund balances and income & expenditure.",
          "benevolent_financial_statement", "⚖"),
        E("Arrears analysis", "Members in arrears, with an ageing band.",
          "benevolent_arrears_report", "⇄"),
        E("Benefit payments", "Every payment voucher raised against a case.",
          "benevolent_benefit_payments_report", "➶"),
        E("Audit report", "Overrides, exemptions, charges and waivers.",
          "benevolent_audit_report", "⚿"),
    ), need=("right:view_benevolent",)),
    Group("tools", "Report tools", "Build, find and check reports.", "⚙", (
        U("Report library", "Search and star every report, including designed "
          "ones.", "report_library", "⌕", kind="tool"),
        U("Report designer", "Compose your own report from components.",
          "designer_list", "✎", kind="tool"),
        U("Historical data", "Prior-year and monthly figures for trends.",
          "historical_manage", "▦", kind="tool", need=("treasurer",)),
        U("Board report settings", "Sections and notes of the classic board "
          "report.", "board_settings", "⚙", kind="tool", need=("treasurer",)),
        U("Metrics registry", "Every figure's definition and source.",
          "metrics_catalogue", "∑", kind="tool"),
        U("Component library", "The building blocks reports are made of.",
          "component_catalogue", "▦", kind="tool"),
        U("Adoption", "Which reports are used, and how often.",
          "adoption_dashboard", "📈", kind="tool"),
    )),
)

#: the sidebar's short list under Reports (by item label), in order
SIDEBAR = ("Treasurer's Report", "Weekly summary", "Sabbath envelope statement",
           "Collections summary", "Remittance advice", "Remittance calendar",
           "Budget vs actual", "Income & expenditure statement",
           "Bank position check", "Development groups", "Development share",
           "Audit log")


#: registry reports deliberately left off the menu, and why: each is the
#: data-only twin of a page the menu already lists, which does more
NOT_LISTED = {
    "budget_document_v2": "the Annual budget document page adds the "
                          "introduction, approval block and charts",
    "budget_review_v2": "the Budget review page adds the review notes and "
                        "recommendations, and the Word export",
    "trial_balance_v2": "the Trial balance page in the General ledger group",
}


def _allowed(need, user, rights, cfg):
    from core import roles
    for n in need:
        if n == "treasurer" and not roles.is_treasurer(user):
            return False
        if n == "dev_groups" and not cfg.enable_dev_groups:
            return False
        if n.startswith("right:") and n[6:] not in rights:
            return False
    return True


@lru_cache(maxsize=None)
def _view_class(url_name):
    from django.urls import resolve
    try:
        return getattr(resolve(reverse(url_name)).func, "view_class", None)
    except Exception:  # noqa: BLE001
        return None


def _view_permits(url_name, user):
    """A named page's own permission check (its ``test_func``), so the menu
    never lists a page that would turn this reader away. A page whose check
    cannot be asked this way stays listed, as before. A page of a module
    switched off on Settings -> Modules is never listed."""
    from core.modules import is_on, module_for_url_name
    if not is_on(module_for_url_name(url_name)):
        return False
    try:
        cls = _view_class(url_name)
        test = getattr(cls, "test_func", None) if cls else None
        if test is None:
            return True
        view = cls()
        view.request = type("MenuProbe", (), {"user": user, "GET": {},
                                              "method": "GET"})()
        view.args, view.kwargs = (), {}
        return bool(view.test_func())
    except Exception:  # noqa: BLE001 — never hide an entry on an odd view
        return True


def _report_permits(item, user):
    """A registry report's own permission check (or a page's), so the library
    never lists a report that would refuse this reader."""
    if not item.engine:
        return _view_permits(item.url, user) if item.url else True
    from core.reporting import registry
    report = registry.get(item.engine)
    return report is None or report.allows(user)


def for_user(user):
    """The groups and items this user may see, each item with its ``href``."""
    from core.models import SiteConfig
    from core.rights import user_rights
    from .report_access import item_allowed
    rights = user_rights(user)
    cfg = SiteConfig.get()
    out = []
    for g in GROUPS:
        if not _allowed(g.need, user, rights, cfg):
            continue
        # a profile's report access hides reports outside its chosen groups;
        # workflows and tools in the group keep following their own rights
        items = [i for i in g.items if _allowed(i.need, user, rights, cfg)
                 and i.href and _report_permits(i, user)
                 and item_allowed(i, g.key, user)]
        if items:
            out.append({"group": g, "items": items})
    return out


def sidebar_items(user):
    by_label = {i.label: i for g in for_user(user) for i in g["items"]}
    return [by_label[label] for label in SIDEBAR if label in by_label]


def all_items():
    return [i for g in GROUPS for i in g.items]
