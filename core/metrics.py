"""Financial Metrics Registry — the authoritative, single home for every named
financial calculation in the treasury system (the "Semantic Reporting Layer").

Why a facade, not a rewrite
---------------------------
The inventory (docs/CALCULATION_INVENTORY.md) found that the *authoritative*
implementations of almost every accounting concept already live in a clean
services layer — chiefly reports.services.balances, ledger.services.posting,
loans.services.reporting, and the domain reporting services. The problem was
never that those were wrong; it was that a handful of call sites (dashboards,
the assistant, some report views) recomputed the same concepts inline, and
there was no single place a developer could look to find "the" definition of,
say, tithe or the cash position.

This module is that single place. It does NOT reimplement the maths — it
re-exports the existing canonical functions under stable, well-documented
semantic names, and consolidates the few genuine duplicates the inventory
identified (e.g. tithe, the "income credit" filter) so there is exactly one
implementation of each. Behaviour is unchanged: every function here either IS
the existing canonical callable or calls it directly.

How to use it
-------------
New code should import from here rather than reaching into services or writing
raw aggregates:

    from core.metrics import metrics
    figure = metrics.tithe(start, end)
    funds  = metrics.fund_summary(start, end)

Each metric carries a machine-readable definition (see `registry`) so the
"/metrics/" catalogue page and future semantic reports can enumerate what
exists without duplicating accounting logic.

Compatibility
-------------
Nothing that already works is changed. The old service functions remain and
keep their signatures; this layer sits on top. Migration is incremental: as
call sites are touched, they move to `metrics.*`. The inventory lists the
recommended migration for each site.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, Optional


# ---------------------------------------------------------------------------
# Metric metadata — lets the catalogue enumerate every concept with its
# accounting definition and authoritative implementation, so the registry is
# self-documenting and future reports can discover metrics rather than
# hard-coding them.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Metric:
    key: str                      # stable identifier, e.g. "tithe"
    label: str                    # human name
    category: str                 # Income / Expense / Balance / Trust / Loan / …
    definition: str               # the accounting definition, in words
    authoritative: str            # dotted path of the canonical implementation
    unit: str = "KES"             # KES, count, %, days
    inputs: str = "start, end"    # signature summary
    notes: str = ""               # business-rule nuances / why variants exist


class _Registry:
    """Holds the metric catalogue and the callables. Populated at import time
    below. Access metrics as attributes (``metrics.tithe(...)``) or look up
    their metadata via ``metrics.registry[key]``."""

    def __init__(self):
        self.registry: dict[str, Metric] = {}
        self._impl: dict[str, Callable] = {}

    def register(self, metric: Metric, impl: Callable):
        if metric.key in self.registry:
            raise ValueError(f"Metric '{metric.key}' already registered.")
        self.registry[metric.key] = metric
        self._impl[metric.key] = impl
        return impl

    def __getattr__(self, name):
        # attribute access resolves to the registered implementation
        impl = self.__dict__.get("_impl", {}).get(name)
        if impl is None:
            raise AttributeError(f"No metric named '{name}'. "
                                 f"Known: {', '.join(sorted(self._impl))}.")
        return impl

    def has(self, key) -> bool:
        return key in self.registry

    def get(self, key) -> Optional[Metric]:
        """Metadata for a metric, or None — the safe lookup for catalogues and
        tooling (attribute access raises for unknown names by design)."""
        return self.registry.get(key)

    def validate_authoritative(self):
        """Self-check that every metric's documented ``authoritative`` dotted
        path still resolves to a real module (and attribute, where the path is
        importable). Returns a list of (key, path, problem) tuples — empty when
        the registry documentation is sound. Guards against the docs drifting
        from the code as implementations are relocated (e.g. out of view
        god-files into services)."""
        import importlib
        problems = []
        for key, m in self.registry.items():
            path = m.authoritative
            # descriptive (non-importable) entries are allowed but must say so
            if "(" in path or " " in path:
                continue
            mod_path, _, attr = path.rpartition(".")
            if not mod_path:
                problems.append((key, path, "not a dotted path"))
                continue
            obj = None
            # walk from the longest importable module prefix
            parts = mod_path.split(".")
            for i in range(len(parts), 0, -1):
                try:
                    obj = importlib.import_module(".".join(parts[:i]))
                    remainder = parts[i:] + [attr]
                    break
                except ImportError:
                    continue
            else:
                problems.append((key, path, "module does not import"))
                continue
            for name in remainder:
                obj = getattr(obj, name, None)
                if obj is None:
                    problems.append((key, path, f"attribute '{name}' missing"))
                    break
        return problems

    def all(self):
        """(Metric, callable) pairs, ordered by category then label — for the
        catalogue page and documentation."""
        for key in sorted(self.registry,
                          key=lambda k: (self.registry[k].category,
                                         self.registry[k].label)):
            yield self.registry[key], self._impl[key]

    def by_category(self):
        out: dict[str, list[Metric]] = {}
        for m, _ in self.all():
            out.setdefault(m.category, []).append(m)
        return out


metrics = _Registry()


# ===========================================================================
# Canonical shared filters (consolidated from duplicates found in the inventory)
# ===========================================================================

def income_credit_filter(start=None, end=None, prefix=""):
    """THE definition of an "income credit": a confirmed, non-reversed CREDIT
    that is not excluded from income (so loan receipts, which raise fund cash
    but are financing not income, are excluded).

    Consolidates the near-identical inline filters previously duplicated in
    core.services.dashboard._credits and core.services.assistant._credit_filter.
    Note this differs on purpose from balances._credit_filter, which does NOT
    apply excluded_from_income because it also serves cash-position queries
    where loan cash counts. That distinction is intentional and documented in
    the inventory — do not merge the two.

    `prefix` names the relation to reach Transaction from whatever model is
    being queried — "transaction__" when annotating Members, say. An aggregate's
    `filter=` is resolved against the OUTER model, so without it the caller has
    to restate the rule with its own prefixes, and a fourth copy of this
    definition is exactly what this function exists to prevent.
    """
    from django.db.models import Q
    from giving.models import Transaction
    p = prefix
    f = Q(**{f"{p}direction": Transaction.Direction.CREDIT,
             f"{p}confirmed": True, f"{p}is_reversed": False,
             f"{p}is_reversal": False, f"{p}excluded_from_income": False})
    if start:
        f &= Q(**{f"{p}date__gte": start})
    if end:
        f &= Q(**{f"{p}date__lte": end})
    return f


def income_credits(start=None, end=None, **extra):
    """Queryset of income credits over an optional period (the consolidated
    replacement for the dashboard/assistant ``_credits`` helpers).

    Reads the rows on the report's current basis, so income and fund balances
    can never be drawn on different ones — see ``reports.services.asat``."""
    from reports.services import asat
    from giving.models import Transaction
    return asat.base(Transaction).filter(income_credit_filter(start, end),
                                         **extra)


# ===========================================================================
# Metric registrations — each points at the AUTHORITATIVE implementation.
# The lambdas are thin: they either forward to an existing canonical service
# function (no behaviour change) or, for consolidated concepts, are the single
# implementation everything now shares.
# ===========================================================================

def _b():
    from reports.services import balances
    return balances


# ---- Income & giving ------------------------------------------------------

metrics.register(Metric(
    "total_income", "Total income (period)", "Income",
    "Sum of all income credits (confirmed, non-reversed, not excluded from "
    "income) over the period. Excludes loan receipts.",
    "core.metrics.income_credits", inputs="start, end",
    notes="Consolidated income-credit definition shared by dashboard & assistant."),
    lambda start=None, end=None: (
        income_credits(start, end).aggregate(
            t=__import__("django").db.models.Sum("amount"))["t"] or Decimal(0)))

metrics.register(Metric(
    "tithe", "Tithe (period)", "Income",
    "Income credits on any fund whose name contains 'tithe', over the period. "
    "A key conference remittance figure.",
    "reports.services.balances.tithe_total",
    notes="Consolidates the inline name__icontains='tithe' aggregates that "
          "were duplicated in the assistant service."),
    lambda start=None, end=None: _b().tithe_total(start, end))

metrics.register(Metric(
    "income_by_channel", "Income by channel", "Income",
    "Income totals split by channel (envelope / cash / bank), with counts.",
    "reports.services.balances.income_by_channel"),
    lambda start=None, end=None: _b().income_by_channel(start, end))

metrics.register(Metric(
    "giving_by_group", "Giving by demographic group", "Income",
    "Income totals by member demographic group (Youth/AMM/AWM/…).",
    "reports.services.balances.giving_by_group"),
    lambda start=None, end=None: _b().giving_by_group(start, end))

metrics.register(Metric(
    "offering_summary", "Weekly/Sabbath offering summary", "Income",
    "Receipts by fund for each Sabbath week (1–5) of the period.",
    "reports.services.balances.offering_summary"),
    lambda start=None, end=None: _b().offering_summary(start, end))

metrics.register(Metric(
    "collections_summary_monthly", "Collections summary by month", "Income",
    "Per calendar month over the period: total collections, the trust and "
    "local split, expenditure, and net (collections − expenditure). Same "
    "credit and expense basis as the Collections Summary report, so the two "
    "agree for identical dates. A period inside one month yields one row.",
    "reports.services.monthly.collections_summary_period", inputs="start, end"),
    lambda start=None, end=None:
        __import__("reports.services.monthly", fromlist=["x"])
        .collections_summary_period(start, end))

metrics.register(Metric(
    "envelope_offering_summary", "Envelope offering summary", "Income",
    "Envelope giving per fund per Sabbath over the period, trust funds then "
    "local funds, with Sabbath column totals and fund totals. Read from "
    "envelope lines (cash and bank envelopes); weekday giving rolls into the "
    "coming Sabbath; numbered sub-accounts consolidate under their parent. A "
    "whole calendar month uses that month's Saturdays, any other range every "
    "Sabbath whose week touches it — the same figures as the Envelope "
    "Offering Summary page for the same dates.",
    "reports.services.envelope_reports.offering_summary_for_period",
    inputs="start, end"),
    lambda start=None, end=None:
        __import__("reports.services.envelope_reports", fromlist=["x"])
        .offering_summary_for_period(start, end))

metrics.register(Metric(
    "trust_collections_monthly", "Trust collections by month", "Trust",
    "Per trust fund per calendar month over the period: collections, with "
    "column and row totals. Funds with no collection in the period are "
    "omitted. The grand total equals the trust column of "
    "collections_summary_monthly for the same dates.",
    "reports.services.monthly.trust_monthly_period", inputs="start, end"),
    lambda start=None, end=None:
        __import__("reports.services.monthly", fromlist=["x"])
        .trust_monthly_period(start, end))

metrics.register(Metric(
    "receipts_by_department", "Receipts by fund", "Income",
    "All confirmed fund cash received per department INCLUDING loan receipts "
    "(this is a cash figure, not an income figure — see total_income for the "
    "income-only variant).",
    "reports.services.balances.receipts_by_department",
    notes="Intentionally differs from total_income: includes loan cash."),
    lambda start=None, end=None: _b().receipts_by_department(start, end))


# ---- Fund balances --------------------------------------------------------

metrics.register(Metric(
    "fund_summary", "Fund summary (all funds)", "Balance",
    "Per-fund brought-forward, receipts, expenses, transfers and closing "
    "balance for the period. The master balance table behind most reports.",
    "reports.services.balances.department_summary",
    notes="Request-cached via core.perfcache."),
    lambda start=None, end=None, consolidated=True:
        _b().department_summary(start, end, consolidated))

metrics.register(Metric(
    "fund_balance", "Single fund balance (as-at)", "Balance",
    "Closing balance of one fund as at a date: opening + receipts − expenses "
    "± transfers.",
    "reports.services.balances.fund_balance", inputs="dept, as_of"),
    lambda dept, as_of=None: _b().fund_balance(dept, as_of))

metrics.register(Metric(
    "fund_balance_ledger", "Single fund balance (from GL)", "Balance",
    "Fund balance derived independently from posted journal lines — used to "
    "cross-check the report figure against the general ledger.",
    "ledger.services.posting.fund_balance_from_ledger", inputs="dept",
    notes="Should equal fund_balance; divergence signals a posting problem."),
    lambda dept: __import__("ledger.services.posting", fromlist=["x"])
        .fund_balance_from_ledger(dept))

metrics.register(Metric(
    "opening_cash_position", "Opening cash position (all funds)", "Balance",
    "All funds at the start of the period, including prior movements.",
    "reports.services.balances.opening_cash_position", inputs="start, end"),
    lambda start=None, end=None: _b().opening_cash_position(start, end))


# ---- Expenses -------------------------------------------------------------

metrics.register(Metric(
    "expenses_by_department", "Expenses by fund", "Expense",
    "Effective (approved/paid) operational expenses per fund for the period. "
    "Excludes liability settlements (loan repayments, trust remittances) when "
    "only_operating is set.",
    "reports.services.balances.expenses_by_department",
    inputs="start, end, only_effective, include_remittance",
    notes="doc_class-aware: liability vouchers are separable from opex."),
    lambda start=None, end=None, **kw: _b().expenses_by_department(start, end, **kw))

metrics.register(Metric(
    "operating_expense", "Operating (recurrent) expenditure", "Expense",
    "Total recurrent (operating) expenditure for the period: approved/paid, "
    "non-liability expenses of expenditure_type RECURRENT. The 'total recurrent' "
    "figure on the Income & Expenditure statement.",
    "reports.services.balances.operating_expense_total", inputs="start, end",
    notes="Addresses recommendation #23 — was computed inline in the Income "
          "Statement / Board report."),
    lambda start=None, end=None: _b().operating_expense_total(start, end))

metrics.register(Metric(
    "capital_expenditure", "Capital expenditure", "Expense",
    "Total capital expenditure for the period: approved/paid, non-liability "
    "expenses of expenditure_type CAPITAL (assets / development).",
    "reports.services.balances.capital_expenditure_total", inputs="start, end",
    notes="Addresses recommendation #23 — paired with operating_expense so the "
          "Income Statement reads both from the registry."),
    lambda start=None, end=None: _b().capital_expenditure_total(start, end))

metrics.register(Metric(
    "expense_by_category", "Expenditure by category", "Expense",
    "Effective (approved/paid, non-liability) expenditure grouped by category, "
    "optionally restricted to one expenditure_type.",
    "reports.services.balances.expense_by_category",
    inputs="start, end, expenditure_type"),
    lambda start=None, end=None, expenditure_type=None:
        _b().expense_by_category(start, end, expenditure_type))

metrics.register(Metric(
    "remittances_total", "Remittances to the field", "Trust",
    "Total remittances to the conference over the period: effective "
    "(approved/paid) expenses of category REMITTANCE. Ties to the trust-summary "
    "remittance basis and the Cash Flow Statement.",
    "reports.services.balances.remittances_total", inputs="start, end"),
    lambda start=None, end=None: _b().remittances_total(start, end))


# ---- Trust & remittance ---------------------------------------------------

metrics.register(Metric(
    "trust_summary", "Trust fund summary", "Trust",
    "Per trust fund: collected, remitted, and balance still to remit to the "
    "conference.",
    "reports.services.balances.trust_summary",
    notes="Request-cached via core.perfcache."),
    lambda start=None, end=None: _b().trust_summary(start, end))

metrics.register(Metric(
    "trust_to_remit", "Total trust still to remit", "Trust",
    "Sum across trust funds of the balance not yet remitted to the conference.",
    "core.metrics (aggregates trust_summary)",
    notes="Consolidates the sum(r['to_remit']) idiom repeated in dashboards."),
    lambda start=None, end=None: sum(
        (r["to_remit"] for r in _b().trust_summary(start, end)), Decimal(0)))

metrics.register(Metric(
    "pending_receipts_total", "Bank receipts pending allocation", "Balance",
    "Total of confirmed bank credits not yet allocated to a fund (suspense). "
    "Real money at the bank, shown as cash held in suspense on the Statement "
    "of Financial Position.",
    "reports.services.balances.pending_receipts_total", inputs="as_of"),
    lambda as_of=None: _b().pending_receipts_total(as_of))


# ---- Loans ----------------------------------------------------------------

metrics.register(Metric(
    "loans_outstanding", "Outstanding loan liability", "Loan",
    "Total outstanding loan principal as at a date, split current vs "
    "long-term. Ties to the LOANS_PAYABLE ledger account.",
    "loans.services.reporting.outstanding_liability", inputs="as_of, split_current"),
    lambda as_of=None, split_current=True:
        __import__("loans.services.reporting", fromlist=["x"])
        .outstanding_liability(as_of, split_current))

metrics.register(Metric(
    "loan_financing_by_fund", "Loan financing by fund", "Loan",
    "Loan cash received per fund over the period (financing, not income).",
    "loans.services.loans.loan_financing_by_fund"),
    lambda start=None, end=None:
        __import__("loans.services.loans", fromlist=["x"])
        .loan_financing_by_fund(start, end))

metrics.register(Metric(
    "financing_activity", "Loan financing activity (cash flow)", "Loan",
    "Loan-related cash movements for the Cash Flow Statement's financing "
    "section: receipts (in), principal repayments (out), interest, and the net.",
    "loans.services.reporting.financing_activity", inputs="start, end"),
    lambda start=None, end=None:
        __import__("loans.services.reporting", fromlist=["x"])
        .financing_activity(start, end))

metrics.register(Metric(
    "loan_retirement_income", "Loan retirement (non-cash) income", "Loan",
    "Income recognised from loan conversions / write-offs in the period — "
    "non-cash, so excluded from operating cash receipts in the Cash Flow "
    "Statement.",
    "loans.services.reporting.retirement_income", inputs="start, end"),
    lambda start=None, end=None:
        __import__("loans.services.reporting", fromlist=["x"])
        .retirement_income(start, end))


# ---- Accounting integrity -------------------------------------------------

metrics.register(Metric(
    "trial_balance", "Trial balance", "Accounting",
    "Debit/credit totals per account from posted journal lines; the totals "
    "must be equal.",
    "ledger.services.posting.trial_balance", inputs="start, end"),
    lambda start=None, end=None:
        __import__("ledger.services.posting", fromlist=["x"])
        .trial_balance(start, end))

metrics.register(Metric(
    "accounting_equation", "Accounting equation check", "Accounting",
    "Assets = Liabilities + Net assets, from the general ledger. Returns the "
    "three totals and whether they balance.",
    "ledger.services.posting.accounting_equation", inputs="—"),
    lambda: __import__("ledger.services.posting", fromlist=["x"])
        .accounting_equation())


# ---- Payments -------------------------------------------------------------

metrics.register(Metric(
    "payments_outstanding_asof", "Outstanding payment instruments (as-at)",
    "Payment",
    "Payment instruments issued but not yet cleared/cancelled as at a date, "
    "judged on event dates (not current status) so historical reconciliations "
    "are correct.",
    "cashbook.models.PaymentInstrument.outstanding_asof", inputs="as_of"),
    lambda as_of=None: __import__("cashbook.models", fromlist=["x"])
        .PaymentInstrument.outstanding_asof(
            as_of or __import__("datetime").date.today()))

metrics.register(Metric(
    "unpresented_payments_total", "Unpresented payments total (as-at)",
    "Payment",
    "Value of bank-clearing instruments outstanding as at a date — the "
    "reconciling 'less unpresented' figure.",
    "cashbook.services.treasury_position.unpresented_cheques_total",
    inputs="as_of"),
    lambda as_of=None: _tp().unpresented_cheques_total(as_of))


# ===========================================================================
# Treasury position — cash locations & receivables
# (authoritative home: cashbook.services.treasury_position, relocated from the
#  cashbook views god-file; reports.services.balances.bank_position extracted
#  from the Bank Position view so the calculation exists exactly once)
# ===========================================================================

def _tp():
    from cashbook.services import treasury_position
    return treasury_position


metrics.register(Metric(
    "petty_cash_balance", "Petty cash float balance (as-at)", "Balance",
    "The petty-cash float as at a date: top-ups less petty disbursements, plus "
    "cash refunded into the box, less cash out with advance holders. A cash "
    "LOCATION control total (reconciled against the box), not a fund.",
    "cashbook.services.treasury_position.petty_balance_asof", inputs="as_of",
    notes="Consolidates the _petty_balance_asof helper previously imported "
          "from cashbook.views by the assistant, dashboards and period close."),
    lambda as_of=None: _tp().petty_balance_asof(
        as_of or __import__("datetime").date.today()))

metrics.register(Metric(
    "staff_advances_outstanding", "Outstanding staff advances (as-at)",
    "Balance",
    "Money advanced to staff not yet accounted for by approved/paid expense "
    "receipts as at a date — a receivable. Only positive balances count (a "
    "shortfall is owed to staff, not a receivable).",
    "cashbook.services.treasury_position.outstanding_advances_total",
    inputs="as_of",
    notes="Bank- and petty-issued splits exist as service functions "
          "(outstanding_bank_advances_total / outstanding_petty_advances_total) "
          "for the reconciliation worksheet."),
    lambda as_of=None: _tp().outstanding_advances_total(as_of))

metrics.register(Metric(
    "bank_position", "Bank position (system vs statement)", "Balance",
    "The system's bank balance (opening bank balance + confirmed bank credits "
    "− confirmed bank debits − direct bank-paid expenses) compared with the "
    "latest bank figure on or before the cutoff, with the difference. "
    "Returns a dict: opening, opening_configured, bank_credits, bank_debits, "
    "bank_expenses, system_balance, statement_balance, statement_date, "
    "difference.",
    "reports.services.balances.bank_position", inputs="as_of",
    notes="Depends on SiteConfig.opening_bank_balance being configured "
          "(recommendation #9) — opening_configured flags when it is not."),
    lambda as_of=None: _b().bank_position(as_of))

metrics.register(Metric(
    "cash_in_transit", "Cash in transit (as-at)", "Balance",
    "Deposits in transit as at a date: the IN_TRANSIT reconciling items on the "
    "most recent bank-reconciliation worksheet dated on or before the date. "
    "Zero when no worksheet exists.",
    "cashbook.services.treasury_position.cash_in_transit_asof", inputs="as_of"),
    lambda as_of=None: _tp().cash_in_transit_asof(as_of))

metrics.register(Metric(
    "pending_expense_claims", "Pending expense claims", "Expense",
    "Expense claims awaiting treasurer approval: count and total of expenses "
    "in PENDING status dated on or before the date. Returns {count, total}. "
    "Status is the current state — this answers what is pending now, not a "
    "historical reconstruction.",
    "cashbook.services.treasury_position.pending_expense_claims",
    inputs="as_of"),
    lambda as_of=None: _tp().pending_expense_claims(as_of))


# ---- Payments & budget ------------------------------------------------------

metrics.register(Metric(
    "total_payments", "Total payments (period)", "Expense",
    "All payments for the period: operating (recurrent) expenditure + capital "
    "expenditure + remittances to the field. The 'Total payments' headline on "
    "the Treasurer's Report; pairs with total receipts from fund_summary.",
    "core.metrics (operating_expense + capital_expenditure + remittances_total)",
    inputs="start, end",
    notes="A named composition of three registry metrics so the definition "
          "exists once instead of being re-summed per report section."),
    lambda start=None, end=None: (
        _b().operating_expense_total(start, end)
        + _b().capital_expenditure_total(start, end)
        + _b().remittances_total(start, end)))

metrics.register(Metric(
    "budget_vs_actual", "Budget vs actual (formal budgets)", "Expense",
    "Per-fund budgeted vs actual expenditure for a budget year/period, with "
    "variance — from the formal Budget/BudgetLine records (not the legacy "
    "annual_budget attribute).",
    "reports.services.budget.budget_vs_actual",
    inputs="year, period, month, quarter"),
    lambda year, period="ANNUAL", month=None, quarter=None:
        __import__("reports.services.budget", fromlist=["x"])
        .budget_vs_actual(year, period, month, quarter))

metrics.register(Metric(
    "dev_group_progress", "Development-group progress", "Income",
    "Per development group: collected vs target vs balance and % complete "
    "over the period.",
    "reports.services.balances.dev_group_progress"),
    lambda start=None, end=None: _b().dev_group_progress(start, end))


# ---- Fund attention (canonical selectors over fund_summary) ----------------

metrics.register(Metric(
    "negative_fund_balances", "Funds with negative balances", "Balance",
    "Funds whose closing balance for the period is below zero — overdrawn "
    "funds requiring management attention. A canonical selector over "
    "fund_summary (no independent balance calculation).",
    "core.metrics (filters fund_summary)", inputs="start, end"),
    lambda start=None, end=None: [
        r for r in _b().department_summary(start, end, True)
        if (r["closing"] or Decimal(0)) < 0])

metrics.register(Metric(
    "dormant_funds", "Dormant funds", "Balance",
    "Funds with no receipts, expenses or transfers in the period but a "
    "non-zero closing balance — idle money the board may wish to review. A "
    "canonical selector over fund_summary (no independent balance "
    "calculation).",
    "core.metrics (filters fund_summary)", inputs="start, end"),
    lambda start=None, end=None: [
        r for r in _b().department_summary(start, end, True)
        if not (r["receipts"] or 0) and not (r["expenses"] or 0)
        and not (r.get("net_transfer") or 0)
        and (r["closing"] or Decimal(0)) != 0])


# ===========================================================================
# Accrual-basis overlay: payables, accruals, prepayments
# (authoritative home: cashbook.services.treasury_position, relocated from
#  cashbook/views.py — see that module's docstring. The legacy Statement of
#  Financial Position (reports/views.py FinancialPositionView) has always
#  shown these by calling the functions directly; registering them here lets
#  the engine-based Financial Position summary — used by the Treasurer's
#  Report board pack — show the identical accrual-basis adjustments through
#  ctx.metric(), rather than the two statements silently diverging.)
# ===========================================================================

metrics.register(Metric(
    "payables_outstanding", "Accounts payable (as-at)", "Balance",
    "Credit purchases owed as at a date: recorded on/before it and either "
    "still unsettled, or settled only after it — so settling on the 15th "
    "still shows as a liability on a 14th statement.",
    "cashbook.services.treasury_position.open_payables_total", inputs="as_of"),
    lambda as_of=None: _tp().open_payables_total(
        as_of or __import__("datetime").date.today()))

metrics.register(Metric(
    "accruals_outstanding", "Accrued expenses (as-at)", "Balance",
    "Expenses incurred but not yet invoiced or paid, owed as at a date — "
    "same as-of treatment as payables_outstanding.",
    "cashbook.services.treasury_position.open_accruals_total", inputs="as_of"),
    lambda as_of=None: _tp().open_accruals_total(
        as_of or __import__("datetime").date.today()))

metrics.register(Metric(
    "prepayments_unexpired", "Unexpired prepayments (as-at)", "Balance",
    "The unexpired (not-yet-consumed) portion of every recorded prepayment "
    "as at a date — an asset (a future benefit already paid for).",
    "cashbook.services.treasury_position.unexpired_prepayments_total",
    inputs="as_of"),
    lambda as_of=None: _tp().unexpired_prepayments_total(
        as_of or __import__("datetime").date.today()))


# ---------------------------------------------------------------------------
# Asset metrics (EAM Phase 0). Read-only formalisation of the figures the
# register already computes, so every asset number shown anywhere resolves
# through the registry rather than ad-hoc `nbv_total()` / inline sums. These do
# NOT post to the ledger — ledger-backed asset accounting (depreciation runs,
# disposal postings) is Phase 1, pending the accounting-treatment sign-off.
def _assets():
    from assets import models as m
    return m


def _has_status():
    from assets import models as m
    return any(f.name == "status" for f in m.FixedAsset._meta.get_fields())


def _assets_live_at(as_of=None):
    """The assets on the register as at a date.

    Delegates to `assets.models.assets_live_at` so there is exactly one
    definition of which assets count at a date — cost, accumulated depreciation
    and net book value must all be drawn from the same population or the
    statements disagree with each other.
    """
    return _assets().assets_live_at(as_of)


def _asset_cost_total(as_of=None):
    from decimal import Decimal
    return sum((a.cost_asof(as_of) for a in _assets_live_at(as_of)), Decimal(0))


def _asset_accdep_total(as_of=None):
    from decimal import Decimal
    import datetime as _dt
    m = _assets()
    rules = {r.category: r for r in m.DepreciationRule.objects.all()}
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    as_of = as_of or _dt.date.today()
    return sum((a.accumulated_depreciation(as_of, rules=rules, cfg=cfg)
                for a in _assets_live_at(as_of)), Decimal(0))


def _asset_depreciation_expense(start=None, end=None):
    """Depreciation charged for the inclusive period [start, end].

    Includes assets disposed of during the period, charged up to the day they
    left: they were in use until then, so their depreciation belongs to the
    period. Leaving them out understated the charge and left the movement in
    fixed assets failing to tie by exactly that amount.
    """
    from decimal import Decimal
    import datetime as _dt
    m = _assets()
    rules = {r.category: r for r in m.DepreciationRule.objects.all()}
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    end = end or _dt.date.today()
    if start and start > end:
        return Decimal(0)
    # The engine charges a full month from its first day. Subtracting
    # the 1 January figure would lose January in every annual statement.
    opening_at = start - _dt.timedelta(days=1) if start and start > _dt.date.min else None
    left = m.FixedAsset.objects.filter(disposed=True, disposed_on__isnull=False,
                                       disposed_on__lte=end)
    if start:
        # anything already gone before the period began contributed nothing to it
        left = left.filter(disposed_on__gte=start)
    total = Decimal(0)
    for a in list(_assets_live_at(end)) + list(m.with_improvements(left)):
        stop = min(end, a.disposed_on) if (a.disposed and a.disposed_on) else end
        close = a.accumulated_depreciation(stop, rules=rules, cfg=cfg)
        openv = (a.accumulated_depreciation(opening_at, rules=rules, cfg=cfg)
                 if opening_at else Decimal(0))
        total += (close - openv)
    return total


def _assets_by_class(as_of=None):
    from decimal import Decimal
    import datetime as _dt
    m = _assets()
    as_of = as_of or _dt.date.today()
    rules = {r.category: r for r in m.DepreciationRule.objects.all()}
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    out = {}
    for a in _assets_live_at(as_of).select_related("asset_class"):
        label = a.asset_class.name if getattr(a, "asset_class", None) else a.get_category_display()
        row = out.setdefault(label, {"cost": Decimal(0), "nbv": Decimal(0), "count": 0})
        row["cost"] += a.cost_asof(as_of)
        row["nbv"] += a.net_book_value(as_of, rules=rules, cfg=cfg)
        row["count"] += 1
    return out


metrics.register(Metric(
    "net_book_value", "Net book value (as-at)", "Balance",
    "Total carrying amount of all non-disposed assets as at a date "
    "(cost less accumulated depreciation). Feeds the Statement of Financial "
    "Position's property line.",
    "assets.models.nbv_total", inputs="as_of",
    notes="Authoritative NBV; reuses the register's nbv_total(). Ledger-backed "
          "postings are Phase 1."),
    lambda as_of=None: _assets().nbv_total(as_of))

metrics.register(Metric(
    "fixed_assets_cost", "Fixed assets at cost (as-at)", "Balance",
    "Total acquisition cost of all non-disposed assets.",
    "core.metrics._asset_cost_total", inputs="as_of"),
    lambda as_of=None: _asset_cost_total(as_of))

metrics.register(Metric(
    "accumulated_depreciation", "Accumulated depreciation (as-at)", "Balance",
    "Total accumulated depreciation across all non-disposed assets as at a date.",
    "core.metrics._asset_accdep_total", inputs="as_of"),
    lambda as_of=None: _asset_accdep_total(as_of))

metrics.register(Metric(
    "depreciation_expense", "Depreciation charge (period)", "Expense",
    "Depreciation charged over the period (accumulated depreciation at end "
    "less the balance before the first day, including assets disposed during the period).",
    "core.metrics._asset_depreciation_expense", inputs="start, end"),
    lambda start=None, end=None: _asset_depreciation_expense(start, end))

metrics.register(Metric(
    "assets_by_class", "Assets by class (as-at)", "Balance",
    "Per asset class: total cost, net book value and count of non-disposed "
    "assets.",
    "core.metrics._assets_by_class", inputs="as_of"),
    lambda as_of=None: _assets_by_class(as_of))


def _asset_additions_at_cost(start=None, end=None):
    """Acquisitions and dated improvements that joined the register in the period.

    Not the same as capital spending: money paid towards an asset that is not yet
    linked to a register record sits in capital work-in-progress and has not been
    added to the register, so it must not appear as an addition."""
    from decimal import Decimal
    import datetime as dt
    m = _assets()
    if start and end and start > end:
        return Decimal(0)
    qs = m.FixedAsset.objects.filter(acquired_on__isnull=False)
    if end:
        qs = qs.filter(acquired_on__lte=end)
    total = Decimal(0)
    for asset in m.with_improvements(qs):
        # An older asset can gain new capitalised costs in this period.
        closing = asset.cost_asof(end) if end else asset.cost
        opening = (asset.cost_asof(start - dt.timedelta(days=1))
                   if start and asset.acquired_on < start else Decimal(0))
        total += closing - opening
    return total


metrics.register(Metric(
    "asset_additions_at_cost", "Additions to the register (period)", "Balance",
    "Acquisitions and capitalised improvements during the period. Excludes "
    "capital spending not yet linked to an asset, which is held as work in "
    "progress rather than added to the register.",
    "core.metrics._asset_additions_at_cost", inputs="start, end"),
    lambda start=None, end=None: _asset_additions_at_cost(start, end))


def _net_assets(as_of=None):
    """Net assets as at a date — the church's own worth.

    THE definition, so the Statement of Financial Position and any statement
    reconciling to it read the same figure instead of each assembling one:

        local fund balances
      + fixed assets at written-down value
      + prepayments not yet expired
      - amounts owed to suppliers
      - expenses accrued
      - loans still to repay

    Returns the components as well as the total, so a statement can show the
    bridge from fund balances to net assets line by line without recomputing
    anything. Trust funds are excluded: that money is held on the field's behalf
    and is matched by the trust payable, so it is not the church's own worth.
    """
    import datetime as _dt
    from decimal import Decimal
    as_of = as_of or _dt.date.today()

    from reports.services import balances as _bal
    rows = _bal.department_summary(None, as_of)
    local_funds = sum((r["closing"] for r in rows if not r.get("is_trust")), Decimal(0))

    from assets.models import nbv_total
    nbv = Decimal(nbv_total(as_of) or 0)

    from cashbook.views import (open_payables_total, open_accruals_total,
                                unexpired_prepayments_total)
    payables = Decimal(open_payables_total(as_of) or 0)
    accruals = Decimal(open_accruals_total(as_of) or 0)
    prepaid = Decimal(unexpired_prepayments_total(as_of) or 0)

    from loans.services import reporting as _loans
    loans_payable = Decimal(_loans.outstanding_liability(as_of)["total"] or 0)

    accrual_adj = prepaid - payables - accruals
    total = local_funds + nbv + accrual_adj - loans_payable
    return {
        "local_funds": local_funds,
        "fixed_assets": nbv,
        "prepayments": prepaid,
        "payables": payables,
        "accruals": accruals,
        "accrual_adjustment": accrual_adj,
        "loans_payable": loans_payable,
        "total": total,
    }


metrics.register(Metric(
    "net_assets", "Net assets (as at)", "Balance",
    "The church's own worth as at a date: local fund balances, plus fixed assets "
    "at written-down value, plus prepayments, less payables, accruals and loans "
    "outstanding. Trust funds are excluded — that money is held on the field's "
    "behalf and is matched by the trust payable. Returns the components as well "
    "as the total so a statement can show the bridge without recomputing it.",
    "core.metrics._net_assets", inputs="as_of"),
    lambda as_of=None: _net_assets(as_of))


def _non_cash_items(start=None, end=None):
    """Everything that changed the church's net assets in the period without any
    money moving.

    One definition, read by every report that needs to explain why net assets
    moved differently from the cash result:

    * **depreciation** — assets consumed in use (reduces net assets)
    * **donated assets** — gifts in kind received (increases net assets)
    * **disposal gain/(loss)** — proceeds less what the asset was still worth

    `net` is their combined effect on net assets. Depreciation is capped at
    today, because charging months that have not happened would overstate it
    against cash figures that are actuals.
    """
    import datetime as _dt
    from decimal import Decimal
    end = end or _dt.date.today()
    charge_to = min(end, _dt.date.today())
    depreciation = (_asset_depreciation_expense(start, charge_to)
                    if (start is None or charge_to >= start) else Decimal(0))
    donated = _donated_assets(start, end)
    disposal = _disposal_gain_loss(start, end)
    return {
        "depreciation": depreciation,
        "donated_assets": donated,
        "disposal_gain_loss": disposal,
        "net": donated + disposal - depreciation,
        "any": bool(depreciation or donated or disposal),
    }


metrics.register(Metric(
    "non_cash_items", "Non-cash items (period)", "Income",
    "Movements in net assets during the period with no money attached: "
    "depreciation charged, assets donated in kind, and the gain or loss on "
    "disposals. `net` is their combined effect on net assets. Reports show these "
    "separately from the cash result rather than inside it.",
    "core.metrics._non_cash_items", inputs="start, end"),
    lambda start=None, end=None: _non_cash_items(start, end))


def _total_expenditure_accrual(start=None, end=None, cash_expenditure=None):
    """Cash operating expenditure plus depreciation — expenditure on an accrual
    basis. Pass the report's own cash figure so it stays consistent with whatever
    that report includes or excludes; depreciation is added from the register."""
    from decimal import Decimal
    cash = Decimal(cash_expenditure or 0)
    return cash + _non_cash_items(start, end)["depreciation"]


metrics.register(Metric(
    "total_expenditure_accrual", "Expenditure including depreciation (period)", "Expense",
    "A report's cash operating expenditure plus the depreciation charged for the "
    "period. Lets a report state the accrual result without recomputing "
    "depreciation for itself.",
    "core.metrics._total_expenditure_accrual", inputs="start, end, cash_expenditure"),
    lambda start=None, end=None, cash_expenditure=None:
        _total_expenditure_accrual(start, end, cash_expenditure))


def _disposed_carrying_value(start=None, end=None):
    """Net book value, at the date each left, of assets disposed of during the
    period — what the register lost through disposals, as opposed to through
    depreciation. Lets the movement in fixed assets be stated from real figures
    rather than one line absorbing the difference."""
    from decimal import Decimal
    import datetime as _dt
    m = _assets()
    qs = m.FixedAsset.objects.filter(disposed=True, disposed_on__isnull=False)
    if start:
        qs = qs.filter(disposed_on__gte=start)
    if end:
        qs = qs.filter(disposed_on__lte=end)
    total = Decimal(0)
    for a in qs:
        cost = Decimal(a.cost or 0)
        total += cost - Decimal(a.accumulated_depreciation(a.disposed_on) or 0)
    return total


metrics.register(Metric(
    "disposed_carrying_value", "Carrying value of disposals (period)", "Balance",
    "Net book value, as at the disposal date, of assets disposed of during the "
    "period. Used with additions and depreciation to state the movement in "
    "fixed assets from real figures.",
    "core.metrics._disposed_carrying_value", inputs="start, end"),
    lambda start=None, end=None: _disposed_carrying_value(start, end))


def _disposal_gain_loss(start=None, end=None):
    """Gain/(loss) on asset disposals in the period, from the register. The only
    part of a disposal that belongs in the income result — the proceeds
    themselves are a capital receipt, excluded from income."""
    from decimal import Decimal
    from django.db.models import Sum
    m = _assets()
    qs = m.FixedAsset.objects.filter(disposed=True)
    if start:
        qs = qs.filter(disposed_on__gte=start)
    if end:
        qs = qs.filter(disposed_on__lte=end)
    return qs.aggregate(t=Sum("disposal_gain_loss"))["t"] or Decimal(0)


metrics.register(Metric(
    "disposal_gain_loss", "Gain/(loss) on disposals (period)", "Income",
    "Proceeds less net book value on assets disposed of in the period. The "
    "proceeds themselves are a capital receipt and are excluded from income.",
    "core.metrics._disposal_gain_loss", inputs="start, end"),
    lambda start=None, end=None: _disposal_gain_loss(start, end))


def _donated_assets(start=None, end=None):
    """Fair value of assets donated to the church in the period, from the
    acquisition register. Non-cash: no Transaction exists for these, which is
    why the Income & Expenditure statement reports them separately rather than
    inside its (cash) income total."""
    from decimal import Decimal
    from django.db.models import Sum
    from assets.models import Acquisition
    qs = Acquisition.objects.filter(source=Acquisition.Source.DONATION)
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    return qs.aggregate(t=Sum("amount"))["t"] or Decimal(0)


def _donated_assets_detail(start=None, end=None):
    """The donated assets behind `donated_assets`, for the statement's schedule."""
    from assets.models import Acquisition
    qs = (Acquisition.objects.filter(source=Acquisition.Source.DONATION)
          .select_related("asset", "fund"))
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    return list(qs.order_by("date"))


