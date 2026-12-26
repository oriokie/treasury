import io
import datetime as dt
import json
import re
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import DataError, transaction as db_tx
from django.http import JsonResponse
from django.shortcuts import redirect, render, get_object_or_404
from django.urls import reverse
from django.views import View
from django.views.generic import ListView, DetailView

from core import roles
from core.permissions import (ReadAccessMixin, DataEntryRequiredMixin,
                              TreasurerRequiredMixin)
from core.models import SiteConfig, entry_blocked
from core.services.sms import send_receipt_sms
from core.utils import sabbath_week_of
from departments.models import Department
from giving.models import Transaction
from members.models import Member
from .models import Envelope, EnvelopeBatch, EnvelopeBatchRow, EnvelopeLine
from .services.posting import (PREFERRED, _amount, _expand_lines,       # noqa: F401
                               _is_building, _save_envelope, column_catalog,
                               rekey_to_subgroups, subgroups_for)


from core.utils import (sabbath_bucket, sabbath_of, last_saturday as _last_saturday,
                        saturdays_of_month as _saturdays_of_month)


def _fund_breakdown(items, rollup):
    """Per-fund totals for one Sabbath's envelopes, trust funds first then by
    size. Numbered sub-accounts ("Small Group 7", ...) roll up to their parent
    so a church running a dozen of them gets one readable line instead of
    twelve — the same rule reports.services.envelope_reports.sabbath_statement
    applies, and, exactly as there, only the DISPLAY is grouped: the ledger
    postings behind these figures still point at the precise sub-account.

    Pure Python over the caller's already-prefetched lines, so this adds no
    queries per Sabbath.
    """
    totals, objs = {}, {}
    for e in items:
        for l in e.lines.all():
            d = rollup.get(l.department_id, l.department)
            totals[d.id] = totals.get(d.id, Decimal(0)) + l.amount
            objs[d.id] = d
    funds = [{"fund": objs[fid], "amount": amt} for fid, amt in totals.items() if amt]
    funds.sort(key=lambda f: (not f["fund"].is_trust, -f["amount"], f["fund"].name))
    return funds


def _sabbath_section(sabbath, items, rollup):
    """One Sabbath's summary: totals, trust/local split, channel mix and the
    per-fund breakdown. Shared by the month overview and the single-Sabbath
    entries page so both always report the same figures."""
    total = sum((e.total for e in items), Decimal(0))
    trust = sum((l.amount for e in items for l in e.lines.all()
                 if l.department.is_trust), Decimal(0))
    cash = sum((e.total for e in items
                if e.channel == Envelope.Channel.CASH), Decimal(0))
    funds = _fund_breakdown(items, rollup)
    top = max((f["amount"] for f in funds), default=Decimal(0))
    for f in funds:
        # width for the inline bar chart, relative to the biggest fund
        f["pct"] = int(f["amount"] / top * 100) if top else 0
    return {
        "sabbath": sabbath, "items": items, "count": len(items),
        "total": total, "trust": trust, "local": total - trust,
        "cash": cash, "bank": total - cash, "funds": funds,
    }


def _parse_month(raw):
    """``(year, month)`` for a ``YYYY-MM`` string, or None if it is not one.

    Written once and shared because two views read this same parameter — the
    month overview and the "Receipt bank giving" form that posts back from it,
    whose hidden field is filled from the overview's own month_value — and the
    copy each of them carried inline had already drifted into accepting a
    month it could not then show: `int()` is perfectly happy with "2026-13",
    so the parse succeeded and the page died a few lines later inside
    dt.date(2026, 13, 1) with a 500 instead of saying the month was wrong.
    Building the 1st of the month here is the validation, not a formality.
    """
    try:
        year, month = (int(x) for x in (raw or "").split("-"))
        dt.date(year, month, 1)
    except (AttributeError, TypeError, ValueError):
        return None
    return year, month


class EnvelopeListView(ReadAccessMixin, View):
    """Month overview: one summary card per Sabbath — totals, trust/local,
    channel mix and the per-fund breakdown. The envelopes themselves live on
    their own page (EnvelopeSabbathEntriesView), one Sabbath at a time, so
    this page stays a scannable month-at-a-glance rather than a wall of
    receipts."""
    template_name = "envelopes/list.html"

    def get(self, request):
        today = dt.date.today()
        raw_month = request.GET.get("month")
        raw_date = request.GET.get("date")
        picked = _parse_month(raw_month)

        # ?date=<a single day> means "the month whose page that day's giving
        # appears on". Half a dozen redirects in this file come back here that
        # way after acting on one Sabbath's receipts — deleting an envelope,
        # bulk-reversing a Sabbath, sending its receipts — and this view used
        # to read `month` and nothing else, throwing `date` away without a
        # word. Every one of those redirects therefore landed on TODAY's
        # month: a success message about receipts, printed over a page that
        # could not possibly contain them, and no clue that the parameter had
        # been ignored. Resolved through sabbath_bucket rather than the raw
        # day's own month because that is how this page files an envelope — a
        # gift given on Sunday 28 June is counted on Saturday 4 July, so its
        # receipts are on the JULY page, not June's.
        if picked is None and raw_date:
            try:
                sab = sabbath_bucket(dt.date.fromisoformat(raw_date))
                picked = (sab.year, sab.month)
            except (TypeError, ValueError):
                picked = None

        if picked is None and (raw_month or raw_date):
            # Falling back to the current month is fine; falling back to it in
            # SILENCE is what let the ignored ?date= above survive unnoticed
            # for as long as it did. If a caller asked for a month this page
            # cannot show, the treasurer is told which month they are looking
            # at instead of quietly being shown the wrong one.
            messages.error(
                request,
                f"'{raw_month or raw_date}' is not a month this page can show "
                f"— showing {today:%B %Y}.")

        year, month = picked or (today.year, today.month)

        saturdays = _saturdays_of_month(year, month)
        # A real, separate bug found while reviewing "does any page load
        # unbounded data" (per Edwin's request): this queryset carried NO
        # date filter at all — every envelope ever recorded was fetched and
        # then discarded in Python for every visit to this page, regardless
        # of which month was actually being viewed. sabbath_of() rolls a
        # Sun-Fri date FORWARD to its Saturday, so an envelope dated the
        # Sunday before this month's first Saturday can still belong to it —
        # the safe lower bound is 6 days before that first Saturday, not the
        # 1st of the calendar month.
        range_start = saturdays[0] - dt.timedelta(days=6) if saturdays else dt.date(year, month, 1)
        range_end = saturdays[-1] if saturdays else dt.date(year, month, 1)
        envs = (Envelope.objects.filter(date__gte=range_start, date__lte=range_end)
                .select_related("member")
                .prefetch_related("lines__department"))
        groups = {s: [] for s in saturdays}
        for e in envs:
            b = sabbath_bucket(e.date)
            if b in groups:
                groups[b].append(e)

        from departments.models import numbered_subgroup_parent_map
        rollup = numbered_subgroup_parent_map()
        sections = [_sabbath_section(s, sorted(groups[s], key=lambda e: e.receipt_no),
                                     rollup)
                    for s in saturdays]

        from core.models import SabbathClose, period_locked
        closed_map = {c.sabbath: c for c in SabbathClose.objects.filter(
            sabbath__in=[s["sabbath"] for s in sections])}
        for s in sections:
            s["closed"] = closed_map.get(s["sabbath"])

        first = dt.date(year, month, 1)
        prev = (first - dt.timedelta(days=1)).replace(day=1)
        nxt = (first + dt.timedelta(days=32)).replace(day=1)
        month_total = sum((s["total"] for s in sections), Decimal(0))
        month_trust = sum((s["trust"] for s in sections), Decimal(0))
        # The month's own fund breakdown, folded up from the per-Sabbath ones
        # already computed above rather than re-walking every line.
        month_funds = {}
        for s in sections:
            for f in s["funds"]:
                cur = month_funds.setdefault(
                    f["fund"].id, {"fund": f["fund"], "amount": Decimal(0)})
                cur["amount"] += f["amount"]
        month_funds = sorted(month_funds.values(),
                             key=lambda f: (not f["fund"].is_trust, -f["amount"],
                                            f["fund"].name))
        top = max((f["amount"] for f in month_funds), default=Decimal(0))
        for f in month_funds:
            f["pct"] = int(f["amount"] / top * 100) if top else 0
        return render(request, self.template_name, {
            "sections": sections,
            "month_label": first.strftime("%B %Y"),
            "month_value": f"{year}-{month:02d}",
            "prev_month": f"{prev.year}-{prev.month:02d}",
            "next_month": f"{nxt.year}-{nxt.month:02d}",
            "grand_total": month_total,
            "month_trust": month_trust,
            "month_local": month_total - month_trust,
            "month_funds": month_funds,
            "envelope_count": sum(s["count"] for s in sections),
            "active_sabbaths": sum(1 for s in sections if s["count"]),
            "month_locked": period_locked(first),
            "sms_enabled": SiteConfig.get().sms_active,
            "whatsapp_enabled": SiteConfig.get().whatsapp_active,
        })


class EnvelopeSabbathEntriesView(ReadAccessMixin, View):
    """Every envelope recorded for ONE Sabbath, with the full set of per-receipt
    actions (print, ETR, SMS/WhatsApp, edit, delete, move) and the Sabbath's own
    summary above them. Split out of the month overview, which now carries only
    the summaries — a busy Sabbath is a long table and it belongs on a page that
    can give it room."""
    template_name = "envelopes/sabbath_entries.html"

    def get(self, request, date):
        try:
            sabbath = dt.date.fromisoformat(date)
        except ValueError:
            messages.error(request, "That is not a valid Sabbath date.")
            return redirect("envelope_list")

        lo = sabbath - dt.timedelta(days=6)
        envs = (Envelope.objects.filter(date__gte=lo, date__lte=sabbath)
                .select_related("member", "bank_transaction")
                # `is_voided` walks linked_transactions to decide whether to
                # strike a receipt through, which reads each line's transaction.
                # Without this the table paid a query per line that had posted.
                .prefetch_related("lines__department", "lines__transaction"))
        items = sorted((e for e in envs if sabbath_bucket(e.date) == sabbath),
                       key=lambda e: e.receipt_no)

        from departments.models import numbered_subgroup_parent_map
        from core.models import SabbathClose, period_locked
        section = _sabbath_section(sabbath, items, numbered_subgroup_parent_map())
        section["closed"] = SabbathClose.objects.filter(sabbath=sabbath).first()

        cfg = SiteConfig.get()
        month_sats = _saturdays_of_month(sabbath.year, sabbath.month)
        return render(request, self.template_name, {
            "sec": section,
            "sabbath": sabbath,
            "month_value": f"{sabbath.year}-{sabbath.month:02d}",
            # Per-row dropdown stays month-scoped (compact); the bulk bar uses
            # the wider nearby set so a cross-month correction is one click.
            "all_saturdays": month_sats,
            "move_targets": _nearby_saturdays(sabbath),
            "prev_sabbath": sabbath - dt.timedelta(days=7),
            "next_sabbath": sabbath + dt.timedelta(days=7),
            "voided_count": sum(1 for e in items if e.is_voided),
            "entry_blocked": entry_blocked(sabbath),
            "month_locked": period_locked(sabbath),
            "sms_enabled": cfg.sms_active,
            "whatsapp_enabled": cfg.whatsapp_active,
            "sms_include_breakdown": bool(cfg.sms_include_breakdown),
        })


def _locked_links(envelopes):
    """Bank receipts can fall in January for transactions dated December."""
    from core.models import blocked_reasons
    ids = [e.pk for e in envelopes]
    pairs = list(Envelope.objects.filter(pk__in=ids, bank_transaction__isnull=False)
                 .values_list("pk", "bank_transaction__date"))
    pairs.extend(Envelope.objects.filter(pk__in=ids, lines__transaction__isnull=False)
                 .values_list("pk", "lines__transaction__date"))
    blocked = blocked_reasons([date for _, date in pairs], check_sabbath=False)
    return {pk: blocked[date] for pk, date in pairs if date in blocked}


def _move_envelope_to_sabbath(env, new_date):
    """Move one envelope (and its linked cash transactions / ledger posts) to
    ``new_date``. Shared by the single-row and bulk reassign views so a bulk
    correction cannot drift from the per-receipt path."""
    env.date = new_date
    env.sabbath_week = sabbath_week_of(new_date)
    env.save(update_fields=["date", "sabbath_week"])
    # keep any linked cash transactions in step
    # Moving the receipt must never re-date a real bank statement line.
    linked = list(Transaction.objects.filter(
        envelope_lines__envelope=env, channel=Transaction.Channel.ENVELOPE))
    Transaction.objects.filter(pk__in=[t.pk for t in linked]).update(
        date=new_date, sabbath_week=env.sabbath_week)
    # bulk .update() bypasses the post_save signal that posts to the general
    # ledger, so without this the ledger would keep showing these receipts
    # under the old date after the correction — re-post each one so its
    # journal entry moves to the corrected date too.
    try:
        from ledger.services import posting
        if posting.chart_ready():
            for t in linked:
                t.date = new_date
                posting.post_transaction(t)
    except Exception:  # noqa: BLE001 — the envelope move itself must still succeed
        from core.utils import log_exception as _lx; _lx("envelope date move: ledger repost")


def _parse_receipt_nos(raw):
    """Split a pasted block of receipt numbers on commas, whitespace or newlines."""
    return [p for p in re.split(r"[\s,;]+", (raw or "").strip()) if p]


def _nearby_saturdays(sabbath):
    """Saturdays of this month plus the previous and next month — enough
    range for the usual correction of a receipt that landed on the wrong week,
    including across a month boundary."""
    y, m = sabbath.year, sabbath.month
    seen, out = set(), []
    for dm in (-1, 0, 1):
        mm = m + dm
        yy = y
        if mm < 1:
            mm, yy = 12, y - 1
        elif mm > 12:
            mm, yy = 1, y + 1
        for s in _saturdays_of_month(yy, mm):
            if s not in seen:
                seen.add(s)
                out.append(s)
    out.sort()
    return out


