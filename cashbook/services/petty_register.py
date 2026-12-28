"""Presentation of the petty cash register. Calculate balances before filtering."""
from decimal import Decimal
from urllib.parse import urlencode

from django.core.paginator import Paginator

from core.models import blocked_reasons

KINDS = {
    "topup": "Top-up",
    "bank_deposit": "Bank deposit",
    "expense": "Expense",
    "refund": "Refund",
    "advance": "Staff advance",
    "advance_topup": "Advance top-up",
    "advance_return": "Advance return",
}
FILTERS = {**KINDS, "unlinked": "Deposits awaiting a bank credit"}


def register_context(request, start, end, opening, movements):
    params = request.GET
    query = params.get("q", "").strip()[:100]
    kind = params.get("kind", "")
    if kind not in FILTERS:
        kind = ""
    term = query.casefold()
    number = term.replace(",", "")
    amount = (Decimal(number) if number.replace(".", "", 1).isdecimal()
              and len(number) <= 13 else None)
    cash_in = cash_out = selected_in = selected_out = Decimal(0)
    selected = []
    pending = 0
    for m in movements:
        cash_in += m["in"] or 0
        cash_out += m["out"] or 0
        m["balance"] = opening + cash_in - cash_out
        m["label"] = KINDS[m["kind"]]
        if m.get("unlinked"):
            pending += 1
        if kind == "unlinked":
            if not m.get("unlinked"):
                continue
        elif kind and m["kind"] != kind:
            continue
        if term:
            text = " ".join(str(m.get(k) or "") for k in ("label", "desc", "fund", "cat", "reference"))
            if term not in text.casefold() and (amount is None or amount != (m["in"] or m["out"])):
                continue
        selected.append(m)
        selected_in += m["in"] or 0
        selected_out += m["out"] or 0

    # The register runs forward, but the newest entries should be easiest to find.
    newest = selected[::-1]
    page = Paginator(newest, 50).get_page(params.get("page"))
    printing = params.get("print") == "1"
    rows = newest if printing else page.object_list
    if not printing and not params.get("export"):
        locks = blocked_reasons((r["date"] for r in rows if r.get("can_delete")),
                                check_sabbath=False)
        for row in rows:
            if row["date"] in locks:
                row["can_delete"] = False
                row["locked"] = True
    period = {"start": start.isoformat(), "end": end.isoformat()}
    filters = {k: v for k, v in {"kind": kind, "q": query}.items() if v}
    return {
        "page": page, "rows": rows, "printing": printing, "selected": selected,
        "closing": opening + cash_in - cash_out, "cash_in": cash_in, "cash_out": cash_out,
        "selected_in": selected_in, "selected_out": selected_out, "pending_count": pending,
        "q": query, "kind": kind, "kinds": FILTERS.items(), "kind_label": FILTERS.get(kind, ""),
        "filtered": bool(filters), "register_qs": urlencode({**period, **filters}),
        "period_qs": urlencode(period), "filter_qs": urlencode(filters),
    }