metrics.register(Metric(
    "donated_assets", "Donated assets (period)", "Income",
    "Fair value of assets donated in kind during the period, from the "
    "acquisition register. Non-cash: credited to net assets, not to income, so "
    "it is reported outside the cash income total.",
    "core.metrics._donated_assets", inputs="start, end"),
    lambda start=None, end=None: _donated_assets(start, end))

metrics.register(Metric(
    "donated_assets_detail", "Donated assets — schedule (period)", "Income",
    "The individual donated assets making up `donated_assets`.",
    "core.metrics._donated_assets_detail", inputs="start, end"),
    lambda start=None, end=None: _donated_assets_detail(start, end))


def _acquisition_coverage(as_of=None):
    from assets.services.preflight import acquisition_coverage
    return acquisition_coverage(as_of)


metrics.register(Metric(
    "acquisition_coverage", "Acquisition coverage (pre-flight)", "Balance",
    "Explains any difference between the register's cost and the fixed-asset "
    "control account: assets acquired after the opening date whose cost no "
    "linked capital payment or donation carries (ledger short), and capital "
    "payments dated after the opening date on assets the opening already brought "
    "in (ledger over). `predicted_diff` equals the register_vs_ledger cost "
    "difference. Read-only diagnostic.",
    "assets.services.preflight.acquisition_coverage", inputs="as_of"),
    lambda as_of=None: _acquisition_coverage(as_of))


