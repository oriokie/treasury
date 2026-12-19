"""Expense, cash and bank report figures, moved verbatim out of the legacy
views (``reports/views/overview.py``, ``summaries.py``, ``funds.py``) so each
legacy page and its registry version share one implementation. Behaviour is
unchanged; each function names the page it serves."""
import calendar
import datetime as dt
from collections import defaultdict
from decimal import Decimal

from django.db.models import Q, Sum

from cashbook.models import Expense
from giving.models import Transaction

_PAID = [Expense.Status.APPROVED, Expense.Status.PAID]


# ---- Expenses (/reports/expenses/) -------------------------------------------

def expense_analysis(s, e):
    """Approved / paid spending for [s, e] (liability vouchers excluded) by
    top-level fund with its budget, by category and by claimant, plus every
    claim still pending or approved-unpaid."""
    from departments.models import Department
    from reports.services.budget import budget_amounts_bulk
    eff = Q(status__in=_PAID)
    base = (Expense.objects.filter(eff, date__gte=s, date__lte=e)
            .exclude(doc_class=Expense.DocClass.LIABILITY))
    # consolidate by the top-level fund (sub-account spend rolls into its parent)
    all_depts = list(Department.objects.select_related("parent"))
    parent_of = {}
    tops = {}
    for d in all_depts:
        top = d.parent or d
        parent_of[d.id] = top.name
        tops.setdefault(top.name, top)
    top_budgets = budget_amounts_bulk(e.year, tops.values())
    budget_of = {name: top_budgets.get(top.id) for name, top in tops.items()}
    agg = defaultdict(Decimal)
    for r in base.values("department_id").annotate(total=Sum("amount")):
        agg[parent_of.get(r["department_id"], "Unallocated")] += r["total"] or Decimal(0)
    return {
        "by_dept": [{"name": k, "total": v, "budget": budget_of.get(k)}
                    for k, v in sorted(agg.items(), key=lambda x: -x[1])],
        "by_category": (base.values("category")
                        .annotate(total=Sum("amount")).order_by("-total")),
        "by_claimant": (base.exclude(claimant="").values("claimant")
                        .annotate(total=Sum("amount")).order_by("-total")),
        # The template prints e.department.name for every row, so without
        # select_related each row costs its own query — 41 of this page's 61
        # queries were this one FK being fetched over and over.
        "outstanding": (Expense.objects
                        .filter(status__in=[Expense.Status.PENDING,
                                            Expense.Status.APPROVED])
                        .select_related("department")
                        .order_by("date")),
        "cat_labels": dict(Expense.Category.choices),
    }


# ---- Income & Expenditure, cash basis (/reports/income-expenditure/) ---------

