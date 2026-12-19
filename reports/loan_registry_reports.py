"""The loan report catalogue on the report registry.

Every loan report is one parameterised section over the ``loan_report``
metric (``loans.services.reporting.loan_report``, shared with the legacy
/reports/loans/ pages), so each reads exactly as its legacy page:

* the period bounds the loan date (or, for the histories, the transaction
  date) **only when one is chosen**; with no period the whole history is
  read, as the legacy pages do (``default_period`` = all time);
* "As at" defaults to today;
* fund, lender, status and loan type filter the loan set.

``financing_v2`` (cash flow from financing) reads ``financing_activity`` for
the period, like /reports/loans/financing/.
"""
from __future__ import annotations

import datetime as dt

from core.reporting import Report, registry
from core.reporting.layout import LayoutMeta
from reports import registry_common as rc
from reports.registry_common import MetricTable


def loan_args(kind):
    def args(ctx, f):
        return {"kind": kind, "start": ctx.start, "end": ctx.end,
                "fund": f.get("fund") or None, "lender": f.get("lender") or None,
                "status": f.get("status") or None,
                "loan_type": f.get("loan_type") or None,
                "as_of": f.get("as_of") or dt.date.today()}
    return args


def _maturity_class(r):
    return "Overdue" if r["overdue"] else ("Current" if r["current"] else "Long-term")


def _txn_row(t, label="amount"):
    return {"date": t.date, "number": t.loan.number, "lender": t.loan.lender.name,
            "fund": t.loan.fund.name, label: t.amount,
            "voucher": t.expense.voucher_no if t.expense_id else ""}


_TXN_COLS = [rc.date("date", "Date"), rc.text("number", "Loan no"),
             rc.text("lender", "Lender"), rc.text("fund", "Fund")]


def loan_table(kind, title, columns, rows, total=None, key=None, **kw):
    """One parameterised section for the whole loan catalogue."""
    return MetricTable(key or f"loans_{kind}", title, "loan_report",
                       args=loan_args(kind), columns=columns, rows=rows,
                       total=total, **kw)


def _filters(as_of=True, status=True):
    fs = rc.loan_filters()
    if not status:
        fs = [x for x in fs if x.name != "status"]
    return fs + ([rc.as_of_filter()] if as_of else [])


def _loan_report(key, title, description, sections, as_of=True, status=True):
    registry.register(Report(
        key=key, title=title, description=description, category="Loans",
        permission=rc.can_view_reports, default_period=rc.all_time,
        filters=_filters(as_of, status), sections=sections))


_loan_report(
    "loan_liability_v2", "Loan liability schedule",
    "Every loan's original principal, outstanding principal and interest as "
    "at a date — the Loan Liability Schedule on the report registry.",
    [loan_table(
        "liability", "Liability schedule",
        [rc.text("number", "Loan no"), rc.text("lender", "Lender"),
         rc.text("fund", "Fund"), rc.date("loan_date", "Loan date"),
         rc.date("maturity_date", "Maturity"),
         rc.money("original_principal", "Original principal"),
         rc.money("outstanding_principal", "Outstanding principal"),
         rc.money("outstanding_interest", "Outstanding interest"),
         rc.money("total_outstanding", "Total outstanding"),
         rc.percent("interest_rate", "Rate %"), rc.text("status", "Status"),
         rc.count("days_to_maturity", "Days to maturity")],
        lambda d, f: [{k: r[k] for k in (
            "number", "lender", "fund", "loan_date", "maturity_date",
            "original_principal", "outstanding_principal",
            "outstanding_interest", "total_outstanding", "interest_rate",
            "status")} | {"days_to_maturity": r["days_to_maturity"]
                          if r["days_to_maturity"] is not None else ""}
            for r in d["rows"]],
        lambda d, f: {"number": "TOTAL",
                      "outstanding_principal": d["total_outstanding"],
                      "outstanding_interest": d["total_interest"],
                      "total_outstanding": d["total"]})])