def _register_vs_ledger(as_of=None):
    """The register↔ledger reconciliation control (EAM Phase 1). Returns, for the
    fixed-asset control accounts, the register (subsidiary) figure, the ledger
    (control-account) figure, and their difference — which must be zero once the
    asset opening balance and every monthly depreciation run through `as_of` are
    posted. Surfaced on the dashboard and enforced by a guard test."""
    import datetime as _dt
    from decimal import Decimal
    from django.db.models import Sum
    from ledger.models import JournalLine
    as_of = as_of or _dt.date.today()

    def _bal(key):
        agg = (JournalLine.objects.filter(account__system_key=key, entry__date__lte=as_of)
               .aggregate(d=Sum("debit"), c=Sum("credit")))
        return (agg["d"] or Decimal(0)) - (agg["c"] or Decimal(0))

    reg_cost = Decimal(_asset_cost_total(as_of) or 0)
    reg_accdep = Decimal(_asset_accdep_total(as_of) or 0)
    led_cost = _bal("FIXED_ASSETS")
    led_accdep = -_bal("ACCUM_DEPRECIATION")   # contra-asset carries a credit balance
    return {
        "cost": {"register": reg_cost, "ledger": led_cost, "diff": reg_cost - led_cost},
        "accdep": {"register": reg_accdep, "ledger": led_accdep,
                   "diff": reg_accdep - led_accdep},
        "nbv": {"register": reg_cost - reg_accdep, "ledger": led_cost - led_accdep,
                "diff": (reg_cost - reg_accdep) - (led_cost - led_accdep)},
    }