def cash_income_expenditure(s, e):
    """The cash Income & Expenditure account for [s, e]: local income,
    expenditure (remittances and capital excluded), the disposal result, the
    surplus, non-cash items, and the trust / capital / remittance memos."""
    # Income = the church's own (local) revenue only. Trust funds (tithe,
    # the remitted share of combined/thanksgiving offerings, etc.) are
    # collected on behalf of the field — a liability, not revenue — so they
    # are excluded here and shown separately as a memo.
    income = (Transaction.objects.confirmed_credits().filter(
        date__gte=s, date__lte=e, department__is_trust=False,
        excluded_from_income=False)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    trust_collected = (Transaction.objects.confirmed_credits().filter(
        date__gte=s, date__lte=e, department__is_trust=True,
        excluded_from_income=False)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    # Expenditure excludes remittances (they settle the trust liability) AND
    # capital purchases (an asset, not consumed in the period — only any
    # depreciation belongs in an income & expenditure account). Capital
    # additions are shown separately as a memo.
    paid = _PAID
    expense = (Expense.objects.filter(
        date__gte=s, date__lte=e, status__in=paid)
        .exclude(doc_class=Expense.DocClass.LIABILITY)
        .exclude(expenditure_type=Expense.ExpenditureType.CAPITAL)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    capital = (Expense.objects.filter(
        date__gte=s, date__lte=e, status__in=paid,
        expenditure_type=Expense.ExpenditureType.CAPITAL)
        .exclude(doc_class=Expense.DocClass.LIABILITY)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    remittances = (Expense.objects.filter(
        date__gte=s, date__lte=e, status__in=paid,
        category=Expense.Category.REMITTANCE)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    out = {"income": income, "expense": expense}
    # Gain/(loss) on asset disposals in the period — the only part of a disposal
    # that belongs in the income result (the proceeds themselves are a capital
    # receipt, excluded from income above). Sourced from the metrics registry.
    from core.metrics import metrics
    non_cash = metrics.non_cash_items(s, e)
    disposal_gl = non_cash["disposal_gain_loss"]
    out["disposal_gain_loss"] = disposal_gl
    out["net"] = income - expense + disposal_gl
    # Non-cash contributions: assets donated in kind. There is no Transaction
    # for these — they are credited to net assets, not income (EAM §9.4) — so
    # they are reported as their own section, outside the cash income total,
    # and deliberately excluded from `net`.
    out["non_cash"] = non_cash
    out["donated_assets"] = non_cash["donated_assets"]
    out["donated_assets_detail"] = metrics.donated_assets_detail(s, e)
    # Depreciation is a real, posted expense but not a payment, so it does not
    # belong in the cash expenditure figure above. It is reported with the
    # other non-cash items, and the surplus after them is shown alongside the
    # cash result so the statement tells the whole story without either
    # figure being mistaken for the other.
    out["depreciation"] = non_cash["depreciation"]
    out["depreciation_charge"] = -out["depreciation"]   # a deduction, for display
    out["net_after_noncash"] = (disposal_gl + income - expense
                                + out["donated_assets"] - out["depreciation"])
    out["has_noncash"] = bool(out["donated_assets"] or out["depreciation"])
    out["capital"] = capital
    out["trust_collected"] = trust_collected
    out["remittances"] = remittances
    return out


# ---- Cash book (/reports/cashbook/) ------------------------------------------

def cash_book(s, e):
    """Cash-effective receipts and approved / paid expenses for [s, e] in date
    order with a running balance (from zero), and the closing figure."""
    entries = []
    # Cash-effective receipts only, per the one canonical definition:
    # confirmed, not reversed, not a reversal (confirmed_credits), and not
    # a bank-memo row (a manually-receipted bank line whose cash is counted
    # on its envelope entry). The cash book previously summed EVERY credit —
    # unconfirmed, reversed originals, their reversal contras AND memo
    # rows — overstating receipts on all four counts.
    for t in (Transaction.objects.confirmed_credits()
              .filter(date__gte=s, date__lte=e)
              .exclude(channel=Transaction.Channel.BANK,
                       manual_receipt=True)):
        entries.append({"date": t.date, "desc": t.payer_name or t.reference or "Receipt",
                        "credit": t.amount, "debit": None})
    for x in Expense.objects.filter(date__gte=s, date__lte=e,
                                    status__in=_PAID):
        entries.append({"date": x.date, "desc": x.description,
                        "credit": None, "debit": x.amount})
    entries.sort(key=lambda r: r["date"])
    running = Decimal(0)
    for en in entries:
        running += (en["credit"] or 0) - (en["debit"] or 0)
        en["balance"] = running
    return {"entries": entries, "closing": running}


# ---- Reconciliation (/reports/reconciliation/) -------------------------------

def reconciliation_summary(s, e):
    """Bank-channel credits and debits for [s, e], the bank lines still in
    review, and the latest statement reconciliation with its adjustments."""
    from statements.models import BankReconciliation
    bank = Transaction.objects.active().filter(channel=Transaction.Channel.BANK,
                                               date__gte=s, date__lte=e)
    out = {
        "ledger_credits": bank.filter(direction=Transaction.Direction.CREDIT)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0),
        "ledger_debits": bank.filter(direction=Transaction.Direction.DEBIT)
        .aggregate(t=Sum("amount"))["t"] or Decimal(0),
        "unreconciled": bank.filter(
            allocation_status=Transaction.Status.REVIEW).order_by("date"),
    }
    # Proper bank reconciliation: the bank STATEMENT balance reconciles to the
    # BOOK (cashbook) balance through timing/at-hand adjustments — NOT to the
    # raw bank-credit total, which is why a naive "credits vs bank balance"
    # comparison looks wildly off. Show the latest statement reconciliation.
    rec = (BankReconciliation.objects.order_by("-statement_date")
           .prefetch_related("items").first())
    out["rec"] = rec
    if rec:
        adds = [i for i in rec.items.all() if i.effect == "ADD"]
        subs = [i for i in rec.items.all() if i.effect == "SUBTRACT"]
        out["rec_adds"] = adds
        out["rec_subs"] = subs
        out["rec_add_total"] = sum((i.amount for i in adds), Decimal(0))
        out["rec_sub_total"] = sum((i.amount for i in subs), Decimal(0))
        out["rec_computed_book"] = (rec.bank_balance + out["rec_add_total"]
                                    - out["rec_sub_total"])
        out["rec_variance"] = out["rec_computed_book"] - (rec.book_balance or Decimal(0))
    return out


# ---- Daily / weekly summaries (/reports/daily/, /reports/weekly/) ------------

def income_expense_by_fund(start, end):
    """Credits (every non-reversal credit, confirmed or not — the daily and
    weekly summaries' own basis) and approved / paid expenses per fund for
    [start, end], largest first, with their totals and the net."""
    inc = list(Transaction.objects.filter(
        direction=Transaction.Direction.CREDIT, is_reversal=False,
        date__gte=start, date__lte=end).values("department__name")
        .annotate(t=Sum("amount")).order_by("-t"))
    eff = Q(status__in=_PAID)
    exp = list(Expense.objects.filter(eff, date__gte=start, date__lte=end)
               .values("department__name").annotate(t=Sum("amount")).order_by("-t"))
    ti = sum((r["t"] or Decimal(0) for r in inc), Decimal(0))
    te = sum((r["t"] or Decimal(0) for r in exp), Decimal(0))
    return {"income": inc, "expense": exp, "total_income": ti,
            "total_expense": te, "net": ti - te}


def sabbath_week(anchor):
    """(Sunday, Sabbath) of the week containing ``anchor``."""
    from core.utils import sabbath_of
    sab = sabbath_of(anchor)
    return sab - dt.timedelta(days=6), sab


# ---- Cash flow by month (/reports/cash-flow/) --------------------------------

def cash_flow_by_month(year):
    """Per calendar month of ``year``: income inflow, approved / paid
    outflow, net and the running total from 1 January."""
    eff = Q(status__in=_PAID)
    rows, running = [], Decimal(0)
    for m in range(1, 13):
        last = calendar.monthrange(year, m)[1]
        s, e = dt.date(year, m, 1), dt.date(year, m, last)
        inflow = (Transaction.objects.confirmed_credits()
                  .filter(date__gte=s, date__lte=e, excluded_from_income=False)
                  .aggregate(t=Sum("amount"))["t"] or Decimal(0))
        outflow = (Expense.objects.filter(eff, date__gte=s, date__lte=e)
                   .aggregate(t=Sum("amount"))["t"] or Decimal(0))
        net = inflow - outflow
        running += net
        rows.append({"month": dt.date(year, m, 1).strftime("%B"),
                     "inflow": inflow, "outflow": outflow, "net": net,
                     "running": running})
    return {"rows": rows,
            "tot_in": sum((r["inflow"] for r in rows), Decimal(0)),
            "tot_out": sum((r["outflow"] for r in rows), Decimal(0))}


# ---- Annual summary (/reports/annual/) ---------------------------------------

def annual_summary():
    """Income and expenditure for every year on record, the historical
    reference years, and average collection / trust / expenditure by calendar
    month from the historical monthly records."""
    from django.db.models.functions import ExtractYear
    from core.models import HistoricalMonth, HistoricalYear
    income = (Transaction.objects.confirmed_credits()
              .filter(excluded_from_income=False)
              .annotate(yr=ExtractYear("date"))
              .values("yr").annotate(total=Sum("amount")).order_by("yr"))
    expense = (Expense.objects.filter(status__in=_PAID)
               .exclude(doc_class=Expense.DocClass.LIABILITY)
               .annotate(yr=ExtractYear("date"))
               .values("yr").annotate(total=Sum("amount")).order_by("yr"))
    inc = {r["yr"]: r["total"] for r in income}
    exp = {r["yr"]: r["total"] for r in expense}
    years = sorted(set(inc) | set(exp))
    rows = [{"year": y, "income": inc.get(y, 0), "expense": exp.get(y, 0),
             "net": (inc.get(y, 0) or 0) - (exp.get(y, 0) or 0)} for y in years]
    # seasonality: average collection / trust / expenditure by calendar month
    MN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep",
          "Oct", "Nov", "Dec"]
    agg = {m: {"c": 0.0, "t": 0.0, "e": 0.0, "n": 0} for m in range(1, 13)}
    for hm in HistoricalMonth.objects.all():
        a = agg[hm.month]
        a["c"] += float(hm.collection); a["t"] += float(hm.trust_fund)
        a["e"] += float(hm.expenditure); a["n"] += 1
    season = {"labels": MN,
              "collection": [round(agg[m]["c"] / agg[m]["n"], 2) if agg[m]["n"] else 0 for m in range(1, 13)],
              "trust": [round(agg[m]["t"] / agg[m]["n"], 2) if agg[m]["n"] else 0 for m in range(1, 13)],
              "expenditure": [round(agg[m]["e"] / agg[m]["n"], 2) if agg[m]["n"] else 0 for m in range(1, 13)]}
    return {"rows": rows, "historical": list(HistoricalYear.objects.all()),
            "season": season, "has_season": HistoricalMonth.objects.exists()}


# ---- Bank position (/reports/bank-position/) ---------------------------------

def bank_position_report():
    """The bank position (reports.services.balances.bank_position), the live
    cleared balance from the bank feed and its difference, and — when the
    system and statement disagree — the bank lines most likely to explain
    the gap."""
    from reports.services.balances import bank_position
    from statements.services.importer import latest_cleared_balance
    pos = bank_position()
    stmt = pos["stmt"]
    out = {"stmt": stmt}
    for key in ("opening", "bank_credits", "bank_debits", "bank_expenses",
                "system_balance", "statement_balance", "difference"):
        out[key] = pos[key]
    # Where the bank's figure came from and how old it is. Copied through
    # rather than recomputed: the service decides which source wins, and a
    # view that worked it out again could disagree with the number it is
    # printing beside.
    for key in ("balance_source", "balance_stale_days", "balance_note",
                "cleared_balance", "statement_date",
                "register_balance", "register_as_at",
                "live_balance", "live_as_at", "opening_configured"):
        out[key] = pos.get(key)
    # real-time cleared balance from the CBS feed (independent of an imported
    # statement) — often more current than the last uploaded statement.
    live = latest_cleared_balance()
    out["live_balance"] = live
    out["live_difference"] = ((live["balance"] - pos["system_balance"])
                              if live else None)
    # if there is a gap, surface candidates: recent bank rows that look
    # suspicious (unallocated, in review, or unconfirmed) which often explain
    # a difference, plus a note about the statement's own integrity check.
    out["suspects"] = []
    if stmt and out["difference"] and abs(out["difference"]) > Decimal("0.01"):
        suspects = (Transaction.objects.filter(
            channel=Transaction.Channel.BANK)
            .filter(Q(confirmed=False) | Q(allocation_status="REVIEW")
                    | Q(department__isnull=True))
            .order_by("-date")[:50])
        out["suspects"] = [{
            "date": t.date, "payer": t.payer_name or "—",
            "amount": t.amount if t.direction == "CREDIT" else -t.amount,
            "ref": t.mpesa_ref or t.core_ref or t.reference or "",
            "why": ("not confirmed" if not t.confirmed
                    else "in review" if t.allocation_status == "REVIEW"
                    else "no fund"),
            "id": t.id} for t in suspects]
        out["stmt_integrity"] = stmt.balance_check
        out["stmt_integrity_detail"] = stmt.balance_detail
    return out
