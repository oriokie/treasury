"""Fund and development-group pages on the report registry.

* ``fund_ledger_v2``          — /reports/fund/<pk>/          (?fund=<pk>)
* ``fund_members_v2``         — /reports/fund/<pk>/members/  (?fund=<pk>)
* ``dev_groups_v2``           — /reports/dev-groups/ (+ the detailed workbook)
* ``dev_group_members_v2``    — /reports/dev-groups/<pk>/members/ (?group=<pk>)

The legacy pages pick their fund or group from the URL; here it is the shared
fund / development-group filter. Figures come from the ``fund_ledger``,
``fund_giving_by_member``, ``dev_group_progress``, ``dev_unassigned`` and
``dev_group_members`` metrics — the services the legacy pages call.
"""
from __future__ import annotations

from decimal import Decimal

from core.reporting import Report, registry
from core.reporting.layout import LayoutMeta
from reports import registry_common as rc
from reports import report_actions as ra
from reports.registry_common import MetricTable


def _fund_args(ctx, f):
    return {"dept": rc.fund_of(f)}


def _group_args(ctx, f):
    return {"group": rc.group_of(f)}


# ---- Fund ledger -------------------------------------------------------------

def _ledger_summary(d, f):
    pairs = [("Opening balance", d["opening"]),
             ("Receipts", sum((x["credit"] or Decimal(0) for x in d["entries"]),
                              Decimal(0))),
             ("Payments", sum((x["debit"] or Decimal(0) for x in d["entries"]),
                              Decimal(0))),
             ("Closing balance", d["closing"], "grand")]
    if d["has_subaccounts"]:
        pairs += [("Including sub-accounts", None, "heading"),
                  ("Combined opening", d["combined_opening"]),
                  ("Combined receipts", d["combined_receipts"]),
                  ("Combined payments", d["combined_payments"]),
                  ("Combined closing", d["combined_closing"], "grand")]
    return pairs


def _ledger_rows(d, f):
    yield {"id": "", "src": "", "date": "", "desc": "Opening balance",
           "debit": "", "credit": "", "balance": d["opening"],
           "_level": "subtotal"}
    for en in d["entries"]:
        yield {"id": en.get("ref_id", ""), "src": en.get("src", ""),
               "date": en["date"], "desc": en["desc"],
               "debit": en["debit"] or "", "credit": en["credit"] or "",
               "balance": en["balance"]}


def _subaccount_rows(d, f):
    for r in d["subgroups"]:
        sub = r["sub"]
        yield {"id": sub.id, "name": sub.name,
               "type": "Trust" if sub.is_trust else "Local",
               "opening": r["opening"], "receipts": r["receipts"],
               "payments": r["payments"], "closing": r["closing"],
               "_url": rc.url("report_fund", _args=[sub.id])}
    for r in d["dev_rows"]:
        g = r["group"]
        yield {"id": getattr(g, "id", ""), "name": g.name, "type": "Local",
               "opening": "", "receipts": r["receipts"], "payments": "",
               "closing": r["receipts"]}


def _subaccount_columns(d, f):
    cols = [rc.Column("id", "ID", fmt="id"), rc.text("name", "Subgroup", True),
            rc.text("type", "Type"), rc.money("opening", "Opening"),
            rc.money("receipts", "Receipts")]
    if d["sub_show_payments"]:
        cols.append(rc.money("payments", "Payments"))
    return cols + [rc.money("closing", "Closing balance")]


class _SubaccountTable(MetricTable):
    """The sub-account roll-up; omitted for a fund without sub-accounts."""

    def render(self, ctx, filters):
        if rc.fund_of(filters) is None:
            return None
        sd = super().render(ctx, filters)
        data = ctx.metric(self.metric, **self._args(ctx, filters))
        return sd if data["has_subaccounts"] else None