metrics.register(Metric(
    "register_vs_ledger", "Asset register vs ledger reconciliation", "Balance",
    "Per control account (cost, accumulated depreciation, NBV): the register "
    "(subsidiary) figure, the ledger (control-account) figure and their "
    "difference. Zero once the asset opening balance and all monthly "
    "depreciation runs through the date are posted.",
    "core.metrics._register_vs_ledger", inputs="as_of"),
    lambda as_of=None: _register_vs_ledger(as_of))


# ===========================================================================
# Fund-group (leader-scope) metrics — recommendation C4 (#24, #31).
#
# A leader sees a fund and its sub-accounts. These are the report definitions
# restricted to that set of funds, so the leader pages read the same figures
# the reports do instead of computing their own: income uses THE income-credit
# filter above; spend is the report's operating expense per fund
# (approved/paid, liability vouchers excluded, refunds netted).
# ===========================================================================

def _ids(fund_ids):
    return sorted(set(fund_ids or ()))


def _fund_income(start=None, end=None, fund_ids=()):
    from django.db.models import Sum
    return (income_credits(start, end).filter(department_id__in=_ids(fund_ids))
            .aggregate(s=Sum("amount"))["s"] or Decimal(0))


def _fund_income_count(start=None, end=None, fund_ids=()):
    return income_credits(start, end).filter(department_id__in=_ids(fund_ids)).count()