def _safe_next_url(raw, fallback):
    """Only allow same-origin relative redirects (leading ``/``, not ``//``)."""
    if raw and raw.startswith("/") and not raw.startswith("//"):
        return raw
    return fallback


class EnvelopeReassignView(DataEntryRequiredMixin, View):
    """Move an envelope to a different Sabbath."""

    def post(self, request, pk):
        env = get_object_or_404(Envelope, pk=pk)
        try:
            new_date = dt.date.fromisoformat(request.POST.get("sabbath"))
        except (TypeError, ValueError):
            messages.error(request, "Pick a valid Sabbath date.")
            return redirect("envelope_list")
        linked_lock = _locked_links([env]).get(env.pk)
        for when in (env.date, new_date):
            why = linked_lock or entry_blocked(when)
            if why:
                messages.error(request, f"Receipt {env.receipt_no} was not moved — {why}")
                return redirect(_safe_next_url(
                    request.POST.get("next"),
                    reverse("envelope_sabbath_entries", args=[env.date.isoformat()])))
        _move_envelope_to_sabbath(env, new_date)
        messages.success(request, f"Moved receipt {env.receipt_no} to {new_date:%d %b %Y}.")
        fallback = reverse("envelope_sabbath_entries", args=[new_date.isoformat()])
        return redirect(_safe_next_url(request.POST.get("next"), fallback))


class EnvelopeBulkReassignView(DataEntryRequiredMixin, View):
    """Move many envelopes to another Sabbath — either by checkbox selection
    on the Sabbath entries page, or by pasting a list of receipt numbers."""
    template_name = "envelopes/move_receipts.html"

    def get(self, request):
        from_raw = request.GET.get("from") or ""
        try:
            from_sabbath = dt.date.fromisoformat(from_raw) if from_raw else None
        except ValueError:
            from_sabbath = None
        anchor = from_sabbath or _last_saturday()
        return render(request, self.template_name, {
            "from_sabbath": from_sabbath,
            "from_value": from_sabbath.isoformat() if from_sabbath else "",
            "target_options": _nearby_saturdays(anchor),
            "receipts_raw": "",
        })

    def post(self, request):
        try:
            new_date = dt.date.fromisoformat(request.POST.get("sabbath") or "")
        except (TypeError, ValueError):
            messages.error(request, "Pick a valid Sabbath date.")
            return self._back(request)

        ids = [int(x) for x in request.POST.getlist("ids") if str(x).isdigit()]
        receipt_nos = _parse_receipt_nos(request.POST.get("receipts") or "")

        envs = []
        missing = []
        if ids:
            found = {e.pk: e for e in Envelope.objects.filter(pk__in=ids)}
            for pk in ids:
                if pk in found:
                    envs.append(found[pk])
                else:
                    missing.append(str(pk))
        elif receipt_nos:
            # Case-insensitive match so a pasted list from Excel still hits
            # receipts stored in a different case.
            from django.db.models.functions import Upper
            wanted = list(dict.fromkeys(n.upper() for n in receipt_nos))
            found_by_no = {
                e.receipt_no.upper(): e
                for e in (Envelope.objects.annotate(_ru=Upper("receipt_no"))
                          .filter(_ru__in=wanted))
            }
            for no in receipt_nos:
                env = found_by_no.get(no.upper())
                if env:
                    envs.append(env)
                else:
                    missing.append(no)
        else:
            messages.error(request, "Select receipts or paste receipt numbers to move.")
            return self._back(request)

        # De-dupe while preserving order (a paste can list the same number twice).
        seen, unique = set(), []
        for e in envs:
            if e.pk not in seen:
                seen.add(e.pk)
                unique.append(e)
        envs = unique

        from core.models import blocked_reasons
        blocked = blocked_reasons([new_date] + [e.date for e in envs])
        if new_date in blocked:
            messages.error(request, f"Nothing was moved — {blocked[new_date]}")
            return self._back(request)
        already = [e for e in envs if e.date == new_date]
        locked = _locked_links(envs)
        frozen, to_move = [], []
        for env in envs:
            if env.date != new_date:
                (frozen if env.date in blocked or env.pk in locked else to_move).append(env)
        if frozen:
            messages.warning(
                request,
                f"{len(frozen)} receipt{'s' if len(frozen) != 1 else ''} left in place "
                f"because their period is locked or their Sabbath is closed: "
                f"{', '.join(e.receipt_no for e in frozen[:8])}"
                f"{'…' if len(frozen) > 8 else ''}.")
        for env in to_move:
            _move_envelope_to_sabbath(env, new_date)

        if to_move:
            messages.success(
                request,
                f"Moved {len(to_move)} receipt{'s' if len(to_move) != 1 else ''} "
                f"to {new_date:%d %b %Y}.")
        if already and not to_move:
            messages.info(request, "Those receipts are already on that Sabbath.")
        elif already:
            messages.info(
                request,
                f"{len(already)} receipt{'s' if len(already) != 1 else ''} "
                f"already on {new_date:%d %b %Y} — left alone.")
        if missing:
            sample = ", ".join(missing[:8])
            extra = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
            messages.warning(request, f"Not found: {sample}{extra}.")

        fallback = reverse("envelope_sabbath_entries", args=[new_date.isoformat()])
        return redirect(_safe_next_url(request.POST.get("next"), fallback))

    def _back(self, request):
        """Return to the referring Sabbath page when we know it, else the
        paste form. Used when the POST cannot proceed (bad date / nothing
        selected) so the treasurer is not dumped on the month overview."""
        from_raw = (request.POST.get("from") or request.GET.get("from") or "")
        try:
            dt.date.fromisoformat(from_raw)
        except ValueError:
            return redirect("envelope_bulk_reassign")
        # The paste form always posts a ``receipts`` field; the checkbox form
        # on the Sabbath page never does. Use that to decide where to land.
        if "receipts" in request.POST:
            return redirect(f"{reverse('envelope_bulk_reassign')}?from={from_raw}")
        return redirect("envelope_sabbath_entries", date=from_raw)


_RENUMBER_MAX = 500


def _parse_renumber_pairs(raw):
    """Parse pasted ``old new`` lines. Accepts a tab, comma, semicolon, ``=``,
    ``->``, ``=>`` or plain whitespace between the two numbers. Returns
    (pairs, bad_lines)."""
    pairs, bad = [], []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p for p in re.split(r"\s*(?:->|=>|→|=|,|;|\t)\s*|\s+", line) if p]
        if len(parts) == 2:
            pairs.append((parts[0], parts[1]))
        else:
            bad.append(line)
    return pairs, bad


def _renumber_replace(old, find, repl, where):
    if where == "start":
        return repl + old[len(find):] if old.startswith(find) else old
    if where == "end":
        return old[:len(old) - len(find)] + repl if old.endswith(find) else old
    return old.replace(find, repl)


class EnvelopeRenumberView(DataEntryRequiredMixin, View):
    """Correct receipt (serial) numbers on many posted envelopes at once.

    A serial typo usually hits a run of receipts (20601 typed for 26601 and
    so on down the page), and fixing them one Edit form at a time is slow and
    easy to get wrong. Two ways in, both with a preview before anything is
    written:

    * Find & replace on the receipt numbers of the ticked rows (or the whole
      Sabbath) — e.g. replace ``206`` with ``266`` at the start.
    * Paste explicit ``old new`` pairs.

    The whole batch is all-or-nothing: if any new number would collide with a
    receipt that is not itself being renumbered, with another new number, or
    with a number claimed by an open entry batch — or any receipt sits in a
    locked period — nothing is changed. Swaps and shifts (A→B while B→C) work.
    """
    template_name = "envelopes/renumber.html"

    def get(self, request):
        return self._form(request, {"from": request.GET.get("from") or ""})

    def post(self, request):
        data = request.POST
        stage = data.get("stage") or "form"
        if stage == "form":
            return self._form(request, data)
        plan, errors = self._build_plan(data)
        if errors:
            for e in errors:
                messages.error(request, e)
            return self._form(request, data)
        if stage == "apply" and plan and not any(p["problem"] for p in plan):
            return self._apply(request, plan, data)
        return self._form(request, data, plan=plan)

    def _form(self, request, data, plan=None):
        sabbath_raw = (data.get("from") or "")
        try:
            sabbath = dt.date.fromisoformat(sabbath_raw) if sabbath_raw else None
        except ValueError:
            sabbath = None
        ids = [x for x in data.getlist("ids") if str(x).isdigit()] if hasattr(data, "getlist") else []
        ok = [p for p in (plan or []) if not p["problem"]]
        return render(request, self.template_name, {
            "from_sabbath": sabbath,
            "from_value": sabbath.isoformat() if sabbath else "",
            "ids": ids,
            "scope_count": len(ids),
            "mode": data.get("mode") or "replace",
            "find": data.get("find") or "",
            "replace": data.get("replace") or "",
            "where": data.get("where") or "anywhere",
            "pairs": data.get("pairs") or "",
            "plan": plan,
            "ok_count": len(ok),
            "problem_count": len(plan or []) - len(ok),
        })

    def _scope(self, data):
        """Envelopes the replace mode operates on: the ticked rows, else the
        whole Sabbath the treasurer came from."""
        ids = [int(x) for x in data.getlist("ids") if str(x).isdigit()]
        if ids:
            return list(Envelope.objects.filter(pk__in=ids)), None
        try:
            sabbath = dt.date.fromisoformat(data.get("from") or "")
        except ValueError:
            return [], "Open this from a Sabbath page (or tick the receipts to correct) so the scope is clear."
        lo = sabbath - dt.timedelta(days=6)
        envs = Envelope.objects.filter(date__gte=lo, date__lte=sabbath)
        return [e for e in envs if sabbath_bucket(e.date) == sabbath], None

    def _build_plan(self, data):
        """Returns (plan, errors). Each plan row: env, old, new, problem."""
        from django.db.models.functions import Upper
        mode = data.get("mode") or "replace"
        rows = []   # (env, new)
        extra = []  # plan rows that can never apply (unknown receipt, ...)
        if mode == "map":
            pairs, bad = _parse_renumber_pairs(data.get("pairs"))
            if bad:
                return [], [f"Could not read {len(bad)} line(s) — use “old new” on each line "
                            f"(first: “{bad[0]}”)."]
            if not pairs:
                return [], ["Paste at least one “old new” pair."]
            if len(pairs) > _RENUMBER_MAX:
                return [], [f"At most {_RENUMBER_MAX} receipts can be renumbered at once."]
            found = {e.receipt_no.upper(): e for e in
                     Envelope.objects.annotate(_ru=Upper("receipt_no"))
                     .filter(_ru__in=list({o.upper() for o, _ in pairs}))}
            seen_old = set()
            for old, new in pairs:
                env = found.get(old.upper())
                if env is None:
                    extra.append({"env": None, "old": old, "new": new,
                                  "problem": "No envelope has this receipt number."})
                elif env.pk in seen_old:
                    extra.append({"env": env, "old": env.receipt_no, "new": new,
                                  "problem": "Listed more than once."})
                else:
                    seen_old.add(env.pk)
                    rows.append((env, new.strip()))
        else:
            find = (data.get("find") or "").strip()
            repl = (data.get("replace") or "").strip()
            where = data.get("where") or "anywhere"
            if not find:
                return [], ["Enter the text to find in the receipt numbers."]
            envs, err = self._scope(data)
            if err:
                return [], [err]
            envs = sorted(envs, key=lambda e: e.receipt_no)
            if len(envs) > _RENUMBER_MAX * 4:
                return [], ["That is too many receipts at once — narrow the selection."]
            for env in envs:
                new = _renumber_replace(env.receipt_no, find, repl, where)
                if new != env.receipt_no:
                    rows.append((env, new))
            if not rows:
                return [], [f"None of the receipts contain “{find}”"
                            + (" at the start" if where == "start" else
                               " at the end" if where == "end" else "") + "."]
        if len(rows) > _RENUMBER_MAX:
            return [], [f"At most {_RENUMBER_MAX} receipts can be renumbered at once."]

        old_set = {e.pk for e, _ in rows}
        new_counts = {}
        for _, new in rows:
            new_counts[new.upper()] = new_counts.get(new.upper(), 0) + 1
        new_keys = list(new_counts)
        taken = {n.upper(): pk for pk, n in
                 Envelope.objects.annotate(_ru=Upper("receipt_no"))
                 .filter(_ru__in=new_keys).values_list("pk", "receipt_no")}
        claimed = {n.upper() for n in
                   EnvelopeBatchRow.objects.filter(receipt_no__in=list({n for _, n in rows}))
                   .exclude(batch__status__in=[EnvelopeBatch.Status.POSTED,
                                               EnvelopeBatch.Status.REJECTED])
                   .values_list("receipt_no", flat=True)}
        plan = []
        for env, new in rows:
            problem = ""
            if not new:
                problem = "The new receipt number is empty."
            elif len(new) > 20:
                problem = "Receipt numbers are at most 20 characters."
            elif new_counts[new.upper()] > 1:
                problem = "Two receipts would get this same number."
            elif taken.get(new.upper()) not in (None, *old_set):
                problem = "Already used by another envelope."
            elif new.upper() in claimed:
                problem = "Already claimed by an open entry batch."
            else:
                why = entry_blocked(env.date)
                if why:
                    problem = why
            plan.append({"env": env, "old": env.receipt_no, "new": new, "problem": problem})
        return plan + extra, []

    def _apply(self, request, plan, data):
        ids = [p["env"].pk for p in plan]
        with db_tx.atomic():
            envs = {e.pk: e for e in Envelope.objects.select_for_update().filter(pk__in=ids)}
            old_set = {envs[i].receipt_no.upper() for i in ids if i in envs}
            # A shift or swap (A→B while B→C) would trip the unique constraint
            # row by row, so park the affected rows on a temporary number first.
            overlap = any(p["new"].upper() in old_set for p in plan)
            if overlap:
                for pk in ids:
                    Envelope.objects.filter(pk=pk).update(receipt_no=f"~{pk}")
            for p in plan:
                env = envs.get(p["env"].pk)
                if env is None:
                    continue
                env.receipt_no = p["new"]
                env.save(update_fields=["receipt_no"])
        messages.success(
            request, f"Renumbered {len(plan)} receipt{'s' if len(plan) != 1 else ''}.")
        fallback = reverse("envelope_list")
        try:
            sab = dt.date.fromisoformat(data.get("from") or "")
            fallback = reverse("envelope_sabbath_entries", args=[sab.isoformat()])
        except ValueError:
            pass
        return redirect(_safe_next_url(data.get("next"), fallback))