registry.register(Report(
    key="fund_ledger_v2",
    actions_template="reports/actions/fund_ledger.html",
    actions=ra.fund,
    title="Fund ledger",
    description="One fund's ledger for the period — opening balance, every "
                "receipt, payment, refund and transfer with a running balance, "
                "closing balance and the sub-account roll-up. The Fund Ledger "
                "on the report registry.",
    category="Funds",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    filters=[rc.fund_filter()],
    sections=[
        MetricTable("fund_ledger_summary",
                    lambda d, f: d["department"].name, "fund_ledger",
                    args=_fund_args, requires=("fund",), kind="keyvalue",
                    rows=_ledger_summary,
                    layout=LayoutMeta(order=10, priority=100)),
        MetricTable("fund_ledger_entries", "Ledger", "fund_ledger",
                    args=_fund_args, requires=("fund",),
                    columns=[rc.Column("id", "ID", fmt="id"),
                             rc.text("src", "Type"), rc.date("date", "Date"),
                             rc.text("desc", "Description"),
                             rc.money("debit", "Debit"),
                             rc.money("credit", "Credit"),
                             rc.money("balance", "Balance")],
                    rows=_ledger_rows,
                    total=lambda d, f: {"desc": "Closing balance",
                                        "balance": d["closing"]},
                    note="Loan and other financing receipts are fund cash and "
                         "appear here, labelled; they are not income.",
                    layout=LayoutMeta(order=20, priority=100)),
        _SubaccountTable("fund_subaccounts", "Sub-accounts", "fund_ledger",
                         args=_fund_args, requires=("fund",),
                         columns=_subaccount_columns, rows=_subaccount_rows,
                         total=lambda d, f: {"name": "TOTAL",
                                             "opening": d["combined_opening"],
                                             "closing": d["subgroup_total"]},
                         layout=LayoutMeta(order=30, priority=80)),
    ],
))


# ---- Fund giving by member -------------------------------------------------

def _member_rows(d, f):
    for m in d["members"]:
        yield {"name": m["name"], "n": m["n"], "total": m["total"],
               "_url": (rc.url("report_member", _args=[m["member_id"]])
                        if m["member_id"] else None)}
    if d["anon_total"]:
        yield {"name": "(unnamed / loose)", "n": d["anon_count"],
               "total": d["anon_total"]}


registry.register(Report(
    key="fund_members_v2",
    actions_template="reports/actions/fund_members.html",
    actions=ra.fund,
    title="Fund giving by member",
    description="Giving to a fund and all its sub-accounts for the period, "
                "member by member — the Fund Members page on the report "
                "registry.",
    category="Funds",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    filters=[rc.fund_filter()],
    sections=[
        MetricTable("fund_members_summary",
                    lambda d, f: d["department"].name, "fund_giving_by_member",
                    args=_fund_args, requires=("fund",), kind="keyvalue",
                    rows=lambda d, f: [("Named givers total", d["named_total"]),
                                       ("Unnamed / loose", d["anon_total"]),
                                       ("Total given", d["grand_total"], "grand")],
                    layout=LayoutMeta(order=10, priority=90)),
        MetricTable("fund_members", "Giving by member", "fund_giving_by_member",
                    args=_fund_args, requires=("fund",),
                    columns=[rc.text("name", "Member", drilldown=True),
                             rc.count("n", "Gifts"), rc.money("total", "Total")],
                    rows=_member_rows,
                    total=lambda d, f: {"name": "TOTAL",
                                        "total": d["grand_total"]},
                    note="Includes every sub-account of the fund. Giving with "
                         "no member or payer name is totalled as unnamed.",
                    layout=LayoutMeta(order=20, priority=100)),
    ],
))


# ---- Development groups ----------------------------------------------------

def _dev_rows(data, f):
    for r in data:
        g = r["group"]
        yield {"group": g.label if hasattr(g, "label") else g.name,
               "collected": r.get("collected") or Decimal(0),
               "target": r.get("target") or Decimal(0),
               "balance": r.get("balance") or Decimal(0),
               "pct": r.get("pct") or 0,
               "_url": rc.url("report_dev_group_members", _args=[g.id])}