def _fund_spend(start=None, end=None, fund_ids=()):
    per = _b().expenses_by_department(start, end, include_remittance=False)
    return sum((per.get(i, Decimal(0)) for i in _ids(fund_ids)), Decimal(0))


def _fund_income_by_month(start=None, end=None, fund_ids=()):
    from django.db.models import Sum
    from django.db.models.functions import ExtractMonth
    return {r["m"]: (r["t"] or Decimal(0)) for r in
            income_credits(start, end).filter(department_id__in=_ids(fund_ids))
            .annotate(m=ExtractMonth("date")).values("m").annotate(t=Sum("amount"))}


def _fund_spend_by_month(start=None, end=None, fund_ids=()):
    """Operating spend per calendar month, on the same basis as _fund_spend
    (refunds netted in the month they were received)."""
    from django.db.models import Q
    from reports.services import spend
    where = spend.NOT_LIABILITY & Q(department_id__in=_ids(fund_ids))
    out = {}
    for (_, month), amount in spend.by_month(where, start, end).items():
        out[month] = out.get(month, Decimal(0)) + amount
    return out


def _fund_income_by_channel(start=None, end=None, fund_ids=()):
    from django.db.models import Sum
    return [(r["channel"], r["t"] or Decimal(0)) for r in
            income_credits(start, end).filter(department_id__in=_ids(fund_ids))
            .values("channel").annotate(t=Sum("amount")).order_by("-t")]