_loan_report(
    "loans_outstanding_v2", "Outstanding loans",
    "Loans with principal still outstanding as at a date, overdue ones "
    "marked — Outstanding Loans on the report registry.",
    [loan_table(
        "outstanding", "Outstanding loans",
        [rc.text("number", "Loan no"), rc.text("lender", "Lender"),
         rc.text("fund", "Fund"), rc.date("loan_date", "Loan date"),
         rc.date("maturity_date", "Maturity"),
         rc.money("outstanding_principal", "Outstanding principal"),
         rc.text("status", "Status"), rc.text("overdue", "Overdue")],
        lambda d, f: [{k: r[k] for k in (
            "number", "lender", "fund", "loan_date", "maturity_date",
            "outstanding_principal", "status")}
            | {"overdue": "Yes" if r["overdue"] else ""} for r in d["rows"]],
        lambda d, f: {"number": "TOTAL", "outstanding_principal": d["total"]})])

_loan_report(
    "loan_ageing_v2", "Loan ageing",
    "Outstanding loans by age since the loan date, in buckets — Loan Ageing "
    "on the report registry.",
    [loan_table(
        "ageing", "By age", [rc.text("bucket", "Age"), rc.count("count", "Loans"),
                             rc.money("amount", "Outstanding")],
        lambda d, f: [{"bucket": label, "count": b["count"], "amount": b["amount"]}
                      for label, b in d["buckets"].items()],
        lambda d, f: {"bucket": "TOTAL",
                      "count": sum(b["count"] for b in d["buckets"].values()),
                      "amount": d["total"]},
        key="loans_ageing_buckets", layout=LayoutMeta(order=10)),
     loan_table(
        "ageing", "Loans",
        [rc.text("number", "Loan no"), rc.text("lender", "Lender"),
         rc.text("fund", "Fund"), rc.count("age", "Age (days)"),
         rc.text("bucket", "Bucket"), rc.money("outstanding", "Outstanding")],
        lambda d, f: [{"number": r["loan"].number, "lender": r["loan"].lender.name,
                       "fund": r["loan"].fund.name, "age": r["age_days"],
                       "bucket": r["bucket"], "outstanding": r["outstanding"]}
                      for r in d["rows"]],
        lambda d, f: {"number": "TOTAL", "outstanding": d["total"]},
        key="loans_ageing_rows", layout=LayoutMeta(order=20, priority=80))])

_loan_report(
    "loan_maturity_v2", "Loan maturity schedule",
    "Outstanding loans by maturity date: overdue, due within twelve months "
    "and long-term — the Loan Maturity Schedule on the report registry.",
    [loan_table(
        "maturity", "Maturity", [rc.text("item", "Classification"),
                                 rc.money("amount", "Outstanding")],
        lambda d, f: [{"item": "Overdue", "amount": d["overdue_total"]},
                      {"item": "Current (within 12 months)",
                       "amount": d["current_total"]},
                      {"item": "Long-term", "amount": d["long_term_total"]}],
        lambda d, f: {"item": "TOTAL", "amount": d["overdue_total"]
                      + d["current_total"] + d["long_term_total"]},
        key="loans_maturity_summary", layout=LayoutMeta(order=10)),
     loan_table(
        "maturity", "Loans by maturity",
        [rc.text("number", "Loan no"), rc.text("lender", "Lender"),
         rc.text("fund", "Fund"), rc.date("maturity_date", "Maturity"),
         rc.money("outstanding", "Outstanding"),
         rc.count("days", "Days to maturity"),
         rc.text("cls", "Classification")],
        lambda d, f: [{"number": r["loan"].number, "lender": r["loan"].lender.name,
                       "fund": r["loan"].fund.name,
                       "maturity_date": r["maturity_date"],
                       "outstanding": r["outstanding"], "days": r["days"],
                       "cls": _maturity_class(r)} for r in d["rows"]],
        key="loans_maturity_rows", layout=LayoutMeta(order=20, priority=80))])

_loan_report(
    "loans_by_fund_v2", "Loans by fund",
    "Loans received, repaid and outstanding per fund — Loans by Fund on the "
    "report registry.",
    [loan_table(
        "by_fund", "Loans by fund",
        [rc.text("fund", "Fund"), rc.count("count", "Loans"),
         rc.money("received", "Received"), rc.money("repaid", "Repaid"),
         rc.money("outstanding", "Outstanding")],
        lambda d, f: [{"fund": r["fund"].name, "count": r["count"],
                       "received": r["received"], "repaid": r["repaid"],
                       "outstanding": r["outstanding"]} for r in d["rows"]],
        lambda d, f: {"fund": "TOTAL", "outstanding": d["total_outstanding"]})])