class EnvelopeDetailView(ReadAccessMixin, DetailView):
    model = Envelope
    template_name = "envelopes/detail.html"
    context_object_name = "envelope"


# ---- Column catalogue for the ledger / template / import, and the canonical
# envelope-posting logic (_amount, _expand_lines, _save_envelope, PREFERRED,
# _is_building) now live in envelopes/services/posting.py — imported above so
# every existing call site in this module keeps working unchanged. See that
# module's docstring for why (identical accounting logic reused, verbatim, by
# both the ledger form and the maker-checker batch poster).


class EnvelopeLedgerCreate(DataEntryRequiredMixin, View):
    """High-volume keyboard-driven envelope entry. Every keystroke auto-saves
    into a DRAFT EnvelopeBatch (see the autosave/submit views below) — nothing
    reaches the ledger until that batch is submitted, approved, and posted.
    The GET here only decides which draft to resume: an explicit batch id
    (its own creator, or ANY treasurer/assistant — e.g. via "Continue
    editing" from the review queue, so a colleague can free up a receipt
    number locked inside someone else's draft) takes priority; failing that,
    the caller's own most recently touched editable (DRAFT/RETURNED) batch
    for the chosen Sabbath; or a blank sheet (a batch is created on first
    autosave, not on page load, so idly opening this page never litters the
    Review Queue with empties).
    """
    right = "count_envelopes"
    template_name = "envelopes/ledger.html"

    def get(self, request, pk=None):
        from departments.models import DevelopmentGroup
        sab_raw = request.GET.get("date") or _last_saturday().isoformat()
        try:
            sab = dt.date.fromisoformat(sab_raw)
        except ValueError:
            sab = _last_saturday()
            sab_raw = sab.isoformat()

        batch = None
        batch_id = pk or request.GET.get("batch")
        if batch_id:
            # No created_by filter here: this view is already restricted to
            # data-entry roles (Treasurer/Assistant) by DataEntryRequiredMixin,
            # and any of them may continue a colleague's draft by its explicit
            # id (e.g. "Continue editing" from the review queue) — see the
            # class docstring. The IMPLICIT resume-by-date lookup below stays
            # scoped to the caller's own drafts.
            batch = EnvelopeBatch.objects.filter(
                pk=batch_id,
                status__in=EnvelopeBatch.EDITABLE_STATUSES).first()
            if batch is None and pk:
                # the /ledger/<pk>/ link (e.g. "Continue editing" from the
                # batch detail page) went stale — someone already submitted
                # it, or it's not this user's batch. Don't silently fall
                # through to a blank sheet; say so and send them somewhere
                # useful.
                messages.info(request, "That draft is no longer editable — "
                                       "it may already have been submitted.")
                return redirect("envelope_batch_list")
            if batch is not None:
                sab = batch.sabbath_date
                sab_raw = sab.isoformat()
        if batch is None:
            batch = (EnvelopeBatch.objects.filter(
                        created_by=request.user, sabbath_date=sab,
                        source=EnvelopeBatch.Source.MANUAL,
                        status__in=EnvelopeBatch.EDITABLE_STATUSES)
                     .order_by("-updated_at").first())

        rows_json = []
        if batch is not None:
            for r in batch.rows.order_by("line_no", "id"):
                rows_json.append({
                    "line_no": r.line_no, "receipt_no": r.receipt_no,
                    "receipt_no_overridden": r.receipt_no_overridden,
                    "contributor_name": r.contributor_name,
                    "member_id": r.member_id, "phone": r.phone,
                    "channel": r.channel, "dev_group_id": r.dev_group_id,
                    "dev_group_number": r.dev_group_hint,
                    "manual_total": (str(r.manual_total)
                                    if r.manual_total is not None else ""),
                    "amounts": r.amounts, "error": r.error,
                    "error_detail": r.error_detail,
                })

        from core.rights import display_phone
        # Active members embedded once for the ledger's client-side name
        # typeahead — avoids a debounced round-trip on every keystroke.
        members_json = [
            {"id": m.id, "name": m.name,
             "phone": display_phone(request.user, m.phone or "")}
            for m in (Member.objects.filter(active=True)
                      .order_by("name").only("id", "name", "phone"))
        ]
        return render(request, self.template_name, {
            "columns": column_catalog(),
            "default_date": sab_raw,
            "dev_groups": DevelopmentGroup.objects.filter(active=True).order_by("number"),
            "members_json": json.dumps(members_json),
            "batch": batch,
            "batch_rows_json": json.dumps(rows_json),
            "return_reason": batch.return_reason if batch and batch.status ==
                EnvelopeBatch.Status.RETURNED else "",
        })


DRAFT_TOKENS_KEY = "envelope_draft_tokens"