class DevelopmentProgressTable(MetricTable):
    """A group drills down to its contribution detail for this report's dates."""
    def render(self, ctx, filters):
        from urllib.parse import urlencode
        section = super().render(ctx, filters)
        period = urlencode(rc.period_query(ctx))
        if period:
            for row in section.rows:
                if row.url:
                    separator = "&" if "?" in row.url else "?"
                    row.url += separator + period
        return section


def _dev_detailed_xlsx(rendered, request):
    """The detailed all-groups workbook, used by the legacy download link too."""
    from django.http import HttpResponse
    from reports.exports import XLSX_CONTENT_TYPE
    from reports.services.devgroup_reports import (DETAILED_FILENAME,
                                                   detailed_workbook)
    # The visible report has already resolved the period, including its
    # default and preset filters. Do not unpack raw query parameters again.
    start, end = rendered.context.start, rendered.context.end
    resp = HttpResponse(detailed_workbook(start, end),
                        content_type=XLSX_CONTENT_TYPE)
    resp["Content-Disposition"] = f'attachment; filename="{DETAILED_FILENAME}"'
    return resp


registry.register(Report(
    key="dev_groups_v2",
    actions_template="reports/actions/dev_groups.html",
    actions=ra.dev_groups,
    title="Development groups",
    description="Collected against target for every development group, and "
                "the contributions still waiting for a group — the "
                "Development Groups page on the report registry, with its "
                "detailed workbook.",
    category="Funds",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    exporters={"detail": _dev_detailed_xlsx},
    export_labels={"detail": "Detailed workbook"},
    sections=[
        DevelopmentProgressTable("dev_group_progress", "Progress by group",
                    "dev_group_progress",
                    columns=[rc.text("group", "Group", drilldown=True),
                             rc.money("collected", "Collected"),
                             rc.money("target", "Target"),
                             rc.money("balance", "Balance to target"),
                             rc.percent("pct", "% complete")],
                    rows=_dev_rows,
                    total=lambda d, f: {
                        "group": "TOTAL",
                        "collected": sum((r["collected"] for r in d), Decimal(0)),
                        "target": sum((r["target"] for r in d), Decimal(0)),
                        "balance": sum((r["balance"] for r in d), Decimal(0)),
                        "pct": ""},
                    layout=LayoutMeta(order=10, priority=100)),
        MetricTable("dev_unassigned", "Waiting for a group", "dev_unassigned",
                    kind="keyvalue", count_labels=("Contributions",),
                    rows=lambda d, f: [("Contributions", d["count"]),
                                       ("Amount", d["total"], "grand")],
                    note="Development contributions not yet assigned to a "
                         "group (whole history).",
                    layout=LayoutMeta(order=20, priority=70)),
    ],
))


# ---- One development group's members ---------------------------------------

registry.register(Report(
    key="dev_group_members_v2",
    actions_template="reports/actions/dev_group_members.html",
    actions=ra.dev_group_members,
    title="Development group members",
    description="Each member's contributions to one development group for "
                "the period — the group leader's reconciliation, on the "
                "report registry.",
    category="Funds",
    permission=rc.can_view_reports,
    default_period=rc.this_month,
    filters=[rc.dev_group_filter()],
    sections=[MetricTable(
        "dev_group_member_rows",
        lambda d, f: f"{rc.group_of(f).label} — member contributions",
        "dev_group_members", args=_group_args, requires=("group",),
        columns=[rc.text("name", "Member"), rc.text("phone", "Phone"),
                 rc.count("count", "Contributions"), rc.money("total", "Total")],
        rows=lambda d, f: [{"name": r["name"], "phone": r["phone"],
                            "count": r["count"], "total": r["total"]}
                           for r in d["rows"]],
        total=lambda d, f: {"name": "TOTAL", "total": d["total"]})],
))