_loan_report(
    "loans_by_lender_v2", "Loans by lender",
    "Loans received, repaid and outstanding per lender — Loans by Lender on "
    "the report registry.",
    [loan_table(
        "by_lender", "Loans by lender",
        [rc.text("lender", "Lender"), rc.text("member", "Member?"),
         rc.count("count", "Loans"), rc.money("received", "Received"),
         rc.money("repaid", "Repaid"), rc.money("outstanding", "Outstanding")],
        lambda d, f: [{"lender": r["lender"].name,
                       "member": "Yes" if r["is_member"] else "",
                       "count": r["count"], "received": r["received"],
                       "repaid": r["repaid"], "outstanding": r["outstanding"]}
                      for r in d["rows"]],
        lambda d, f: {"lender": "TOTAL", "outstanding": d["total_outstanding"]})])

_loan_report(
    "loan_repayments_v2", "Loan repayment history",
    "Principal repayments by date — Loan Repayment History on the report "
    "registry.",
    [loan_table(
        "repayments", "Principal repayments",
        _TXN_COLS + [rc.money("amount", "Amount"), rc.text("voucher", "Voucher")],
        lambda d, f: [_txn_row(t) for t in d["rows"]],
        lambda d, f: {"date": "TOTAL", "amount": d["total"]})], as_of=False)

_loan_report(
    "loan_interest_v2", "Loan interest",
    "Interest paid on loans by date — the Loan Interest Report on the report "
    "registry.",
    [loan_table(
        "interest", "Interest paid",
        _TXN_COLS + [rc.money("amount", "Interest paid"),
                     rc.text("voucher", "Voucher")],
        lambda d, f: [_txn_row(t) for t in d["rows"]],
        lambda d, f: {"date": "TOTAL", "amount": d["total"]})], as_of=False)


def _conversion_row(t):
    member = (t.income_transaction.member.name
              if t.income_transaction_id and t.income_transaction.member_id else "")
    return {"date": t.date, "type": t.get_kind_display(), "number": t.loan.number,
            "lender": t.loan.lender.name, "fund": t.loan.fund.name,
            "amount": t.amount, "member": member}


_loan_report(
    "loans_converted_v2", "Loans converted to donations",
    "Loans converted to donations or written off — Loans Converted on the "
    "report registry.",
    [loan_table(
        "conversions", "Totals", [rc.text("item", "Item"),
                                  rc.money("amount", "Amount")],
        lambda d, f: [{"item": "Converted to donations",
                       "amount": d["converted_total"]},
                      {"item": "Written off", "amount": d["writeoff_total"]}],
        lambda d, f: {"item": "TOTAL",
                      "amount": d["converted_total"] + d["writeoff_total"]},
        key="loans_conversions_summary", layout=LayoutMeta(order=10)),
     loan_table(
        "conversions", "Conversions and write-offs",
        [rc.date("date", "Date"), rc.text("type", "Type"),
         rc.text("number", "Loan no"), rc.text("lender", "Lender"),
         rc.text("fund", "Fund"), rc.money("amount", "Amount"),
         rc.text("member", "Member credited")],
        lambda d, f: [_conversion_row(t) for t in d["rows"]],
        key="loans_conversions_rows", layout=LayoutMeta(order=20, priority=80))],
    as_of=False, status=False)


registry.register(Report(
    key="financing_v2",
    title="Cash flow from financing activities",
    description="Loan receipts, principal repayments and interest paid in the "
                "period, and the net — Financing Activities on the report "
                "registry.",
    category="Loans",
    permission=rc.can_view_reports,
    default_period=rc.month_to_date,
    sections=[MetricTable(
        "financing", "Financing activities", "financing_activity",
        args=lambda ctx, f: {"start": ctx.start, "end": ctx.end},
        columns=[rc.text("item", "Financing activity"),
                 rc.money("amount", "Amount")],
        rows=lambda d, f: [
            {"item": "Loan receipts (cash in)", "amount": d["receipts"]},
            {"item": "Principal repayments (cash out)", "amount": -d["repayments"]},
            {"item": "Interest paid (cash out)", "amount": -d["interest"]}],
        total=lambda d, f: {"item": "Net cash from financing",
                            "amount": d["net_financing"]})],
))
