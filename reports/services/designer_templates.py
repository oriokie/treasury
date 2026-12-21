"""Starter layouts for the Report Designer.

A new report can begin from one of these instead of an empty page. Each is an
ordinary definition (the same JSON the designer saves), so a starter is never
special once it is open: every section can be changed, moved or removed.
Every component named here is designer-safe and validated on load by the test
suite, so a starter can never offer something the designer would refuse.
"""
from __future__ import annotations

import copy


def _s(component, title="", width=12, **params):
    sec = {"component": component, "params": params, "layout": {"width": width}}
    if title:
        sec["title"] = title
    return sec


TEMPLATES = [
    {
        "key": "blank",
        "label": "Blank report",
        "icon": "□",
        "description": "Start from an empty page.",
        "category": "Custom",
        "sections": [],
        "filters": [],
    },
    {
        "key": "monthly_summary",
        "label": "Monthly finance summary",
        "icon": "▤",
        "description": "Headline figures with change on the prior period, "
                       "income and spending charts, and fund balances.",
        "category": "Monthly",
        "page_settings": {"default_period": "last_month"},
        "sections": [
            _s("heading", text="Finance summary: {period_start} to {period_end}"),
            _s("metric_cards", cards=[
                {"measure": "total_income", "compare": "prior"},
                {"measure": "tithe", "compare": "prior"},
                {"measure": "total_payments", "compare": "prior"},
                {"measure": "fund_closing_total"},
            ]),
            _s("data_chart", "Where income came from", 6, dataset="income_channels",
               chart_type="doughnut", label_column="channel", value_columns=["total"]),
            _s("data_chart", "Where the money went", 6, dataset="expense_categories",
               chart_type="hbar", label_column="category", value_columns=["amount"],
               limit=6),
            _s("data_table", "Fund balances", dataset="funds",
               columns=["fund", "opening", "receipts", "expenses", "transfers", "closing"],
               sort_by="closing", sort_dir="desc", show_total=True),
            _s("signature_block"),
        ],
        "filters": [],
    },
    {
        "key": "board_snapshot",
        "label": "Board snapshot",
        "icon": "◧",
        "description": "One page for the church board: key ratios, trends, "
                       "trust position and an auto-written commentary.",
        "category": "Board",
        "page_settings": {"default_period": "year"},
        "sections": [
            _s("metric_cards", cards=[
                {"measure": "total_income", "compare": "last_year"},
                {"measure": "tithe", "op": "pct", "measure_b": "total_income",
                 "label": "Tithe share of income"},
                {"measure": "operating_expense", "op": "pct", "measure_b": "total_income",
                 "label": "Spending as % of income"},
                {"measure": "trust_to_remit"},
            ]),
            _s("data_chart", "Collections and spending by month", dataset="monthly",
               chart_type="line", label_column="month",
               value_columns=["collections", "expenditure"]),
            _s("data_table", "Trust funds", 6, dataset="trust",
               columns=["fund", "collected", "remitted", "to_remit"],
               conditions=[{"column": "collected", "op": "nonzero"}]),
            _s("data_table", "Funds by type", 6, dataset="funds", group_by="fund_type",
               columns=["fund_type", "receipts", "expenses", "closing"]),
            _s("narrative", narrative_key="executive_summary"),
        ],
        "filters": [],
    },
    {
        "key": "fund_performance",
        "label": "Fund performance",
        "icon": "▥",
        "description": "Largest funds, those that moved most, and a filter "
                       "so readers can switch between trust and local funds.",
        "category": "Funds",
        "sections": [
            _s("data_chart", "Ten largest fund balances", dataset="funds",
               chart_type="bar", label_column="fund", value_columns=["closing"],
               conditions=[{"column": "fund_type", "op": "eq", "value": "@fund_type"}],
               sort_by="closing", limit=10, other=False),
            _s("data_table", "All funds", dataset="funds",
               columns=["fund", "fund_type", "opening", "receipts", "expenses", "closing", "movement"],
               conditions=[{"column": "fund_type", "op": "eq", "value": "@fund_type"}],
               sort_by="movement", sort_dir="desc"),
            _s("data_table", "Funds in deficit", dataset="funds",
               columns=["fund", "closing"],
               conditions=[{"column": "closing", "op": "lt", "value": "0"}],
               sort_by="closing", sort_dir="asc", show_total=False),
        ],
        "filters": [{"name": "fund_type", "label": "Fund type", "kind": "choice",
                     "choices": [["Trust", "Trust"], ["Local", "Local"]]}],
    },
    {
        "key": "giving_analysis",
        "label": "Giving analysis",
        "icon": "♥",
        "description": "Who gave, through which channels, and how development "
                       "groups are doing against target.",
        "category": "Giving",
        "page_settings": {"default_period": "year"},
        "sections": [
            _s("metric_cards", cards=[
                {"measure": "total_income", "compare": "last_year"},
                {"measure": "giver_count", "compare": "last_year"},
                {"measure": "giver_count", "op": "pct", "measure_b": "active_member_count",
                 "label": "Members who gave"},
            ]),
            _s("data_chart", "Giving by member group", 6, dataset="giving_groups",
               chart_type="pie", label_column="group", value_columns=["total"]),
            _s("data_chart", "Income by channel", 6, dataset="income_channels",
               chart_type="bar", label_column="channel", value_columns=["total"]),
            _s("data_table", "Development groups", dataset="dev_groups",
               columns=["group", "collected", "target", "balance", "pct"],
               sort_by="pct", sort_dir="desc"),
        ],
        "filters": [],
    },
]


def get_template(key):
    for t in TEMPLATES:
        if t["key"] == key:
            return copy.deepcopy(t)
    return None


def summaries():
    """Light listing for the template gallery (no section bodies)."""
    return [{"key": t["key"], "label": t["label"], "icon": t["icon"],
             "description": t["description"], "count": len(t["sections"])}
            for t in TEMPLATES]
