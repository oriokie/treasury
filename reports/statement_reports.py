"""Member statement, audit log and changes in net assets on the registry.

* ``member_statement_v2``     — /reports/member/<pk>/            (``member_statement``)
* ``audit_log_v2``            — /reports/audit/                  (``audit_trail``)
* ``changes_net_assets_v2``   — /reports/changes-in-net-assets/  (``changes_in_net_assets``)

Each reads the service its legacy page calls, so the figures are the same.
"""
from __future__ import annotations

from django.utils import timezone

from core.reporting import Filter, Report, registry
from core.reporting.layout import LayoutMeta
from reports import registry_common as rc
from reports.registry_common import MetricTable


# ---- Member giving statement -----------------------------------------------

registry.register(Report(
    key="member_statement_v2",
    title="Member giving statement",
    description="One member's giving for the period by fund — the same "
                "statement as the member page and the member portal.",
    category="Members",
    permission=rc.can_view_member_statements,
    default_period=rc.month_to_date,
    filters=[rc.member_filter()],
    sections=[MetricTable(
        "member_statement",
        lambda d, f: f"Giving by {d['member'].name}",
        "member_statement",
        args=lambda ctx, f: {"member": rc.member_of(f)},
        requires=("member",),
        columns=[rc.text("fund", "Fund"), rc.count("n", "Gifts"),
                 rc.money("total", "Amount")],
        rows=lambda d, f: [{"fund": r["department__name"], "n": r["n"],
                            "total": r["total"]} for r in d["by_fund"]],
        total=lambda d, f: {"fund": "TOTAL", "n": d["count"],
                            "total": d["total"]})],
))


# ---- Audit log -------------------------------------------------------------

def _audit_model_choices():
    from reports.services.audit_trail import audit_models
    return [(n, n) for n in audit_models()]


_CHANGE_TYPES = [("+", "Created"), ("~", "Changed"), ("-", "Deleted")]


def _audit_args(ctx, f):
    return {"start": ctx.start, "end": ctx.end, "model": f.get("model") or "",
            "user": f.get("user") or "", "change_type": f.get("type") or "",
            "q": f.get("q") or ""}


registry.register(Report(
    key="audit_log_v2",
    title="Audit log",
    description="Every change to transactions, expenses, members, allocation "
                "rules and envelope batches, newest first, with the record's "
                "reference and amount — the Audit Log on the report registry.",
    category="Control",
    permission=rc.can_view_audit,
    default_period=rc.all_time,
    filters=[Filter("model", "Record type", kind="choice",
                    choices=_audit_model_choices),
             Filter("user", "By (username)"),
             Filter("type", "Change", kind="choice", choices=_CHANGE_TYPES),
             Filter("q", "Search")],
    xlsx_sheets="single",
    sections=[MetricTable(
        "audit_log", lambda d, f: f"Changes ({len(d['records'])})",
        "audit_trail", args=_audit_args,
        columns=[rc.text("when", "When"), rc.text("model", "Record type"),
                 rc.Column("pk", "Record ID", fmt="id"),
                 rc.text("ref", "Reference"), rc.money("amount", "Amount"),
                 rc.text("type", "Change"), rc.text("user", "By"),
                 # the detail opens the record itself, as the old log did
                 rc.text("obj", "Detail", drilldown=True)],
        rows=lambda d, f: [{
            "when": timezone.localtime(r["when"]).strftime("%Y-%m-%d %H:%M:%S"),
            "model": r["model"], "pk": r["pk"] or "", "ref": r["ref"],
            "amount": r["amount"] if r["amount"] is not None else "",
            "type": r["type"], "user": r["user"], "obj": r["obj"],
            "_url": r["url"]} for r in d["records"]])],
))


# ---- Statement of changes in net assets ------------------------------------

def _net_asset_lines(d):
    un, al = d["un"], d["al"]
    return [
        ("Net assets, beginning", un["opening"], al["opening"], d["nbv_open"],
         d["t_open"], "subtotal"),
        ("Surplus/(deficit) from operations", un["op_surplus"], al["op_surplus"],
         0, d["t_opsurplus"], ""),
        ("Capital expenditure (property acquired)", -un["capital"], -al["capital"],
         d["cap_total"], 0, ""),
        ("Donated assets received", 0, 0, d["donated"], d["donated"], ""),
        ("Depreciation", 0, 0, -d["depr"], -d["depr"], ""),
        ("Assets disposed of (carrying value)", 0, 0, -d["disposals"],
         -d["disposals"], ""),
        ("Net inter-fund transfers", un["transfers"], al["transfers"], 0,
         d["t_transfers"], ""),
        ("Net assets, end", un["closing"], al["closing"], d["nbv_close"],
         d["t_close"], "total"),
    ]


registry.register(Report(
    key="changes_net_assets_v2",
    accounting=True,
    title="Statement of changes in net assets",
    description="How general funds, designated development funds and property "
                "moved over the period: opening, surplus, capital, donated "
                "assets, depreciation, disposals, transfers and closing.",
    category="Statements",
    permission=rc.can_view_reports,
    default_period=rc.month_to_date,
    sections=[
        MetricTable(
            "changes_net_assets", "Changes in net assets", "changes_in_net_assets",
            args=lambda ctx, f: {"start": ctx.start, "end": ctx.end},
            columns=[rc.text("line", "Line"),
                     rc.money("general", "General net assets"),
                     rc.money("designated", "Designated development funds"),
                     rc.money("property", "Invested in property"),
                     rc.money("total", "Total")],
            rows=lambda d, f: [{
                "line": line, "general": g, "designated": des, "property": pr,
                "total": t, "_level": lvl}
                for line, g, des, pr, t, lvl in _net_asset_lines(d)],
            layout=LayoutMeta(order=10)),
        MetricTable(
            "net_assets_property", "Property: net book value movement",
            "changes_in_net_assets",
            args=lambda ctx, f: {"start": ctx.start, "end": ctx.end},
            kind="keyvalue",
            rows=lambda d, f: [
                ("Opening net book value", d["prop"]["opening"]),
                ("Additions at cost", d["prop"]["additions"]),
                ("Depreciation", d["prop"]["depr_charge"]),
                ("Disposals (carrying value)", d["prop"]["disposals_out"]),
                ("Unexplained movement", d["prop"]["unexplained"]),
                ("Closing net book value", d["prop"]["closing"])],
            layout=LayoutMeta(order=20, priority=70)),
    ],
))