def _fund_top_givers(start=None, end=None, fund_ids=(), limit=6):
    from django.db.models import Count, Sum
    return [{"name": r["member__name"] or r["payer_name"], "total": r["t"] or Decimal(0),
             "count": r["n"]} for r in
            income_credits(start, end).filter(department_id__in=_ids(fund_ids))
            .values("member__name", "payer_name")
            .annotate(t=Sum("amount"), n=Count("id")).order_by("-t")[:limit]]


for _key, _label, _cat, _defn, _fn in (
    ("fund_group_income", "Income for a group of funds", "Income",
     "Income credits (see income_credit_filter) into the given funds.", _fund_income),
    ("fund_group_gift_count", "Number of gifts to a group of funds", "Income",
     "Count of income credits into the given funds.", _fund_income_count),
    ("fund_group_spend", "Operating spend for a group of funds", "Expense",
     "expenses_by_department(include_remittance=False) summed over the given "
     "funds: approved/paid, liability vouchers excluded, refunds netted.", _fund_spend),
    ("fund_group_income_by_month", "Monthly income for a group of funds", "Income",
     "fund_group_income split by calendar month.", _fund_income_by_month),
    ("fund_group_spend_by_month", "Monthly spend for a group of funds", "Expense",
     "fund_group_spend split by calendar month.", _fund_spend_by_month),
    ("fund_group_income_by_channel", "Income by channel for a group of funds", "Income",
     "fund_group_income split by receipt channel, largest first.", _fund_income_by_channel),
    ("fund_group_top_givers", "Top contributors to a group of funds", "Income",
     "The largest contributors by fund_group_income.", _fund_top_givers),
):
    metrics.register(Metric(_key, _label, _cat, _defn, f"core.metrics.{_fn.__name__}",
                            unit="count" if _key.endswith("count") else "KES",
                            inputs="start, end, fund_ids",
                            notes="Leader pages (C4)."), _fn)