class EnvelopeBatchAutosaveView(DataEntryRequiredMixin, View):
    """The endpoint behind "auto-saved Draft batches": called on a debounce
    timer, on blur, and via ``navigator.sendBeacon`` when the tab is closing,
    so work in progress survives a refresh, a crash, or a dropped connection.
    Creates a batch on the FIRST call for a sheet (not on page load — see
    EnvelopeLedgerCreate.get), replaces its rows, and returns the freshly
    revalidated row states so the grid can show red/blocked rows immediately,
    without a second round trip."""
    right = "count_envelopes"

    def post(self, request):
        # Two request shapes reach this endpoint: a normal fetch() call sends
        # a JSON body with the CSRF token in the X-CSRFToken header; the
        # unload-safety-net call uses navigator.sendBeacon, which can only
        # POST form-encoded data (no custom headers) — Django's CSRF check
        # reads csrfmiddlewaretoken from request.POST for exactly that case,
        # so the beacon carries the same JSON payload inside one form field.
        if request.content_type == "application/json":
            try:
                payload = json.loads(request.body.decode("utf-8") or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return JsonResponse({"ok": False, "error": "Invalid JSON."}, status=400)
        else:
            try:
                payload = json.loads(request.POST.get("payload") or "{}")
            except json.JSONDecodeError:
                return JsonResponse({"ok": False, "error": "Invalid JSON."}, status=400)
        try:
            sab = dt.date.fromisoformat(payload.get("date") or "")
        except ValueError:
            return JsonResponse({"ok": False, "error": "Invalid date."}, status=400)
        why = entry_blocked(sab)
        if why:
            return JsonResponse({"ok": False, "error": why}, status=409)

        rows_payload = payload.get("rows") or []
        if not isinstance(rows_payload, list):
            rows_payload = []

        from .services import batches as bsvc
        # Each ledger page sends a random token with every save. The first
        # save that creates a batch records token -> batch id in the
        # session, so a later save that still has no id (the beacon a page
        # sends as it closes while its first save is in flight) lands in
        # that same batch instead of creating a hidden duplicate. Keyed per
        # page, so two sheets for one date stay two sheets.
        batch_id = payload.get("batch_id")
        token = str(payload.get("client_token") or "")[:64]
        token_map = request.session.get(DRAFT_TOKENS_KEY) or {}
        if not batch_id and token:
            batch_id = token_map.get(token)
        batch, created = bsvc.get_or_create_draft(request.user, batch_id, sab)
        if token and token_map.get(token) != batch.id:
            token_map = {k: v for k, v in token_map.items() if k != token}
            token_map[token] = batch.id
            # keep the session small: only the most recent pages matter
            request.session[DRAFT_TOKENS_KEY] = dict(list(token_map.items())[-20:])
            request.session.save()
        try:
            bsvc.autosave_rows(batch, rows_payload)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": " ".join(exc.messages)}, status=409)
        except DataError:
            # Backstop for a money column MySQL still rejects. A 500 here is
            # what Submit for review surfaces, because the button saves first.
            return JsonResponse({
                "ok": False,
                "error": "One of the amounts is too large to save "
                         "(maximum 9,999,999,999.99).",
            }, status=400)
        batch.refresh_from_db()

        errors = {r.line_no: {"code": r.error, "detail": r.error_detail}
                 for r in batch.rows.all() if r.error}
        return JsonResponse({
            "ok": True, "batch_id": batch.id, "batch_created": created,
            "status": batch.status, "saved_at": batch.updated_at.isoformat(),
            "errors": errors,
        })


class EnvelopeBatchSubmitView(DataEntryRequiredMixin, View):
    """Draft/Returned -> Review. Any treasurer or assistant may submit any
    editable batch, not only its own creator — so a colleague can move a
    draft along (e.g. one holding a receipt number someone needs freed up)
    even if the person who started it is unavailable. Validation is re-run
    server-side (never trust the client alone — the grid already blocks the
    button, but this is the authoritative gate)."""
    right = "count_envelopes"

    def post(self, request, pk):
        batch = get_object_or_404(EnvelopeBatch, pk=pk)
        if not batch.is_editable:
            messages.error(request, "This batch is no longer editable.")
            return redirect("envelope_batch_detail", pk=batch.pk)
        why = entry_blocked(batch.sabbath_date)
        if why:
            messages.error(request, why)
            return redirect("envelope_ledger_edit", pk=batch.pk)

        from .services import batches as bsvc
        problems = bsvc.submit_batch(batch, request.user)
        if problems:
            for p in problems[:8]:
                messages.error(request, p)
            return redirect("envelope_ledger_edit", pk=batch.pk)
        messages.success(request, f"Batch #{batch.pk} submitted for review "
                                  f"({batch.row_count} entr{'y' if batch.row_count == 1 else 'ies'}).")
        return redirect("envelope_batch_detail", pk=batch.pk)


class EnvelopeBatchDeleteDraftView(DataEntryRequiredMixin, View):
    """Discard a draft that's no longer wanted (e.g. started by mistake, or
    stuck holding a receipt number someone else needs). Any treasurer or
    assistant may delete any draft, not only its own creator; only while
    still editable — once submitted, a batch is only removable from the
    pipeline via Reject (an auditable decision)."""
    right = "count_envelopes"

    def post(self, request, pk):
        batch = get_object_or_404(EnvelopeBatch, pk=pk)
        if not batch.is_editable:
            messages.error(request, "This batch can't be deleted.")
            return redirect("envelope_batch_list")
        batch.delete()
        messages.success(request, "Draft discarded.")
        return redirect("envelope_batch_list")


class EnvelopeBatchListView(ReadAccessMixin, View):
    """The Review Queue: every batch not yet posted (plus a recent-posted tail
    for context), newest-touched first. Action buttons render per row/detail
    page according to the viewer's role and the batch's status."""
    template_name = "envelopes/batch_list.html"

    def get(self, request):
        status_f = request.GET.get("status", "")
        qs = EnvelopeBatch.objects.select_related(
            "created_by", "submitted_by", "reviewed_by", "posted_by")
        if status_f:
            qs = qs.filter(status=status_f)
        else:
            qs = qs.exclude(status=EnvelopeBatch.Status.POSTED)
        batches = list(qs.order_by("-updated_at")[:200])
        # annotate row counts + totals without N+1 (small N, one aggregate query)
        from django.db.models import Count, Sum
        agg = {a["batch"]: a for a in EnvelopeBatchRow.objects.filter(
                    batch__in=batches)
               .values("batch").annotate(n=Count("id"), total=Sum("computed_total"))}
        for b in batches:
            a = agg.get(b.id, {})
            b.row_count_ = a.get("n", 0)
            b.total_ = a.get("total") or Decimal(0)
        return render(request, self.template_name, {
            "batches": batches, "status_filter": status_f,
            "statuses": EnvelopeBatch.Status.choices,
            "can_review": roles.can_approve(request.user),
            "can_manage_batches": roles.can_enter_data(request.user),
            "bulk_candidates": any(b.status in (EnvelopeBatch.Status.REVIEW,
                                                EnvelopeBatch.Status.APPROVED)
                                   for b in batches),
        })


class EnvelopeBatchDetailView(ReadAccessMixin, View):
    """Review/approve/return/reject/post screen for one batch."""
    template_name = "envelopes/batch_detail.html"

    def get(self, request, pk):
        batch = get_object_or_404(
            EnvelopeBatch.objects.select_related(
                "created_by", "submitted_by", "reviewed_by", "posted_by"), pk=pk)
        from .services import batches as bsvc
        if batch.status in (EnvelopeBatch.Status.REVIEW, EnvelopeBatch.Status.APPROVED):
            bsvc.revalidate_batch_rows(batch)   # the world may have moved on
        rows = list(batch.rows.select_related("member", "dev_group")
                   .order_by("line_no", "id"))
        funds = {d.id: d for d in Department.objects.filter()}
        for r in rows:
            r.fund_breakdown = []
            for key, raw in (r.amounts or {}).items():
                amt = _amount(raw)
                if not amt:
                    continue
                if str(key).startswith("split:"):
                    from giving.models import SplitFund
                    sf = SplitFund.objects.filter(
                        pk=int(str(key).split(":", 1)[1])).first()
                    label = f"{sf.name} (split)" if sf else key
                else:
                    dept = funds.get(int(key)) if str(key).isdigit() else None
                    label = dept.name if dept else key
                r.fund_breakdown.append((label, amt))
        return render(request, self.template_name, {
            "batch": batch, "rows": rows,
            "can_edit": (roles.can_enter_data(request.user) and batch.is_editable),
            "can_submit": (roles.can_enter_data(request.user) and batch.is_editable),
            "can_review": roles.can_approve(request.user) and
                batch.status == EnvelopeBatch.Status.REVIEW,
            "can_post": roles.can_approve(request.user) and
                batch.status == EnvelopeBatch.Status.APPROVED,
            "post_blocked": (batch.status == EnvelopeBatch.Status.APPROVED and
                             bsvc.separate_poster_refusal(batch, request.user)),
            "history": batch.history.select_related("history_user").all()[:50],
        })


class EnvelopeBatchBulkView(TreasurerRequiredMixin, View):
    """Approve, return or post several batches from the review queue at once
    (recommendation #50d).

    Each ticked batch goes through exactly the same service call as its own
    detail page — ``approve_batch``, ``return_batch`` or ``post_batch`` — one at
    a time, so every rule those enforce (re-validation, the different-approver
    setting, period locks, the post transaction and its row lock) still applies
    to each batch on its own. One batch failing never stops or undoes the
    others; the result names every batch that was skipped and why.
    """
    ACTIONS = {"approve": EnvelopeBatch.Status.REVIEW,
               "return": EnvelopeBatch.Status.REVIEW,
               "post": EnvelopeBatch.Status.APPROVED}

    def post(self, request):
        from .services import batches as bsvc
        action = request.POST.get("action")
        back = reverse("envelope_batch_list") + (
            f"?status={request.POST.get('status')}" if request.POST.get("status") else "")
        if action not in self.ACTIONS:
            messages.error(request, "Choose approve, return or post.")
            return redirect(back)
        ids = [int(i) for i in request.POST.getlist("batch") if str(i).isdigit()]
        if not ids:
            messages.error(request, "Tick the batches you want to act on.")
            return redirect(back)
        reason = (request.POST.get("reason") or "").strip()
        if action == "return" and not reason:
            messages.error(request, "Give a reason for returning the batches, so "
                                    "whoever made them knows what to fix.")
            return redirect(back)

        done, skipped, envelopes = [], [], 0
        for batch in EnvelopeBatch.objects.filter(pk__in=ids).order_by("sabbath_date", "pk"):
            if batch.status != self.ACTIONS[action]:
                skipped.append(f"#{batch.pk}: it is {batch.get_status_display().lower()}, "
                               f"not {self.ACTIONS[action].label.lower()}")
                continue
            if action == "approve":
                problems = bsvc.approve_batch(batch, request.user)
            elif action == "return":
                problems = bsvc.return_batch(batch, request.user, reason)
            else:
                problems, count = bsvc.post_batch(batch, request.user)
                if not problems:
                    envelopes += count
            if problems:
                skipped.append(f"#{batch.pk}: {problems[0]}")
            else:
                done.append(batch.pk)
        missing = set(ids) - set(done) - {
            int(s[1:s.index(":")]) for s in skipped}
        for pk in sorted(missing):
            skipped.append(f"#{pk}: not found")

        verb = {"approve": "Approved", "return": "Returned", "post": "Posted"}[action]
        if done:
            extra = f" ({envelopes} envelope{'s' if envelopes != 1 else ''})" \
                if action == "post" else ""
            messages.success(request, f"{verb} {len(done)} batch"
                             f"{'es' if len(done) != 1 else ''}{extra}: "
                             + ", ".join(f"#{pk}" for pk in done) + ".")
        if skipped:
            messages.warning(request, f"{len(skipped)} skipped — "
                             + "; ".join(skipped[:10])
                             + (" …" if len(skipped) > 10 else ""))
        return redirect(back)


class EnvelopeBatchApproveView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        batch = get_object_or_404(EnvelopeBatch, pk=pk)
        if batch.status != EnvelopeBatch.Status.REVIEW:
            messages.error(request, "This batch isn't awaiting review.")
            return redirect("envelope_batch_detail", pk=batch.pk)
        from .services import batches as bsvc
        problems = bsvc.approve_batch(batch, request.user)
        if problems:
            for p in problems[:8]:
                messages.error(request, p)
        else:
            messages.success(request, f"Batch #{batch.pk} approved — ready to post.")
        return redirect("envelope_batch_detail", pk=batch.pk)


class EnvelopeBatchReturnView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        batch = get_object_or_404(EnvelopeBatch, pk=pk)
        if batch.status != EnvelopeBatch.Status.REVIEW:
            messages.error(request, "This batch isn't awaiting review.")
            return redirect("envelope_batch_detail", pk=batch.pk)
        from .services import batches as bsvc
        problems = bsvc.return_batch(batch, request.user,
                                     request.POST.get("reason", ""))
        if problems:
            for p in problems:
                messages.error(request, p)
        else:
            messages.success(request, f"Batch #{batch.pk} returned to "
                                      f"{batch.created_by} for correction.")
        return redirect("envelope_batch_detail", pk=batch.pk)


class EnvelopeBatchRejectView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        batch = get_object_or_404(EnvelopeBatch, pk=pk)
        if batch.status != EnvelopeBatch.Status.REVIEW:
            messages.error(request, "This batch isn't awaiting review.")
            return redirect("envelope_batch_detail", pk=batch.pk)
        from .services import batches as bsvc
        problems = bsvc.reject_batch(batch, request.user,
                                     request.POST.get("reason", ""))
        if problems:
            for p in problems:
                messages.error(request, p)
        else:
            messages.warning(request, f"Batch #{batch.pk} rejected.")
        return redirect("envelope_batch_detail", pk=batch.pk)


class EnvelopeBatchPostView(TreasurerRequiredMixin, View):
    """The ONLY action in this whole workflow that writes to the ledger."""

    def post(self, request, pk):
        batch = get_object_or_404(EnvelopeBatch, pk=pk)
        if batch.status != EnvelopeBatch.Status.APPROVED:
            messages.error(request, "This batch isn't approved and ready to post.")
            return redirect("envelope_batch_detail", pk=batch.pk)
        from .services import batches as bsvc
        problems, count = bsvc.post_batch(batch, request.user)
        if problems:
            for p in problems[:8]:
                messages.error(request, p)
            return redirect("envelope_batch_detail", pk=batch.pk)
        messages.success(request, f"Posted {count} envelope(s) for "
                                  f"{batch.sabbath_date:%d %b %Y}.")
        # Land on the Sabbath's OWN entries page, not the month overview: the
        # overview carries one summary card per Sabbath and deliberately shows
        # no receipts at all, so a treasurer who has just posted a sheet and
        # wants to check a name, reprint a receipt or correct a figure would
        # have to navigate to this page by hand — and if the Sabbath fell
        # outside the current month they were not even shown the right month
        # to navigate from. This is the page the receipts just created are
        # actually on. sabbath_of() because the entries page buckets by the
        # Sabbath a gift is COUNTED on, and a batch may be dated a weekday
        # (see _save_envelope, which files each envelope the same way): the
        # raw batch date would open an empty page for a midweek batch.
        return redirect("envelope_sabbath_entries",
                        date=sabbath_of(batch.sabbath_date).isoformat())


class EnvelopeTemplateView(DataEntryRequiredMixin, View):
    """Download an .xlsx template for the chosen columns, to fill in offline."""
    right = "count_envelopes"

    def get(self, request):
        import io
        import openpyxl
        from openpyxl.styles import Font, PatternFill
        keys = [k for k in (request.GET.get("cols") or "").split(",") if k]
        # Built once. The catalogue walks the whole fund register, so calling it
        # twice in one request doubled that work for no benefit.
        columns = column_catalog(for_import=True)
        catalog = {c["key"]: c for c in columns}
        chosen = [catalog[k] for k in keys if k in catalog] or \
                 [c for c in columns if c["default"]]
        headers = ["No", "Contributor Name", "Phone", "Receipt No", "Channel", "Group"] + \
                  [c["label"] for c in chosen]
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Envelopes"
        ws.append(headers)
        bold = Font(bold=True, color="FFFFFF")
        fill = PatternFill("solid", fgColor="1F5F4F")
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.font = bold
            cell.fill = fill
        # sample row + blank rows
        ws.append([1, "EXAMPLE: Jane Doe", "0712345678", "", "CASH", ""] +
                  [100 if i == 0 else "" for i in range(len(chosen))])
        for n in range(2, 30):
            ws.append([n] + [""] * (len(headers) - 1))
        from openpyxl.utils import get_column_letter
        ws.column_dimensions["B"].width = 26
        # get_column_letter, not chr(65 + i): past 26 columns chr() gives
        # "[", "\\", … instead of AA, AB, … (many funds ticked).
        for i in range(1, len(headers) + 1):
            letter = get_column_letter(i)
            ws.column_dimensions[letter].width = max(ws.column_dimensions[letter].width or 12, 14)
        ws.freeze_panes = "A2"
        buf = io.BytesIO()
        wb.save(buf)
        from django.http import HttpResponse
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="envelope_template.xlsx"'
        return resp


class EnvelopeLedgerExportView(DataEntryRequiredMixin, View):
    """Download the current on-screen ledger grid as Excel — a local backup
    before submit, for when autosave or the server is unavailable."""

    def post(self, request):
        import io
        import json
        import openpyxl
        from openpyxl.styles import Font, PatternFill
        from django.http import HttpResponse, JsonResponse
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, TypeError):
            return JsonResponse({"ok": False, "error": "Invalid JSON"}, status=400)
        rows = payload.get("rows") or []
        sab = (payload.get("sabbath") or "")[:20]
        columns = column_catalog(for_import=True)
        # Prefer the column order the cashier had open
        keys = [k for k in (payload.get("cols") or []) if k]
        catalog = {c["key"]: c for c in columns}
        chosen = [catalog[k] for k in keys if k in catalog] or \
                 [c for c in columns if c["default"]]
        headers = ["No", "Contributor Name", "Phone", "Receipt No", "Channel",
                   "Group"] + [c["label"] for c in chosen]
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Envelopes"
        ws.append(headers)
        bold = Font(bold=True, color="FFFFFF")
        fill = PatternFill("solid", fgColor="1F5F4F")
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.font = bold
            cell.fill = fill
        for i, r in enumerate(rows, start=1):
            amounts = r.get("amounts") or {}
            grp = r.get("dev_group_number") or r.get("group") or ""
            line = [
                i,
                r.get("contributor_name") or r.get("name") or "",
                r.get("phone") or "",
                r.get("receipt_no") or "",
                r.get("channel") or "",
                grp,
            ]
            for c in chosen:
                raw = amounts.get(c["key"], "")
                line.append(raw if raw not in (None, "") else "")
            ws.append(line)
        from openpyxl.utils import get_column_letter
        ws.column_dimensions["B"].width = 26
        for i in range(1, len(headers) + 1):
            letter = get_column_letter(i)
            ws.column_dimensions[letter].width = max(
                ws.column_dimensions[letter].width or 12, 14)
        ws.freeze_panes = "A2"
        buf = io.BytesIO()
        wb.save(buf)
        fname = f"envelope_sheet_{sab or 'draft'}.xlsx".replace(" ", "_")
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp


def _is_group_header(header):
    """True for any column heading that means the development (building)
    group: "Group", "Grp", "Group No.", "Dev Group", "Development Group",
    "Building Group #" and the like. Only the exact words "group", "group
    number" and "dev group" used to count; a sheet headed "Group No" or
    "Building Group" had its group numbers treated as an unknown FUND column
    of small amounts instead."""
    words = re.sub(r"[^a-z]+", " ", str(header or "").lower()).split()
    if not words or not ({"group", "grp", "gp"} & set(words)):
        return False
    allowed = {"group", "grp", "gp", "dev", "devt", "development", "building",
               "no", "num", "number", "nbr", "id", "code"}
    return set(words) <= allowed


