"""The shapes behind the Overview's pictures: where each mark sits and how
long it is, worked out here so the templates only place them. Plain numbers
in, plain numbers out; nothing here reads a church's books."""
import datetime as dt
from decimal import Decimal

from django.utils import timezone

ZERO = Decimal("0")


def css(value):
    """A length for a style attribute, never with a local decimal mark."""
    return f"{float(value):.2f}".rstrip("0").rstrip(".")


def share(part, whole):
    return float(part) / float(whole) * 100 if whole else 0.0


def axis_top(value):
    """A round number at or above ``value`` for a chart's top line."""
    if value <= 0:
        return 0
    step = Decimal(10) ** (len(str(int(value))) - 1)
    for m in (Decimal("1"), Decimal("1.5"), 2, 3, 4, 5, 6, 8, 10):
        if step * m >= value:
            return int(step * m) or 1
    return int(step * 10)


def short(n):
    """10000 is 10K, 1500000 is 1.5M: for axes only."""
    for size, unit in ((1_000_000, "M"), (1_000, "K")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + unit
    return f"{n:g}"


def income_columns(rows, before=()):
    """A column for each month in ``rows``, with the same month a year
    earlier behind it when ``before`` (the 12 months before) has any money."""
    before = list(before)
    ghosts = len(before) == len(rows) and any(r["received"] for r in before)
    seen = [r["received"] for r in rows] + ([r["received"] for r in before] if ghosts else [])
    top = axis_top(max(seen, default=0))
    bars = []
    for i, r in enumerate(rows):
        bar = {"day": dt.date.fromisoformat(r["month"] + "-01"), "received": r["received"],
               "height": css(share(r["received"], top)), "before": None, "ghost": "0"}
        if ghosts:
            bar["before"] = before[i]["received"]
            bar["ghost"] = css(share(before[i]["received"], top))
        bars.append(bar)
    return {"bars": bars, "top": short(top), "half": short(top / 2), "any": bool(top),
            "ghosts": ghosts}


def ring(parts):
    """``parts`` ({"n": ...} each) as arcs of a circle 100 round, with a small
    gap between them. A lone part is the whole circle."""
    parts = [dict(p) for p in parts if p["n"]]
    total = sum(p["n"] for p in parts)
    gap = 1.2 if len(parts) > 1 else 0
    at = 0.0
    for p in parts:
        size = share(p["n"], total)
        p["dash"] = css(max(size - gap, 0.6))
        p["offset"] = css(0 - at)
        at += size
    return parts


#: the runway starts this many days ago and runs this many days ahead
PAST, AHEAD = 45, 90
#: how much of the width one church's label needs, in percent
LABEL = 15


def runway(rows, today, most=14):
    """Licence end dates along a line from ``PAST`` days ago to ``AHEAD`` days
    ahead. ``rows`` are dict(name, code, state, end). Marks that would write
    over each other go on separate lanes; ones past the edge are counted."""
    span = PAST + AHEAD
    start = today - dt.timedelta(days=PAST)
    inside, earlier = [], 0
    for r in sorted(rows, key=lambda r: (r["end"], r["name"])):
        days = (r["end"] - today).days
        if days < -PAST:
            earlier += 1
        elif days <= AHEAD:
            inside.append(dict(r, days=days))
    marks, lanes = [], []
    for r in inside[:most]:
        left = share(r["days"] + PAST, span)
        # written to the left of its mark at the far edge, and just before
        # today, so no label runs off the line or across today
        flip = left > 100 - LABEL or (r["days"] < 0 and LABEL <= left
                                      and left + LABEL > share(PAST, span))
        low, high = (left - LABEL, left + 1) if flip else (left - 1, left + LABEL)
        lane = next((i for i, taken in enumerate(lanes)
                     if all(high <= a or low >= b for a, b in taken)), None)
        if lane is None:
            lane = len(lanes)
            lanes.append([])
        lanes[lane].append((low, high))
        marks.append(dict(r, left=css(left), flip=flip, lane=lane))
    ticks = []
    day = start.replace(day=1)
    while day <= today + dt.timedelta(days=AHEAD):
        if day >= start:
            ticks.append({"day": day, "left": css(share((day - start).days, span))})
        day = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return {"marks": marks, "lanes": len(lanes), "ticks": ticks,
            "today": css(share(PAST, span)), "earlier": earlier,
            "more": len(inside) - len(marks), "ahead": AHEAD, "past": PAST}


def collected(invoices, today):
    """Of what was invoiced, how much is in, not due yet, and overdue."""
    billed = paid = waiting = overdue = ZERO
    for inv in invoices:
        balance = max(inv.balance, ZERO)
        due = inv.total - inv.amount_credited
        billed += due
        paid += due - balance
        if inv.is_overdue(today):
            overdue += balance
        else:
            waiting += balance
    parts = [("paid", "Paid", paid), ("waiting", "Not due yet", waiting),
             ("overdue", "Overdue", overdue)]
    return {"billed": billed, "percent": int(share(paid, billed)),
            "parts": [{"key": k, "label": label, "amount": a, "width": css(share(a, billed))}
                      for k, label, a in parts]}


#: M-Pesa is one way to pay, whichever of its two doors the money used
_MPESA = {"mpesa_c2b", "mpesa_stk"}


def ways_to_pay(rows, labels):
    """``rows`` of (method, amount, how many payments), biggest first."""
    out = {}
    for method, amount, n in rows:
        key = "mpesa" if method in _MPESA else method
        item = out.setdefault(key, {
            "key": key, "amount": ZERO, "n": 0,
            "label": "M-Pesa" if key == "mpesa" else labels.get(method, method)})
        item["amount"] += amount or ZERO
        item["n"] += n
    total = sum((i["amount"] for i in out.values()), ZERO)
    rows = sorted(out.values(), key=lambda i: -i["amount"])
    for i in rows:
        i["width"] = css(share(i["amount"], total))
        i["percent"] = round(share(i["amount"], total))
    return rows


#: no sign-in for this many days and a church is quiet
QUIET_DAYS = 14


def at_work(rows, now, most=6):
    """Churches by gifts recorded this month. ``rows`` are dict(name, code,
    gifts, last). Days are counted by the calendar, so yesterday evening is
    a day ago this morning."""
    top = max((r["gifts"] for r in rows), default=0)
    out = []
    for r in rows:
        days = ((timezone.localtime(now).date() - timezone.localtime(r["last"]).date()).days
                if r["last"] else None)
        out.append(dict(r, days=days, quiet=days is None or days >= QUIET_DAYS,
                        width=css(share(r["gifts"], top))))
    out.sort(key=lambda r: (-r["gifts"], r["name"]))
    quiet = [r for r in out if r["quiet"]]
    return {"rows": out[:most], "quiet": quiet, "more": max(0, len(out) - most)}