# ===========================================================================
# Metrics behind the registry versions of the legacy reports
# ===========================================================================
# Each forwards to the service the legacy page itself calls (or that the
# page's inline calculation was moved into), so a registry report and its
# legacy page read one implementation. Inputs follow the ReportContext rule:
# "start, end…" metrics receive the report's period automatically.

def _forward(path):
    mod_path, _, fn_name = path.rpartition(".")

    def impl(*args, **kwargs):
        import importlib
        return getattr(importlib.import_module(mod_path), fn_name)(*args, **kwargs)
    impl.__name__ = fn_name
    return impl


LEGACY_REPORT_METRICS = (
    # key, label, category, definition, authoritative, inputs, unit
    ("envelope_sabbath_statement", "Envelope statement for one Sabbath",
     "Income",
     "Every envelope receipted for one Sabbath's week, its lines per fund "
     "(numbered sub-accounts under their parent), fund totals, and the trust, "
     "local and grand totals.",
     "reports.services.envelope_reports.sabbath_statement", "date", "KES"),
    ("collections_detail", "Collections by fund (period)", "Income",
     "Confirmed credits not excluded from income, per fund, with receipt "
     "counts, trust / local subtotals, expenditure and net — the same basis "
     "as collections_summary_monthly.",
     "reports.services.monthly.collections_detail", "start, end", "KES"),
    ("active_member_count", "Active members", "Members",
     "Members currently marked active.",
     "reports.services.member_giving.active_member_count", "—", "count"),
    ("giver_count", "Members who gave (period)", "Members",
     "Distinct members with a confirmed credit in the period.",
     "reports.services.member_giving.giver_count", "start, end", "count"),
    ("remittance_dashboard", "Remittance position per trust fund", "Trust",
     "Per trust fund: collected, remitted, outstanding (receipted, still to "
     "remit), unreceipted, and days the oldest unremitted money has waited. "
     "Built on trust_summary.",
     "reports.services.remittance.remittance_dashboard_rows", "start, end",
     "KES"),
    ("remittance_batches_recent", "Recent remittance batches", "Trust",
     "The most recent remittance batches, newest first.",
     "reports.services.remittance.recent_batches", "limit", "KES"),
)