class EnvelopeImportView(DataEntryRequiredMixin, View):
    """Upload a filled envelope template and create the envelopes."""
    right = "count_envelopes"
    template_name = "envelopes/import.html"

    def get(self, request):
        return render(request, self.template_name, {
            "columns": column_catalog(for_import=True),
            "default_date": _last_saturday().isoformat(),
        })

    @db_tx.atomic
    def post(self, request):
        if request.POST.get("resolve"):
            return self._resolve(request)
        try:
            sab = dt.date.fromisoformat(request.POST.get("date"))
        except (TypeError, ValueError):
            messages.error(request, "Choose the Sabbath date for this sheet.")
            return redirect("envelope_import")
        from core.models import entry_blocked
        _why = entry_blocked(sab)
        if _why:
            messages.error(request, f"Import rejected: {_why}")
            return redirect("envelope_import")
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose an .xlsx file to import.")
            return redirect("envelope_import")
        content = f.read()
        # Item 7: detect fund columns in the sheet that don't match a known fund.
        # Rather than silently dropping them, ask the treasurer to map or create.
        unknown, err = self._scan_unknown(content)
        if err:
            messages.error(request, err)
            return redirect("envelope_import")
        if unknown:
            import base64
            request.session["env_import_b64"] = base64.b64encode(content).decode("ascii")
            request.session["env_import_date"] = sab.isoformat()
            request.session["env_import_filename"] = f.name
            return render(request, self.template_name, {
                "stage": "resolve", "unknown_cols": unknown, "sab": sab,
                "funds": Department.objects.filter(active=True, selectable=True).order_by("name"),
            })
        return self._import(request, sab, content, filename=f.name)

    def _scan_unknown(self, content):
        """Return (unknown_columns, error). An unknown column is a header that is
        neither a recognised meta column nor a known fund, but does carry numbers
        (so it's a fund the sheet expects but we don't have)."""
        import openpyxl
        label_to_key = self._fund_label_map()
        meta = {"contributor name", "name", "phone", "receipt no", "receipt",
                "channel", "group", "group number", "dev group",
                "no", "no.", "s/no", "sno", "s/n", "#", "serial", "index", "row"}
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        except Exception:
            return None, "Could not read that file — is it a valid .xlsx?"
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return None, "The sheet is empty."
        header = [str(h).strip() if h is not None else "" for h in rows[0]]
        unknown = []
        for i, h in enumerate(header):
            hl = h.lower()
            if not hl or hl in meta or hl in label_to_key or _is_group_header(hl):
                continue
            has_num = False
            for r in rows[1:]:
                if i < len(r) and r[i] not in (None, ""):
                    try:
                        float(str(r[i]).replace(",", ""))
                        has_num = True
                        break
                    except (ValueError, TypeError):
                        continue
            if has_num:
                unknown.append({"index": i, "name": h})
        return unknown, None

    def _fund_label_map(self):
        columns = column_catalog(for_import=True)
        label_to_key = {c["label"].lower(): c["key"] for c in columns}
        for c in columns:
            label_to_key.setdefault(c["name"].lower(), c["key"])
        return label_to_key

    def _resolve(self, request):
        """Apply the treasurer's decisions for unknown columns, then import."""
        import base64
        b64 = request.session.get("env_import_b64")
        sab_raw = request.session.get("env_import_date")
        if not b64 or not sab_raw:
            messages.error(request, "Your import session expired — please upload again.")
            return redirect("envelope_import")
        content = base64.b64decode(b64)
        sab = dt.date.fromisoformat(sab_raw)
        filename = request.session.get("env_import_filename", "")
        extra_cols = {}      # {col_index: department_id}
        created_funds = 0
        for k in list(request.POST.keys()):
            if not k.startswith("col_"):
                continue
            try:
                i = int(k[4:])
            except ValueError:
                continue
            choice = request.POST.get(k, "ignore")
            if choice.startswith("existing:"):
                try:
                    extra_cols[i] = int(choice.split(":", 1)[1])
                except ValueError:
                    pass
            elif choice == "create":
                name = (request.POST.get(f"name_{i}") or "").strip()
                if name:
                    dept = Department.objects.filter(name__iexact=name).first()
                    if not dept:
                        dept = Department.objects.create(
                            name=name, fund_type=Department.FundType.LOCAL,
                            category=Department.Category.OFFERING, selectable=True)
                        created_funds += 1
                    extra_cols[i] = dept.id
            # "ignore" -> leave out
        request.session.pop("env_import_b64", None)
        request.session.pop("env_import_date", None)
        request.session.pop("env_import_filename", None)
        if created_funds:
            messages.success(request, f"Created {created_funds} new fund(s).")
        return self._import(request, sab, content, extra_cols=extra_cols,
                            filename=filename)

    def _import(self, request, sab, content, extra_cols=None, filename=""):
        import openpyxl
        from .services import batches as bsvc
        extra_cols = extra_cols or {}
        funds = {d.id: d for d in Department.objects.filter(active=True)}
        label_to_key = self._fund_label_map()

        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        except Exception:
            messages.error(request, "Could not read that file — is it a valid .xlsx?")
            return redirect("envelope_import")
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            messages.warning(request, "The sheet is empty.")
            return redirect("envelope_import")

        header = [str(h).strip() if h is not None else "" for h in rows[0]]
        idx = {h.lower(): i for i, h in enumerate(header)}
        name_i = idx.get("contributor name", idx.get("name"))
        phone_i = idx.get("phone")
        rcpt_i = idx.get("receipt no", idx.get("receipt"))
        chan_i = idx.get("channel")
        group_i = next((i for h, i in idx.items()
                        if _is_group_header(h) and h not in label_to_key), None)
        fund_cols = []  # (col_index, key)
        for h, i in idx.items():
            if h in label_to_key:
                fund_cols.append((i, label_to_key[h]))
        # resolved unknown columns map straight to a department id (its own key)
        for i, dept_id in extra_cols.items():
            if dept_id in funds:
                fund_cols.append((i, str(dept_id)))

        nums = []
        for r in Envelope.objects.values_list("receipt_no", flat=True):
            d = "".join(ch for ch in str(r) if ch.isdigit())
            if d:
                nums.append(int(d))
        next_no = (max(nums) + 1) if nums else 1

        # Imports are parsed and VALIDATED here, then land in the Review
        # Queue — never posted to the ledger directly. A row's receipt number
        # is still auto-assigned when the sheet leaves it blank (so every row
        # has *something* to review by), but a clash with an existing
        # envelope or another open batch is now a reviewable error on the row
        # instead of a silently dropped line — the reviewer decides what to
        # do with it, nothing just vanishes.
        rows_payload = []
        line_no = 0
        for r in rows[1:]:
            def cell(i):
                return r[i] if (i is not None and i < len(r)) else None
            name = str(cell(name_i) or "").strip() if name_i is not None else ""
            if not name or name.upper().startswith("EXAMPLE"):
                continue
            amounts = {}
            for i, key in fund_cols:
                v = cell(i)
                if v not in (None, "") and _amount(v):
                    amounts[key] = v
            if not amounts:
                continue
            dev_group_id = None
            group_number = None
            group_hint = ""
            if group_i is not None:
                # dev_group_hint_text turns a spreadsheet float (12.0) back
                # into "12"; pulling digits out of "12.0" used to give 120.
                group_hint = bsvc.dev_group_hint_text(cell(group_i))
                if group_hint:
                    from departments.services.matching import match_existing_dev_group
                    dg = match_existing_dev_group(group_hint)
                    if dg is not None:
                        group_number = dg.number
                        dev_group_id = dg.id
                    else:
                        # Digits still drive fund-subgroup rekeying even when
                        # no DevelopmentGroup tag exists — do not clear them.
                        # The unmatched text is kept on the row as its hint,
                        # which flags it in the Review Queue (BAD_GROUP)
                        # instead of the group silently disappearing.
                        digits = "".join(ch for ch in group_hint if ch.isdigit())
                        if digits:
                            group_number = int(digits)
            # One "Group"/"Group Number" cell applies row-wide: it both feeds
            # the Development-Group tag above (unchanged) and — generalised —
            # reattributes any OTHER fund column's amount to that fund's own
            # numbered subgroup, if it has one (rekey_to_subgroups is a no-op
            # for funds with no matching numbered subgroup, so a plain sheet
            # with no such funds behaves exactly as before).
            amounts = rekey_to_subgroups(amounts, group_number, funds)
            receipt = str(cell(rcpt_i) or "").strip() if rcpt_i is not None else ""
            if not receipt:
                receipt = str(next_no)
                next_no += 1
            channel = (str(cell(chan_i) or "CASH").strip().upper()
                       if chan_i is not None else "CASH")
            if channel not in ("CASH", "BANK"):
                channel = "CASH"
            phone = str(cell(phone_i) or "").strip() if phone_i is not None else ""
            member = Member.objects.filter(name__iexact=name).first()
            if member is None and phone:
                from members.models import normalize_phone
                member = Member.objects.filter(phone=normalize_phone(phone)).first()
            line_no += 1
            rows_payload.append({
                "line_no": line_no, "receipt_no": receipt,
                "receipt_no_overridden": bool(cell(rcpt_i)),
                "contributor_name": name, "member_id": member.id if member else None,
                "phone": phone, "channel": channel, "dev_group_id": dev_group_id,
                "dev_group_number": group_hint,
                # the sheet has no separate "manual total" column — the sheet
                # row IS the source document, so the allocation sum stands in
                # as the manual total (nothing to mismatch-check against for
                # an import; the review screen still shows both duplicate and
                # period-lock problems)
                "manual_total": str(sum(
                    (_amount(v) or Decimal(0)) for v in amounts.values())),
                "amounts": amounts,
            })

        if not rows_payload:
            messages.warning(request, "No contributor rows with an amount were found.")
            return redirect("envelope_import")

        from .services import batches as bsvc
        batch = EnvelopeBatch.objects.create(
            sabbath_date=sab, source=EnvelopeBatch.Source.IMPORT,
            status=EnvelopeBatch.Status.REVIEW, created_by=request.user,
            submitted_by=request.user, submitted_at=dt.datetime.now(dt.timezone.utc),
            import_filename=filename or "")
        bsvc.autosave_rows(batch, rows_payload)

        messages.success(
            request, f"Imported {len(rows_payload)} row(s) for {sab:%d %b %Y} — "
                     f"in the Review Queue, awaiting approval before posting.")
        return redirect("envelope_batch_detail", pk=batch.pk)


class EnvelopeSabbathExcelView(ReadAccessMixin, View):
    """Download one Sabbath's envelopes as .xlsx with a trust/local summary."""

    def get(self, request):
        import openpyxl
        from django.http import HttpResponse
        from .services.sabbath_excel import write_sabbath_sheet
        try:
            sab = dt.date.fromisoformat(request.GET.get("date"))
        except (TypeError, ValueError):
            sab = _last_saturday()
        church = SiteConfig.get().church_name or "Church Treasury"
        envs = [e for e in Envelope.objects.select_related("member")
                .prefetch_related("lines__department").order_by("receipt_no")
                if sabbath_bucket(e.date) == sab]
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sabbath"
        write_sabbath_sheet(ws, sab, envs, church, include_channel=True)
        buf = io.BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="sabbath_{sab}.xlsx"'
        return resp


class EnvelopeMonthExcelView(ReadAccessMixin, View):
    """All Sabbaths in a month as one workbook — one sheet each, no Channel column."""

    def get(self, request):
        import openpyxl
        from django.http import HttpResponse
        from .services.sabbath_excel import write_sabbath_sheet, sheet_title_for
        picked = _parse_month(request.GET.get("month"))
        today = dt.date.today()
        year, month = picked or (today.year, today.month)
        saturdays = _saturdays_of_month(year, month)
        church = SiteConfig.get().church_name or "Church Treasury"
        range_start = (saturdays[0] - dt.timedelta(days=6)
                       if saturdays else dt.date(year, month, 1))
        range_end = saturdays[-1] if saturdays else dt.date(year, month, 1)
        all_envs = list(Envelope.objects.select_related("member")
                        .prefetch_related("lines__department")
                        .filter(date__gte=range_start, date__lte=range_end)
                        .order_by("receipt_no"))
        by_sab = {s: [] for s in saturdays}
        for e in all_envs:
            b = sabbath_bucket(e.date)
            if b in by_sab:
                by_sab[b].append(e)

        wb = openpyxl.Workbook()
        # Drop the default sheet; rebuild one per Sabbath.
        default = wb.active
        wb.remove(default)
        for sab in saturdays:
            ws = wb.create_sheet(title=sheet_title_for(sab))
            write_sabbath_sheet(ws, sab, by_sab[sab], church,
                                include_channel=False)
        if not wb.sheetnames:
            ws = wb.create_sheet(title="Empty")
            write_sabbath_sheet(ws, dt.date(year, month, 1), [], church,
                                include_channel=False)

        buf = io.BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = (
            f'attachment; filename="envelopes_{year:04d}-{month:02d}.xlsx"')
        return resp


def _locked_bank_receipts(rows):
    """A receipt and its bank transaction can belong to different periods."""
    from core.models import blocked_reasons
    pairs = [(t.pk, date) for t in rows
             for date in (t.date, t.service_sabbath or sabbath_of(t.date))]
    blocked = blocked_reasons((date for _, date in pairs), check_sabbath=False)
    return {pk: blocked[date] for pk, date in pairs if date in blocked}


