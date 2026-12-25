"""What the Plan and billing page says: the plan in a sentence, the licence's
dates along a line, what is due and what the plan includes. Plain values in,
plain values out; the view gathers them."""
import datetime as dt

from django.utils import timezone

from tenants import licensing


def day(d):
    return f"{d.day} {d:%b %Y}"


def amount(value):
    """25,000 for whole shillings, 25,000.50 otherwise."""
    return f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"


def _term_word(info):
    return "month" if info.term == "monthly" else "year"


def badge(info, state, today=None):
    """The licence's state in a few words: (words, colour)."""
    today = today or timezone.localdate()
    if state in (licensing.TRIAL, licensing.EXPIRING):
        left = (info.end - today).days
        if state == licensing.TRIAL:
            # the banner counts today as a day left, so no second count here
            return "Trial", "blue" if left > 7 else "amber"
        when = "today" if left == 0 else "tomorrow" if left == 1 else f"in {left} days"
        return f"Ends {when}", "amber"
    if state == licensing.GRACE:
        return "Grace period", "amber"
    if state in licensing.LOCKED:
        return ("Read-only" if state == licensing.READONLY else "Licence ended"), "red"
    return "Active", "green"


def summary(info, state):
    """What the church needs to know about its licence now, in a sentence or
    two under the plan's name."""
    if info.problem:
        return f"Treasury is read-only: the licence file could not be checked. {info.problem}"
    if info.end is None:
        return "There is no end date, so there is nothing to renew."
    word, end = _term_word(info), day(info.end)
    price = f"{info.currency} {amount(info.price)} a {word}. " if info.price else ""
    if state == licensing.TRIAL:
        return (f"Your trial runs until {end}. Everything you enter is kept when "
                f"you move to a paid plan.")
    if state == licensing.ACTIVE:
        return f"{price}Paid until {end}."
    if state == licensing.EXPIRING:
        # what licensing.renew does: a term runs on from the paid end date
        after = day(info.ends_on + dt.timedelta(days=1))
        if info.end != info.ends_on:
            return f"{price}Extended until {end}. The next {word} counts from {after}."
        return f"{price}The next {word} starts on {after}, so renewing early loses nothing."
    dates = info.milestones()
    if state == licensing.GRACE:
        return (f"Your licence ended on {end}. Everything works until "
                f"{day(dates['grace_ends'])}, and renewing opens the next {word}.")
    if state == licensing.READONLY:
        return (f"Your licence ended on {end}, so nothing can be added or changed. "
                f"Everything opens again as soon as it is renewed.")
    return (f"Your licence ended on {end}. Your records are safe, and everything opens "
            f"again as soon as it is renewed.")


def timeline(info, today=None):
    """The four stretches of a licence, in order: full use, grace, read-only
    and closed. Each is dict(key, label, when, note, status, filled), where
    ``status`` is done, now or next and ``filled`` how far through it is."""
    dates = info.milestones()
    if not dates or info.problem:
        return []
    today = today or timezone.localdate()
    end = dates["end"]
    if info.starts_on and info.starts_on <= end:
        start = info.starts_on
    else:
        start = end - dt.timedelta(days=30 if info.term in ("monthly", "trial") else 365)
    stretches = [
        ("full", "Trial" if info.term == "trial" else "Full use", start, end, ""),
        ("grace", "Grace period", end, dates["grace_ends"], "Everything still works."),
        ("readonly", "Read-only", max(end, dates["grace_ends"]), dates["readonly_ends"],
         "Every page, report and backup still opens."),
        ("closed", "Closed", max(end, dates["readonly_ends"]), None,
         "Your records stay safe and can be downloaded."),
    ]
    out = []
    for key, label, begin, until, note in stretches:
        if until is not None and key != "full" and until <= begin:
            continue                      # a licence with no days of this kind
        if until is not None and today > until:
            status, filled = "done", 100
        elif key == "full" or today > begin:
            status = "now"
            days = (until - begin).days if until else 0
            filled = min(100, max(3, round(100 * (today - begin).days / days))) if days else 100
        else:
            status, filled = "next", 0
        out.append({"key": key, "label": label, "note": note, "status": status,
                    "when": f"until {day(until)}" if until else f"after {day(begin)}",
                    "filled": filled})
    return out


def payable(invoices):
    """The invoices still to pay, the one due first at the front."""
    open_ = [i for i in invoices if i.balance > 0 and i.status in (i.SENT, i.PART_PAID)]
    return sorted(open_, key=lambda i: (i.due_date or i.issue_date or dt.date.max, i.pk))


def bill(inv, today=None):
    """An invoice as the church sees it: dict(inv, title, when, late, left,
    of, label, tone)."""
    today = today or timezone.localdate()
    late = inv.is_overdue(today)
    title = {inv.RENEWAL: "Renewal", inv.CHANGE: "Plan change"}.get(inv.kind, "Invoice")
    when = ""
    if inv.due_date:
        when = f"{'was due' if late else 'due'} {day(inv.due_date)}"
    label, tone = {inv.PAID: ("Paid", "green"), inv.VOID: ("Cancelled", "grey"),
                   inv.PART_PAID: ("Part paid", "amber")}.get(inv.status, ("To pay", "amber"))
    if late:
        label, tone = "Overdue", "red"
    part = inv.balance > 0 and inv.balance != inv.total
    return {"inv": inv, "title": title, "when": when, "late": late,
            "left": amount(inv.balance), "of": amount(inv.total) if part else "",
            "total": amount(inv.total), "label": label, "tone": tone}


def last_payment(invoices):
    """The latest payment with a receipt, or None."""
    paid = [p for i in invoices for p in i.payments.all() if p.receipt_number]
    return max(paid, key=lambda p: p.received_at, default=None)


def renewal_notice(info, state, days_before, today=None):
    """What to expect next while nothing is due, or "" when there is nothing
    to say about a coming invoice."""
    today = today or timezone.localdate()
    if info.end is None:
        return "You can change your plan at any time."
    if state != licensing.ACTIVE:
        return ""
    sent = info.end - dt.timedelta(days=days_before)
    if sent <= today:
        return ""
    return (f"The next invoice comes by email on {day(sent)}, {days_before} days before "
            f"your licence ends.")