def register_forwarding_metrics(entries):
    for key, label, cat, defn, path, inputs, unit in entries:
        metrics.register(Metric(key, label, cat, defn, path, unit=unit,
                                inputs=inputs,
                                notes="Shared with the legacy report page."),
                         _forward(path))


register_forwarding_metrics(LEGACY_REPORT_METRICS)


def _subject_first(path, subject):
    """Adapter for a service written ``fn(subject, start, end)`` (a fund, a
    group, a member): the metric is called ``(start, end, subject=…)`` so the
    report's period is applied automatically."""
    impl = _forward(path)

    def call(start=None, end=None, **kw):
        return impl(kw.pop(subject), start, end, **kw)
    call.__name__ = impl.__name__
    return call


for _key, _label, _cat, _defn, _path, _subject in (
    ("fund_ledger", "Fund ledger", "Balance",
     "One fund's cash ledger for the period: brought-forward opening, every "
     "receipt (financing receipts labelled), payment, refund and transfer "
     "with a running balance, the closing balance, and the sub-account and "
     "development-group roll-up with combined figures.",
     "reports.services.fund_ledger.fund_ledger", "dept"),
    ("fund_giving_by_member", "Fund giving by member", "Income",
     "Income credits to a fund and all its sub-accounts for the period, per "
     "member (or payer name), with loose giving totalled separately.",
     "reports.services.fund_ledger.fund_giving_by_member", "dept"),
    ("dev_group_members", "Development group member contributions", "Income",
     "Per member of one development group: contributions and total for the "
     "period.", "reports.services.balances.dev_group_members", "group"),
):
    metrics.register(Metric(_key, _label, _cat, _defn, _path,
                            inputs=f"start, end, {_subject}",
                            notes="Shared with the legacy report page."),
                     _subject_first(_path, _subject))

register_forwarding_metrics((
    ("dev_unassigned", "Unassigned development contributions", "Income",
     "Count and total of development contributions not yet assigned to a "
     "group (loan financing excluded).",
     "reports.services.devgroup_reports.unassigned_summary", "—", "KES"),
))

register_forwarding_metrics((
    ("expense_analysis", "Expense analysis", "Expense",
     "Approved / paid spending (liability vouchers excluded) by top-level fund "
     "with its budget, by category and by claimant, and the claims still "
     "pending or approved-unpaid.",
     "reports.services.cash_reports.expense_analysis", "start, end", "KES"),
    ("cash_income_expenditure", "Income & expenditure (cash basis)", "Income",
     "Local income, expenditure excluding remittances and capital, the "
     "disposal result and surplus, non-cash items, and the trust collected, "
     "capital and remittance memos.",
     "reports.services.cash_reports.cash_income_expenditure", "start, end",
     "KES"),
    ("cash_book", "Cash book", "Balance",
     "Cash-effective receipts and approved / paid expenses in date order "
     "with the opening cash balance and the running balance.",
     "reports.services.cash_reports.cash_book", "start, end", "KES"),
    ("bank_reconciliation_summary", "Bank reconciliation summary", "Balance",
     "Bank-channel credits and debits, bank lines in review, and the latest "
     "statement reconciliation on or before period end with its adjustments and variance.",
     "reports.services.cash_reports.reconciliation_summary", "start, end",
     "KES"),
    ("income_expense_by_fund", "Income and expenses by fund", "Income",
     "Active confirmed and unconfirmed receipts excluding deposits of counted "
     "cash, bank memos and matched refunds, and approved / paid expenses per fund, with "
     "totals and net — the daily and weekly summaries' basis.",
     "reports.services.cash_reports.income_expense_by_fund", "start, end",
     "KES"),
    ("cash_flow_by_month", "Cash flow by month", "Balance",
     "Per month of a year: income inflow, approved / paid outflow, net and "
     "running total.",
     "reports.services.cash_reports.cash_flow_by_month", "year", "KES"),
    ("annual_income_expenditure", "Income and expenditure by year", "Income",
     "Income and expenditure for every year on record, the historical "
     "reference years, and monthly seasonality from the historical records.",
     "reports.services.cash_reports.annual_summary", "—", "KES"),
    ("bank_position_report", "Bank position with explanations", "Balance",
     "bank_position plus the live cleared balance and, when the system and "
     "the bank disagree, the bank lines most likely to explain the gap.",
     "reports.services.cash_reports.bank_position_report", "as_of", "KES"),
    ("cash_forecast", "Cash forecast", "Balance",
     "Projected cash position at 30 days, a quarter and a year: giving "
     "run-rate, pledges due, recurring and discretionary spending.",
     "core.services.forecast.horizons", "—", "KES"),
))

register_forwarding_metrics((
    ("board_budget", "Board budget summary", "Budget",
     "Per department for a year: budget by source of funds (own, Local "
     "Church Budget, other), total, and the prior year's total, with the "
     "Local Church Budget's departmental allocations.",
     "reports.services.budget.board_budget", "year", "KES"),
    ("budget_document", "Budget document", "Budget",
     "The year's budget plan per fund (B/F, projected income and expenses "
     "by month and quarter, support, projected balance), the month-end cash "
     "position, last year's actuals beside the plan, the Local Church Budget "
     "lines and allocations, and every budget line.",
     "reports.services.budget_documents.budget_document_context", "year",
     "KES"),
    ("budget_review", "Budget review", "Budget",
     "Projected against actual income and expenses per fund as at a date, "
     "with plan-to-date, balances against budgeted closing, and takeaways.",
     "reports.services.budget_plan.budget_review", "year, as_at, fund_id",
     "KES"),
    ("budget_estimates", "Budget estimates for next year", "Budget",
     "Per fund: last year's actuals, this year's budget, actual and expected "
     "outturn, and a suggested estimate for next year.",
     "reports.services.budget_estimates.budget_estimates", "year, as_at",
     "KES"),
))

register_forwarding_metrics((
    ("loan_report", "Loan report catalogue", "Loan",
     "The rows and totals of one loan report (kind: liability, outstanding, "
     "ageing, maturity, by_fund, by_lender, repayments, interest, "
     "conversions), filtered by loan or transaction date, fund, lender, "
     "status and type, as at a date.",
     "loans.services.reporting.loan_report",
     "kind, start, end, fund, lender, status, loan_type, as_of", "KES"),
))

metrics.register(Metric(
    "member_statement", "Member giving statement", "Income",
    "One member's income credits for the period, per fund (total and number "
    "of gifts), with the grand total: the statement the office prints and the "
    "member sees in the portal.",
    "reports.services.member_giving.statement", inputs="start, end, member",
    notes="Shared with the legacy report page and the member portal."),
    _subject_first("reports.services.member_giving.statement", "member"))

register_forwarding_metrics((
    ("changes_in_net_assets", "Statement of changes in net assets", "Balance",
     "Opening, surplus/(deficit) from operations, capital reclassification, "
     "donated assets, depreciation, disposals, transfers and closing for "
     "general funds, designated development funds and property.",
     "reports.services.net_assets.changes_in_net_assets", "start, end", "KES"),
    ("audit_trail", "Audit trail", "Control",
     "Change history of transactions, expenses, members, allocation rules "
     "and envelope batches, newest first, with each row's reference, amount "
     "and link; filtered by date, record type, user, change and search term.",
     "reports.services.audit_trail.audit_trail",
     "start, end, model, user, change_type, q", "—"),
))