class EnvelopeReceiptOneBankView(DataEntryRequiredMixin, View):
    """Receipt a SINGLE bank transaction (and any split siblings of the same contribution)
    as an envelope, on demand — the per-entry counterpart to the bulk monthly
    pull. Supports a user-supplied receipt number for hybrid manual receipting:
    the treasurer can enter the number written on the physical receipt/envelope so
    the system record and the hand-written one match. Leaving it blank auto-assigns
    the next 'B' number.

    Like the bulk flow, this never creates a second ledger posting — the bank
    transaction IS the money; the envelope just receipts it and the transaction is
    marked processed_via_envelope so it is not double-counted.
    """

    def get(self, request, pk):
        """Show a small confirmation form to receipt this bank contribution, with an
        optional manual receipt number."""
        txn = get_object_or_404(Transaction, pk=pk)
        eligible = (txn.channel == Transaction.Channel.BANK
                    and txn.direction == Transaction.Direction.CREDIT
                    and txn.department_id and not txn.processed_via_envelope
                    and not txn.manual_receipt
                    and not txn.sabbath_confirm_pending
                    and not txn.is_reversed and not txn.is_reversal
                    and not _locked_bank_receipts([txn]))
        nums = []
        for r in Envelope.objects.values_list("receipt_no", flat=True):
            d = "".join(ch for ch in str(r) if ch.isdigit())
            if d:
                nums.append(int(d))
        next_no = f"B{(max(nums) + 1) if nums else 1}"
        return render(request, "envelopes/receipt_bank.html", {
            "txn": txn, "eligible": eligible, "next_no": next_no})

    @db_tx.atomic
    def post(self, request, pk):
        from core.utils import sabbath_of as _sof
        txn = get_object_or_404(Transaction.objects.active().select_for_update(), pk=pk)

        if txn.channel != Transaction.Channel.BANK or \
                txn.direction != Transaction.Direction.CREDIT:
            messages.error(request, "Only bank/M-Pesa credits can be receipted as envelopes.")
            return redirect("transaction_list")
        if txn.processed_via_envelope or hasattr(txn, "envelope"):
            messages.info(request, "That contribution has already been receipted as an envelope.")
            return redirect("transaction_list")
        if txn.manual_receipt:
            messages.info(request, "That contribution is marked as a manual (paper) receipt. "
                                   "Untick 'manual receipt' on the entry first if you "
                                   "want to issue a system receipt instead.")
            return redirect("transaction_list")
        if txn.department_id is None:
            messages.error(request, "Allocate this contribution to a fund before receipting it.")
            return redirect("transaction_list")
        if txn.sabbath_confirm_pending:
            messages.error(request, "Confirm this contribution's Sabbath before receipting it.")
            return redirect("transaction_list")

        # gather split siblings of the same gift so the receipt covers the full
        # amount — but never pull in a sibling that is already receipted (flagged)
        # or already has an envelope record, so we can't double-receipt a part.
        base_ref = ((txn.core_ref or "").split("-S")[0] or txn.mpesa_ref or str(txn.id))
        siblings = list(Transaction.objects.active().filter(
            channel=Transaction.Channel.BANK,
            direction=Transaction.Direction.CREDIT,
            processed_via_envelope=False, manual_receipt=False,
            department__isnull=False,
            date=txn.date, payer_name=txn.payer_name)
            .filter(envelope__isnull=True, envelope_lines__isnull=True)
            .select_related("department", "member"))
        txns = [t for t in siblings
                if ((t.core_ref or "").split("-S")[0] or t.mpesa_ref or str(t.id)) == base_ref] or [txn]

        locked = _locked_bank_receipts([txn, *txns])
        if locked:
            messages.error(request, next(iter(locked.values())))
            return redirect("transaction_list")

        # "mark only" — the envelope was already written/typed by hand, so flag
        # the bank entry as a MANUAL RECEIPT (paper): keep it out of the review
        # queue and the receipt-bank-giving pull WITHOUT creating a system
        # envelope. Income is unaffected — the bank transaction is the income.
        if request.POST.get("mark_only"):
            for t in txns:
                t.mark_manual_receipt(value=True, cascade_split=False)
            messages.success(request, f"Marked as a manual (paper) receipt "
                                      f"(KSh {sum(t.amount for t in txns):,.2f}). No "
                                      f"system envelope was created.")
            return redirect("transaction_list")

        # receipt number: user-supplied (hybrid manual) or auto-assigned
        manual_no = (request.POST.get("receipt_no") or "").strip()
        if manual_no:
            if Envelope.objects.filter(receipt_no=manual_no).exists():
                messages.error(request, f"Receipt number {manual_no} is already used. "
                                        "Choose a different number.")
                return redirect("transaction_list")
            receipt_no = manual_no
        else:
            nums = []
            for r in Envelope.objects.values_list("receipt_no", flat=True):
                d = "".join(ch for ch in str(r) if ch.isdigit())
                if d:
                    nums.append(int(d))
            receipt_no = f"B{(max(nums) + 1) if nums else 1}"

        member = next((t.member for t in txns if t.member), None)
        sab_date = next((t.service_sabbath for t in txns if t.service_sabbath),
                        _sof(txn.date))
        env = Envelope.objects.create(
            date=sab_date, sabbath_week=sabbath_week_of(sab_date),
            receipt_no=receipt_no, member=member,
            contributor_name=txn.payer_name or (member.name if member else "(bank)"),
            channel=Envelope.Channel.BANK,
            bank_transaction=txns[0], recorded_by=request.user)
        for t in txns:
            EnvelopeLine.objects.create(envelope=env, department=t.department,
                                        amount=t.amount, transaction=t)
            t.processed_via_envelope = True
            t.save(update_fields=["processed_via_envelope"])
        env.recompute_total()
        env.save(update_fields=["total"])
        send_receipt_sms(env, SiteConfig.get())
        messages.success(request, f"Receipted as envelope #{receipt_no} "
                                  f"(KSh {env.total:,.2f}). You can now print or write it.")
        return redirect("transaction_list")


class EnvelopePullBankView(DataEntryRequiredMixin, View):
    """Create envelope records from auto/learned-allocated BANK giving so that
    tithe, combined offering, etc. also appear as envelopes — without creating a
    second ledger posting (the bank transaction is the money; the envelope just
    receipts it and is marked accounted-for)."""

    @db_tx.atomic
    def post(self, request):
        from collections import defaultdict
        today = dt.date.today()
        from core.utils import sabbath_of as _sof
        # Item 4: an optional specific Sabbath to receipt. If given, we receipt
        # only that Sabbath's bank giving; if not, the original whole-month logic
        # is used.
        raw_sab = (request.POST.get("sabbath") or "").strip()
        one_sabbath = None
        if raw_sab:
            try:
                one_sabbath = _sof(dt.date.fromisoformat(raw_sab))
            except ValueError:
                one_sabbath = None

        year, month = (_parse_month(request.POST.get("month"))
                       or (today.year, today.month))
        if one_sabbath:
            year, month = one_sabbath.year, one_sabbath.month

        from core.models import period_locked
        _lk = period_locked(one_sabbath or dt.date(year, month, 1))
        if _lk:
            messages.error(request, f"{_lk} is locked — reopen the period before "
                                    "receipting bank giving into it.")
            return redirect(f"/envelopes/?month={year}-{month:02d}")

        # Select by the SERVICE SABBATH month, not the transaction date: a gift
        # dated late in a month (or rolled to the next Sabbath) is receipted under
        # the Sabbath it is counted on, which may fall in a different month.
        # Fall back to the transaction date for gifts with no service Sabbath set.
        from django.db.models import Q as _Q
        if one_sabbath:
            # a single Sabbath: match its exact service_sabbath, or (for gifts with
            # no Sabbath set) a transaction date within that Sabbath's week
            week_start = one_sabbath - dt.timedelta(days=6)
            period_q = (_Q(service_sabbath=one_sabbath) |
                        _Q(service_sabbath__isnull=True,
                           date__range=(week_start, one_sabbath)))
        else:
            period_q = (_Q(service_sabbath__year=year, service_sabbath__month=month) |
                        _Q(service_sabbath__isnull=True, date__year=year, date__month=month))
        eligible = (Transaction.objects.active().filter(
            channel=Transaction.Channel.BANK,
            direction=Transaction.Direction.CREDIT,
            allocation_status__in=[Transaction.Status.AUTO, Transaction.Status.LEARNED,
                                   Transaction.Status.MANUAL],
            processed_via_envelope=False, manual_receipt=False,
            department__isnull=False,
            # gifts still awaiting a Sabbath decision are not receipted yet
            sabbath_confirm_pending=False)
            .filter(period_q)
            # belt-and-braces: never re-receipt a gift that already has an envelope
            # record, even if its processed flag somehow wasn't set (older data,
            # a manual envelope, or a partially-receipted split). Matching on the
            # flag alone misses these and would create a duplicate receipt.
            .filter(envelope__isnull=True, envelope_lines__isnull=True)
            .distinct())
        cfg = SiteConfig.get()


        # group transactions that belong to one gift (split offerings share these).
        # NOTE: a sibling created by split_into shares the core_ref base, but may
        # not share mpesa_ref-vs-core_ref keying — normalise to the core_ref base
        # first so every part of one gift lands in the same envelope.
        groups = defaultdict(list)
        rows = list(eligible.select_related("department", "member"))
        locked = _locked_bank_receipts(rows)
        if locked:
            messages.warning(request, f"Skipped {len(locked)} bank contribution(s) "
                                      "because the transaction or receipt period is locked.")
        for t in rows:
            if t.pk in locked:
                continue
            base_ref = ((t.core_ref or "").split("-S")[0] or t.mpesa_ref or str(t.id))
            groups[(t.date, t.payer_name, base_ref)].append(t)

        # The trust-only scope applies per GIFT, not per line: if any part of a
        # gift is a trust fund, the WHOLE gift (all its funds) is receipted as one
        # envelope so the receipt accounts for the full amount given.
        if cfg.receipt_bank_scope == SiteConfig.ReceiptBankScope.TRUST_ONLY:
            groups = {k: ts for k, ts in groups.items()
                      if any(t.department and t.department.is_trust for t in ts)}

        # next receipt number — honour a user-supplied starting number if given
        # (optional), otherwise continue from the highest existing receipt.
        start_raw = (request.POST.get("start_receipt") or "").strip()
        start_digits = "".join(ch for ch in start_raw if ch.isdigit())
        prefix = "".join(ch for ch in start_raw if not ch.isdigit()) or "B"
        if start_digits:
            nxt = int(start_digits)
        else:
            nums = []
            for r in Envelope.objects.values_list("receipt_no", flat=True):
                d = "".join(ch for ch in str(r) if ch.isdigit())
                if d:
                    nums.append(int(d))
            nxt = (max(nums) + 1) if nums else 1

        created = 0
        skipped_dupe = 0
        for (gdate, payer, _), txns in groups.items():
            member = next((t.member for t in txns if t.member), None)
            # the envelope (and its receipt) belongs to the gift's service Sabbath
            sab_date = next((t.service_sabbath for t in txns if t.service_sabbath),
                            _sof(gdate))
            # find the next free receipt number from `nxt` (skip any already used)
            while Envelope.objects.filter(receipt_no=f"{prefix}{nxt}").exists():
                nxt += 1
            env = Envelope.objects.create(
                date=sab_date, sabbath_week=sabbath_week_of(sab_date),
                receipt_no=f"{prefix}{nxt}", member=member,
                contributor_name=payer or (member.name if member else "(bank)"),
                channel=Envelope.Channel.BANK,
                bank_transaction=txns[0], recorded_by=request.user)
            nxt += 1
            for t in txns:
                EnvelopeLine.objects.create(envelope=env, department=t.department,
                                            amount=t.amount, transaction=t)
                t.processed_via_envelope = True
                t.save(update_fields=["processed_via_envelope"])
            env.recompute_total()
            env.save(update_fields=["total"])
            send_receipt_sms(env, cfg)
            created += 1

        if created:
            messages.success(
                request, f"Receipted {created} bank contribution(s) as envelopes "
                         f"(accounted once — not double-counted).")
        else:
            messages.info(request, "No new bank giving to receipt for this month.")
        return redirect(f"{reverse('envelope_list')}?month={year}-{month:02d}")


DEFAULT_RECEIPT_MSG = ("Thank you for your faithful giving. \u201cBring ye all the tithes "
                       "into the storehouse\u2026\u201d \u2014 Malachi 3:10. May God bless you.")


class EnvelopeReceiptView(ReadAccessMixin, DetailView):
    """A printable contribution receipt for one envelope — standard or compact ETR
    (thermal) format via ?format=etr."""
    model = Envelope
    template_name = "envelopes/receipt.html"
    context_object_name = "envelope"

    def get_context_data(self, **kwargs):
        from core.models import SiteConfig
        ctx = super().get_context_data(**kwargs)
        cfg = SiteConfig.get()
        ctx["fmt"] = "etr" if self.request.GET.get("format") == "etr" else "standard"
        ctx["receipt_message"] = (cfg.receipt_message or "").strip() or DEFAULT_RECEIPT_MSG
        ctx["auto_print"] = self.request.GET.get("print") == "1"
        return ctx


class EnvelopeBulkReceiptsView(ReadAccessMixin, View):
    """Print every envelope receipt for one Sabbath at once. ?format=etr gives a
    continuous run of 72mm thermal receipts; the default A4 layout tiles several
    compact receipts per page with cut lines (for churches with only a plain
    printer)."""
    template_name = "envelopes/receipts_bulk.html"

    def get(self, request):
        from core.models import SiteConfig
        try:
            sabbath = dt.date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            sabbath = _last_saturday()
        sabbath = sabbath_of(sabbath)
        window_start = sabbath - dt.timedelta(days=6)
        envelopes = [e for e in Envelope.objects.filter(
                         date__range=(window_start, sabbath))
                     .select_related("member").prefetch_related("lines__department")
                     .order_by("receipt_no")
                     if sabbath_of(e.date) == sabbath]
        cfg = SiteConfig.get()
        fmt = "etr" if request.GET.get("format") == "etr" else "a4"
        return render(request, self.template_name, {
            "envelopes": envelopes, "sabbath": sabbath, "fmt": fmt,
            "receipt_message": (cfg.receipt_message or "").strip() or DEFAULT_RECEIPT_MSG,
            "count": len(envelopes),
            "total": sum((e.total for e in envelopes), Decimal(0)),
            "auto_print": request.GET.get("print") == "1",
        })


class CountSessionListView(ReadAccessMixin, ListView):
    template_name = "envelopes/count_list.html"
    context_object_name = "sessions"
    paginate_by = 30

    def get_queryset(self):
        from envelopes.models import CountSession
        return CountSession.objects.prefetch_related("witnesses").all()


class CountSessionCreate(DataEntryRequiredMixin, View):
    """Record a Sabbath cash count: denomination breakdown + witnesses, compared
    against the system's expected receipts for the Sabbath."""
    right = "count_envelopes"
    template_name = "envelopes/count_form.html"
    DENOMS = [1000, 500, 200, 100, 50, 40, 20, 10, 5, 1]

    def _expected(self, sabbath):
        b = self._breakdown(sabbath)
        return b["net"]

    def _breakdown(self, sabbath):
        """Transparent components of expected cash on hand for the Sabbath. Groups
        by each contribution's *service Sabbath*, so a contribution sent after the count closed is
        credited to the next Sabbath and never reopens this one.

        Crucially, this is a count of PHYSICAL CASH only. Bank/M-Pesa giving lives
        on the statement (channel=BANK) and is never included. We also subtract any
        'cash envelope' (an ENVELOPE-channel row) that turns out to duplicate a
        bank contribution for the same contributor this Sabbath — i.e. money that arrived
        in the bank but was also keyed on the cash envelope sheet. Counting it as
        cash would overstate the float and make the count impossible to balance."""
        from django.db.models import Sum, Case, When, DecimalField
        from giving.models import Transaction
        from cashbook.models import Expense
        from envelopes.models import Envelope
        from members.services.matching import name_key
        zero = DecimalField(max_digits=14, decimal_places=2)
        agg = (Transaction.objects.filter(
                    channel__in=[Transaction.Channel.CASH, Transaction.Channel.ENVELOPE],
                    direction=Transaction.Direction.CREDIT, confirmed=True,
                    is_reversed=False, is_reversal=False,
                    excluded_from_income=False,
                    service_sabbath=sabbath)
               # a BANK envelope now posts an ENVELOPE-channel transaction too, but
               # that is bank/M-Pesa money — never physical cash — so drop any row
               # that belongs to a bank-channel envelope.
               .exclude(envelope_lines__envelope__channel=Envelope.Channel.BANK)
               .aggregate(
                    cash=Sum(Case(When(channel=Transaction.Channel.CASH, then="amount"),
                                  default=Decimal(0), output_field=zero)),
                    envelope=Sum(Case(When(channel=Transaction.Channel.ENVELOPE, then="amount"),
                                      default=Decimal(0), output_field=zero))))
        cash = agg["cash"] or Decimal(0)
        envelope = agg["envelope"] or Decimal(0)

        # --- exclude bank giving that was also keyed as a cash envelope ---------
        # Build a multiset of this Sabbath's BANK gifts by (contributor, amount);
        # any ENVELOPE-channel row that matches one is the same money entered twice
        # and must not count toward physical cash.
        bank_sig = {}
        for b in Transaction.objects.filter(
                channel=Transaction.Channel.BANK,
                direction=Transaction.Direction.CREDIT, confirmed=True,
                is_reversed=False, is_reversal=False,
                service_sabbath=sabbath).values("member_id", "payer_name", "amount"):
            who = b["member_id"] or name_key(b["payer_name"]) or ""
            bank_sig[(who, b["amount"])] = bank_sig.get((who, b["amount"]), 0) + 1
        bank_as_cash = Decimal(0)
        if bank_sig:
            for e in Transaction.objects.filter(
                    channel=Transaction.Channel.ENVELOPE,
                    direction=Transaction.Direction.CREDIT, confirmed=True,
                    is_reversed=False, is_reversal=False,
                    excluded_from_income=False,
                    service_sabbath=sabbath).exclude(
                        envelope_lines__envelope__channel=Envelope.Channel.BANK
                    ).values("member_id", "payer_name", "amount"):
                who = e["member_id"] or name_key(e["payer_name"]) or ""
                key = (who, e["amount"])
                if bank_sig.get(key, 0) > 0:
                    bank_sig[key] -= 1            # consume one match
                    bank_as_cash += e["amount"]
        envelope_cash = envelope - bank_as_cash

        window_start = sabbath - dt.timedelta(days=6)
        disbursed = (Expense.objects.filter(
                        method=Expense.Method.CASH,
                        status__in=[Expense.Status.APPROVED, Expense.Status.PAID],
                        date__range=(window_start, sabbath))
                     # a cash expense can be paid from the separate petty cash
                     # float (Expense.paid_from_petty_cash) rather than from
                     # this Sabbath's offering cash box — that money never
                     # came out of the float being counted here, so including
                     # it silently understated "expected cash on hand" and
                     # made the count show a discrepancy that wasn't real.
                     # Petty cash has its own separate top-up/reconciliation.
                     .exclude(paid_from_petty_cash=True)
                     # an expense that accounts for a staff advance
                     # (Expense.advance is set) never represents a fresh cash
                     # outflow from this float either — the cash (if any) left
                     # whichever float funded the advance back when it was
                     # ISSUED, not now; this expense only records what it was
                     # later spent on. It inherits the advance's own payment
                     # method, so without this exclusion it was being wrongly
                     # counted as a brand-new disbursement a second time (or,
                     # for a bank-funded advance, a first and entirely wrong
                     # time) whenever staff accounted for an advance in cash.
                     .exclude(advance__isnull=False)
                     .aggregate(t=Sum("amount"))["t"] or Decimal(0))
        # A staff advance is its own record, never an Expense — so a cash
        # advance handed out directly from THIS float (not petty cash) was
        # previously invisible to "Cash Disbursed" entirely: it's not an
        # Expense row (nothing to match method=CASH against), and excluding
        # its later settlement (above) correctly stops that settlement from
        # being double/mis-counted, but leaves the actual, real cash-box
        # outflow — which happened at issuance — uncounted anywhere. Add it
        # back at the one point in time it actually happened.
        from cashbook.models import StaffAdvance
        disbursed += (StaffAdvance.objects.filter(
                        method=StaffAdvance.Method.CASH, from_petty_cash=False,
                        date_issued__range=(window_start, sabbath))
                      .aggregate(t=Sum("amount"))["t"] or Decimal(0))
        return {"cash": cash, "envelope": envelope_cash, "envelope_raw": envelope,
                "bank_as_cash": bank_as_cash, "disbursed": disbursed,
                "net": cash + envelope_cash - disbursed}

    def get(self, request):
        try:
            sabbath = sabbath_of(dt.date.fromisoformat(request.GET["date"]))
        except (KeyError, ValueError):
            sabbath = _last_saturday()
        return render(request, self.template_name, {
            "denoms": self.DENOMS, "sabbath": sabbath,
            "expected": self._expected(sabbath),
            "breakdown": self._breakdown(sabbath),
            "witness_rows": [{"name": "", "role": "", "signed": False}] * 3})

    def _parse_denoms(self, request):
        """Read the posted denomination quantities, returning (counted_total,
        [(denomination, qty), ...]) — shared by create and edit."""
        counted = Decimal(0)
        denom_rows = []
        for d in self.DENOMS:
            try:
                qty = int(request.POST.get(f"d_{d}") or 0)
            except ValueError:
                qty = 0
            if qty:
                denom_rows.append((Decimal(d), qty))
                counted += Decimal(d) * qty
        return counted, denom_rows

    def _save_witnesses(self, cs, request):
        from envelopes.models import CountWitness
        names = request.POST.getlist("w_name")
        roles = request.POST.getlist("w_role")
        for i, nm in enumerate(names):
            nm = (nm or "").strip()
            if nm:
                CountWitness.objects.create(session=cs, name=nm,
                    role=(roles[i] if i < len(roles) else "")[:60],
                    signed=bool(request.POST.get(f"w_signed_{i}")))

    def post(self, request):
        from envelopes.models import CountSession, CountDenomination
        try:
            sabbath = sabbath_of(dt.date.fromisoformat(request.POST["date"]))
        except (KeyError, ValueError):
            messages.error(request, "Choose the Sabbath being counted.")
            return redirect("count_new")
        counted, denom_rows = self._parse_denoms(request)
        expected = self._expected(sabbath)
        with db_tx.atomic():
            cs = CountSession.objects.create(
                date=sabbath, counted_total=counted, expected_total=expected,
                note=(request.POST.get("note") or "")[:200], recorded_by=request.user)
            for denom, qty in denom_rows:
                CountDenomination.objects.create(session=cs, denomination=denom, count=qty)
            self._save_witnesses(cs, request)
        if cs.has_discrepancy:
            messages.warning(request, f"Count saved with a discrepancy of "
                                      f"{cs.discrepancy:,.2f} vs expected {expected:,.2f}.")
        else:
            messages.success(request, "Count saved — it matches the expected receipts.")
        return redirect("count_detail", pk=cs.pk)


class CountSessionUpdateView(CountSessionCreate):
    """Correct a cash count already on file (wrong denomination keyed in,
    a witness missed, a note to add) — treasurers/assistants need this since
    a hand-count is inherently something that gets fixed after the fact, not
    only entered once and left."""
    template_name = "envelopes/count_form.html"

    def get(self, request, pk):
        from envelopes.models import CountSession
        cs = get_object_or_404(CountSession, pk=pk)
        denom_counts = {d.denomination: d.count for d in cs.denominations.all()}
        witnesses = list(cs.witnesses.all())[:3]
        witness_rows = [
            {"name": w.name, "role": w.role, "signed": w.signed} for w in witnesses]
        while len(witness_rows) < 3:
            witness_rows.append({"name": "", "role": "", "signed": False})
        return render(request, self.template_name, {
            "denoms": self.DENOMS, "sabbath": cs.date,
            "expected": cs.expected_total, "breakdown": self._breakdown(cs.date),
            "cs": cs, "denom_counts": denom_counts,
            "witness_rows": witness_rows})

    @db_tx.atomic
    def post(self, request, pk):
        from envelopes.models import CountSession, CountDenomination
        cs = get_object_or_404(CountSession, pk=pk)
        try:
            sabbath = sabbath_of(dt.date.fromisoformat(request.POST["date"]))
        except (KeyError, ValueError):
            messages.error(request, "Choose the Sabbath being counted.")
            return redirect("count_edit", pk=cs.pk)
        counted, denom_rows = self._parse_denoms(request)
        cs.date = sabbath
        cs.counted_total = counted
        cs.expected_total = self._expected(sabbath)
        cs.note = (request.POST.get("note") or "")[:200]
        cs.save(update_fields=["date", "counted_total", "expected_total", "note"])
        cs.denominations.all().delete()
        for denom, qty in denom_rows:
            CountDenomination.objects.create(session=cs, denomination=denom, count=qty)
        cs.witnesses.all().delete()
        self._save_witnesses(cs, request)
        if cs.has_discrepancy:
            messages.warning(request, f"Count updated with a discrepancy of "
                                      f"{cs.discrepancy:,.2f} vs expected {cs.expected_total:,.2f}.")
        else:
            messages.success(request, "Count updated — it matches the expected receipts.")
        return redirect("count_detail", pk=cs.pk)


class CountSessionDeleteView(DataEntryRequiredMixin, View):
    """Remove a cash count entered in error. The count is a standalone
    verification record (denominations + witness signatures) and never posts
    to the ledger, so deleting it has no accounting side effects to undo."""
    right = "count_envelopes"

    def post(self, request, pk):
        from envelopes.models import CountSession
        cs = get_object_or_404(CountSession, pk=pk)
        sab = cs.date
        cs.delete()
        messages.success(request, f"Cash count for {sab:%d %b %Y} deleted.")
        return redirect("count_list")


class CountSessionDetail(ReadAccessMixin, DetailView):
    from envelopes.models import CountSession as _CS
    model = _CS
    template_name = "envelopes/count_detail.html"
    context_object_name = "cs"

    def get_context_data(self, **kwargs):
        from core.models import SabbathClose
        ctx = super().get_context_data(**kwargs)
        ctx["sabbath_closed"] = SabbathClose.objects.filter(
            sabbath=self.object.date).first()
        return ctx


class EnvelopeUpdateView(DataEntryRequiredMixin, View):
    """Edit an existing envelope: contributor, receipt, and each fund line's amount
    and development group. Keeps the ledger in step with the changes."""
    template_name = "envelopes/edit.html"

    def get(self, request, pk):
        from envelopes.models import Envelope
        from departments.models import DevelopmentGroup
        env = get_object_or_404(Envelope, pk=pk)
        return render(request, self.template_name, {
            "env": env,
            "lines": env.lines.select_related("department", "dev_group").all(),
            "dev_groups": DevelopmentGroup.objects.filter(active=True).order_by("number"),
        })

    @db_tx.atomic
    def post(self, request, pk):
        from envelopes.models import Envelope, EnvelopeLine
        from departments.models import DevelopmentGroup
        env = get_object_or_404(Envelope, pk=pk)
        from core.models import entry_blocked
        _why = entry_blocked(env.date) or _locked_links([env]).get(env.pk)
        if _why:
            messages.error(request, _why)
            return redirect("envelope_detail", pk=pk)
        name = (request.POST.get("contributor_name") or "").strip()
        receipt = (request.POST.get("receipt_no") or "").strip()
        if name:
            env.contributor_name = name
        if receipt and receipt != env.receipt_no:
            if Envelope.objects.filter(receipt_no=receipt).exclude(pk=env.pk).exists():
                messages.error(request, f"Receipt {receipt} is already in use.")
                return redirect("envelope_edit", pk=pk)
            env.receipt_no = receipt
        env.save(update_fields=["contributor_name", "receipt_no"])
        for line in env.lines.select_related("transaction").all():
            raw = request.POST.get(f"amount_{line.id}")
            if raw is None:
                continue
            amt = _amount(raw)
            gid = request.POST.get(f"group_{line.id}") or ""
            grp = DevelopmentGroup.objects.filter(pk=gid).first() if gid else None
            if not amt or amt == 0:
                # zeroed out: remove the line and its ledger entry
                if line.transaction_id and line.transaction.channel == "ENVELOPE":
                    line.transaction.delete()
                line.delete()
                continue
            line.amount = amt
            line.dev_group = grp
            line.save(update_fields=["amount", "dev_group"])
            t = line.transaction
            if t is not None and t.channel == "ENVELOPE":
                t.amount = amt
                t.dev_group = grp
                t.payer_name = env.contributor_name
                t.save(update_fields=["amount", "dev_group", "payer_name"])
        env.recompute_total()
        env.save(update_fields=["total"])
        messages.success(request, f"Envelope #{env.receipt_no} updated.")
        return redirect("envelope_detail", pk=pk)


def _reverse_envelope(env):
    """Reverse one envelope. Deletes the ENVELOPE-channel ledger entries its lines
    created (cash giving), unlinks any real bank deposit (kept — that is genuine
    money from the statement) and returns it to the receipt queue, then deletes the
    envelope. Returns the number of ledger entries removed."""
    removed = 0
    bank_txns = []
    for line in env.lines.select_related("transaction").all():
        t = line.transaction
        if t is not None:
            line.transaction = None
            line.save(update_fields=["transaction"])
            if t.channel == t.Channel.ENVELOPE:
                t.delete()
                removed += 1
            else:
                bank_txns.append(t)
    if env.bank_transaction_id:
        bank_txns.append(env.bank_transaction)
        env.bank_transaction = None
        env.save(update_fields=["bank_transaction"])
    # hand any real bank deposits back to the receipt queue so they can be
    # receipted again correctly (e.g. linked after a statement import)
    for t in bank_txns:
        if not t:
            continue
        fields = []
        if t.processed_via_envelope:
            t.processed_via_envelope = False
            fields.append("processed_via_envelope")
        if t.excluded_from_income:           # bring the memo'd credit back as income
            t.excluded_from_income = False
            fields.append("excluded_from_income")
        if fields:
            t.save(update_fields=fields)
    env.delete()
    return removed


class EnvelopeDeleteView(DataEntryRequiredMixin, View):
    """Delete an envelope entered in error. Removes the cash ledger entries it
    created; for a bank envelope it unlinks (but keeps) the bank deposit row."""
    @db_tx.atomic
    def post(self, request, pk):
        from envelopes.models import Envelope
        env = get_object_or_404(Envelope, pk=pk)
        from core.models import entry_blocked
        _why = entry_blocked(env.date) or _locked_links([env]).get(env.pk)
        if _why:
            messages.error(request, _why)
            return redirect(f"{reverse('envelope_list')}?date={env.date.isoformat()}")
        sab = env.date.isoformat()
        removed = _reverse_envelope(env)
        messages.success(request, f"Envelope deleted (removed {removed} ledger entr"
                                  f"{'y' if removed == 1 else 'ies'}).")
        return redirect(f"{reverse('envelope_list')}?date={sab}")


class EnvelopeReversalView(TreasurerRequiredMixin, View):
    """Bulk-reverse a batch of envelopes — typically ones typed for a Sabbath
    before the bank statement was imported. Filter by Sabbath date (and optionally
    channel), preview the total, then reverse them all at once. Mirrors the bank
    statement import undo, with the same locked-period guard."""
    template_name = "envelopes/reverse.html"

    def _filtered(self, date, channel):
        qs = Envelope.objects.select_related("member").order_by("receipt_no")
        if date:
            qs = qs.filter(date=date)
        if channel in ("CASH", "BANK"):
            qs = qs.filter(channel=channel)
        return qs

    def get(self, request):
        from core.models import entry_blocked
        date = None
        raw = request.GET.get("date") or ""
        if raw:
            try:
                date = dt.date.fromisoformat(raw)
            except ValueError:
                date = None
        channel = request.GET.get("channel") or ""
        envs = list(self._filtered(date, channel)) if date else []
        total = sum((e.total for e in envs), Decimal(0))
        ctx = {"date": date, "date_value": raw, "channel": channel,
               "envelopes": envs, "total": total, "count": len(envs),
               "blocked": entry_blocked(date) if date else None}
        return render(request, self.template_name, ctx)

    def post(self, request):
        from core.models import entry_blocked
        raw = request.POST.get("date") or ""
        channel = request.POST.get("channel") or ""
        try:
            date = dt.date.fromisoformat(raw)
        except ValueError:
            messages.error(request, "Choose a Sabbath date.")
            return redirect("envelope_reverse")
        why = entry_blocked(date)
        if why:
            messages.error(request, why)
            return redirect(f"{reverse('envelope_reverse')}?date={raw}&channel={channel}")
        removed = count = 0
        with db_tx.atomic():
            batch = list(self._filtered(date, channel))
            if _locked_links(batch):
                messages.error(request, "A linked payment belongs to a locked period. No receipts were reversed.")
                return redirect("envelope_reverse")
            for env in batch:
                removed += _reverse_envelope(env)
                count += 1
        messages.success(request, f"Reversed {count} envelope{'' if count == 1 else 's'} "
                                  f"for {date} (removed {removed} ledger entr"
                                  f"{'y' if removed == 1 else 'ies'}).")
        return redirect(f"{reverse('envelope_list')}?date={raw}")


def _post_wants_breakdown(request, cfg=None):
    """Whether this send should include gift lines.

    Sabbath forms may post ``include_breakdown=1`` / ``0``. When the field is
    absent (auto-receipts, older clients), fall back to Settings.
    """
    raw = request.POST.get("include_breakdown")
    if raw is None:
        cfg = cfg or SiteConfig.get()
        return bool(getattr(cfg, "sms_include_breakdown", False))
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


class EnvelopeSendReceiptView(DataEntryRequiredMixin, View):
    """Send one envelope's receipt by SMS or WhatsApp to the contributor's phone,
    as an alternative to printing."""
    def post(self, request, pk):
        from envelopes.models import Envelope
        from core.services.sms import build_receipt_text, send_sms
        env = get_object_or_404(Envelope, pk=pk)
        cfg = SiteConfig.get()
        channel = request.POST.get("channel", "sms")
        phone = env.member.receipt_phone if env.member_id else None
        back = f"{reverse('envelope_list')}?date={env.date.isoformat()}"
        if not phone:
            messages.error(request, "No phone number on file for this contributor "
                                    "(link a member with a phone to send a receipt).")
            return redirect(back)
        msg = build_receipt_text(
            env, cfg, include_breakdown=_post_wants_breakdown(request, cfg))
        if channel == "whatsapp":
            from core.services.whatsapp import send_whatsapp
            ok, detail = send_whatsapp(phone, msg, cfg)
        else:
            log = send_sms(phone, msg, cfg)
            ok = bool(log and log.status == "SENT")
            detail = (log.response[:120] if log else "SMS is not configured.")
        if ok:
            env.sms_sent = True
            env.save(update_fields=["sms_sent"])
            messages.success(request, f"Receipt sent by {channel.upper()} to {phone}.")
        else:
            messages.error(request, f"Could not send by {channel.upper()}: {detail}")
        return redirect(back)


class EnvelopeBulkSendView(DataEntryRequiredMixin, View):
    """Send all receipts for a Sabbath by SMS or WhatsApp (background, spaced out)."""
    def post(self, request):
        import threading
        from envelopes.models import Envelope
        channel = request.POST.get("channel", "sms")
        try:
            sabbath = sabbath_of(dt.date.fromisoformat(request.POST["date"]))
        except (KeyError, ValueError):
            sabbath = _last_saturday()
        cfg = SiteConfig.get()
        if channel == "whatsapp" and not cfg.whatsapp_active:
            messages.error(request, "WhatsApp isn't enabled in Settings → Channels.")
            return redirect(f"{reverse('envelope_list')}?date={sabbath.isoformat()}")
        if channel == "sms" and not cfg.sms_active:
            messages.error(request, "SMS isn't enabled in Settings → SMS.")
            return redirect(f"{reverse('envelope_list')}?date={sabbath.isoformat()}")
        window_start = sabbath - dt.timedelta(days=6)
        ids = [e.id for e in Envelope.objects.filter(
                   date__range=(window_start, sabbath), member__isnull=False)
               if sabbath_of(e.date) == sabbath and e.member.receipt_phone and not e.is_voided]
        if not ids:
            messages.info(request, "No contributors with a phone number for this Sabbath.")
            return redirect(f"{reverse('envelope_list')}?date={sabbath.isoformat()}")
        include_breakdown = _post_wants_breakdown(request, cfg)
        from tenants.context import carry
        threading.Thread(
            target=carry(self._send_all), args=(ids, channel, include_breakdown),
            daemon=True).start()
        messages.success(request, f"Sending {len(ids)} receipt(s) by {channel.upper()} "
                                  f"in the background.")
        return redirect(f"{reverse('envelope_list')}?date={sabbath.isoformat()}")

    @staticmethod
    def _send_all(ids, channel, include_breakdown=None):
        import time
        from django.db import connection
        from envelopes.models import Envelope
        from core.services.sms import build_receipt_text, send_sms
        from core.services.whatsapp import send_whatsapp
        cfg = SiteConfig.get()
        try:
            for i, eid in enumerate(ids):
                env = Envelope.objects.filter(pk=eid).select_related("member").first()
                if not env or not (env.member and env.member.receipt_phone):
                    continue
                msg = build_receipt_text(
                    env, cfg, include_breakdown=include_breakdown)
                if channel == "whatsapp":
                    send_whatsapp(env.member.receipt_phone, msg, cfg)
                else:
                    send_sms(env.member.receipt_phone, msg, cfg)
                if i < len(ids) - 1:
                    time.sleep(2)
        finally:
            connection.close()


class SabbathCloseView(DataEntryRequiredMixin, View):
    """Close (or reopen) a Sabbath once counting is done. Closing fixes its
    offering/count figures; later contributions for it roll to the next open Sabbath."""
    def post(self, request):
        from core.models import SabbathClose
        try:
            sab = sabbath_of(dt.date.fromisoformat(request.POST["date"]))
        except (KeyError, ValueError):
            messages.error(request, "Choose a Sabbath to close.")
            return redirect("count_list")
        action = request.POST.get("action", "close")
        from django.utils.http import url_has_allowed_host_and_scheme
        back = request.POST.get("next") or reverse("count_list")
        if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}):
            back = reverse("count_list")
        if action == "reopen":
            from core.roles import is_treasurer
            if not is_treasurer(request.user):
                messages.error(request, "Only a treasurer can reopen a Sabbath.")
                return redirect(back)
            SabbathClose.objects.filter(sabbath=sab).delete()
            messages.success(request, f"Sabbath {sab:%d %b %Y} reopened.")
        else:
            SabbathClose.objects.get_or_create(
                sabbath=sab, defaults={"closed_by": request.user,
                                       "note": (request.POST.get("note") or "")[:200]})
            messages.success(request, f"Sabbath {sab:%d %b %Y} closed. Later contributions for "
                                      f"it will be credited to the next open Sabbath.")
        return redirect(back)


class SabbathReconciliationView(ReadAccessMixin, View):
    """Item 1: reconcile a Sabbath's bank giving (receipted + manual) against the
    envelopes counted for it, with fuzzy name matching and a balance check."""
    template_name = "envelopes/reconcile_sabbath.html"

    def get(self, request):
        from envelopes.reconcile import reconcile_sabbath, unsabbathed_bank_count
        try:
            sab = sabbath_of(dt.date.fromisoformat(request.GET["date"]))
        except (KeyError, ValueError):
            sab = _last_saturday()
        rec = reconcile_sabbath(sab)
        rec["unsabbathed"] = unsabbathed_bank_count()
        return render(request, self.template_name, rec)


class ReconcileApplyView(DataEntryRequiredMixin, View):
    """Item 1: apply selected reconciliation matches. Each selected pair is
    'env:<envelope_id>:bank:<txn_id>'. Applying marks the matched envelope as a
    BANK item (it was bank money), links it to the bank contribution when free, and
    neutralises the duplicate cash income the envelope created so the money is
    counted once — via the bank transaction."""

    @db_tx.atomic
    def post(self, request):
        from giving.models import Transaction
        pairs = request.POST.getlist("pair")
        sab = request.POST.get("date", "")
        applied = 0
        from django.db.models import Q as _Q
        from core.models import PeriodLocks
        locks = PeriodLocks()
        skipped_locked = 0

        def _is_locked(t):
            return locks.covers(t.date)

        def _exclude_credit(t):
            # A receipted bank credit is the same money as an envelope (which is
            # the income), so it becomes a pure reconciliation memo — exactly the
            # legacy "Processed via envelope": excluded from income AND detached
            # from its fund (department=None) so it neither counts as income nor
            # inflates the fund balance. The envelope is the single record.
            base = (t.core_ref or "").split("-S")[0]
            sibs = (Transaction.objects.filter(_Q(core_ref=base) | _Q(core_ref__startswith=base + "-S"))
                    if base else Transaction.objects.filter(pk=t.pk))
            n = 0
            for s in sibs:
                if _is_locked(s):
                    continue
                fields = []
                if not s.excluded_from_income:
                    s.excluded_from_income = True
                    fields.append("excluded_from_income")
                if not s.processed_via_envelope:
                    s.processed_via_envelope = True
                    fields.append("processed_via_envelope")
                if s.department_id is not None:
                    s.department = None
                    fields.append("department")
                if fields:
                    s.save(update_fields=fields)
                    n += 1
            return n

        # --- status actions that need no pairing ----------------------------
        # (a) mark bank credits as receipted — a CONFIRMATION that the money is
        #     already counted on the envelope side. One credit may cover several
        #     envelopes for several people, so no 1:1 link is implied; it simply
        #     excludes the credit from income so the gift is not counted twice.
        receipted = 0
        for tid in request.POST.getlist("mark_receipted"):
            t = Transaction.objects.filter(pk=tid).first()
            if t and _is_locked(t):
                skipped_locked += 1
            elif t and _exclude_credit(t):
                receipted += 1
        # (b) reclassify a CASH envelope as BANK — relabel only. The envelope is
        #     the income either way; its bank-statement credit is what gets
        #     excluded (via a match or "mark receipted"), not the envelope.
        to_bank = 0
        for eid in request.POST.getlist("to_bank"):
            env = Envelope.objects.filter(pk=eid).first()
            if not env or env.channel == Envelope.Channel.BANK:
                continue
            if _is_locked(env):
                skipped_locked += 1
                continue
            env.channel = Envelope.Channel.BANK
            env.save(update_fields=["channel"])
            to_bank += 1

        for token in pairs:
            try:
                _, env_id, _, txn_id = token.split(":")
                env_id, txn_id = int(env_id), int(txn_id)
            except (ValueError, AttributeError):
                continue
            env = Envelope.objects.filter(pk=env_id).first()
            txn = Transaction.objects.filter(pk=txn_id).first()
            if not env or not txn:
                continue
            if _is_locked(txn) or _is_locked(env):
                skipped_locked += 1
                continue
            changed = False
            # 1) relabel the envelope as a BANK item (it is bank giving)
            if env.channel != Envelope.Channel.BANK:
                env.channel = Envelope.Channel.BANK
                changed = True
            # 2) link to the bank credit for tracking, if neither side is linked
            if env.bank_transaction_id is None and not hasattr(txn, "envelope"):
                env.bank_transaction = txn
                changed = True
            if changed:
                env.save(update_fields=["channel", "bank_transaction"])
            # 3) exclude the BANK CREDIT from income — the envelope's own
            #    transactions remain the income (the legacy model). This is the
            #    inverse of the old behaviour, which excluded the envelope.
            _exclude_credit(txn)
            applied += 1
        bits = []
        if applied:
            bits.append(f"linked {applied} match(es) (bank credit excluded as a memo)")
        if receipted:
            bits.append(f"marked {receipted} bank credit(s) as receipted")
        if to_bank:
            bits.append(f"moved {to_bank} envelope(s) from cash to bank")
        if bits:
            messages.success(request, "Reconciliation: " + "; ".join(bits) + ".")
        elif not skipped_locked:
            messages.info(request, "Nothing was selected.")
        if skipped_locked:
            messages.warning(
                request, f"{skipped_locked} reconciliation change(s) skipped because "
                         "the bank credit or envelope is in a locked period.")
        return redirect(f"{reverse('sabbath_reconcile')}?date={sab}")
