from decimal import Decimal, InvalidOperation
from django.db import transaction as db_tx
from django.core.exceptions import ValidationError

def _cash_duplicate(d, dept, amount, name=None):
    """True if a near-identical manual cash entry already exists. A duplicate must
    match the fund and amount (within +/-1 day) AND have a similar payer name
    (>50% match) — matching on amount alone wrongly flags different givers who
    happen to give the same amount on the same day."""
    if not (d and dept and amount):
        return False
    import datetime as _dt
    from difflib import SequenceMatcher
    from members.models import name_key
    from giving.models import Transaction
    cands = Transaction.objects.filter(
        channel=Transaction.Channel.CASH, department=dept, amount=amount,
        date__range=(d - _dt.timedelta(days=1), d + _dt.timedelta(days=1)))
    new_key = name_key(name or "")
    if not new_key:
        return False        # no name to compare -> don't guess it's a duplicate
    for t in cands:
        other = name_key(t.payer_name or "")
        if not other:
            continue
        if SequenceMatcher(None, new_key, other).ratio() > 0.5:
            return True
    return False


from core.utils import block_if_locked as _block_if_locked, PrefPaginationMixin
from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import ListView, CreateView, View
from django import forms

from core.permissions import (DataEntryRequiredMixin, ReadAccessMixin, TreasurerRequiredMixin,
                              AllocateRequiredMixin, DebitClassifyRequiredMixin)
from core.utils import sabbath_week_of
from departments.models import Department
from .models import Transaction, AllocationRule, BulkPostingError
from .forms import CashEntryForm, QueueResolveForm, RuleForm
from .services.allocation import normalize_reference


def _group_split_siblings(transactions):
    """Group a list of Transaction rows so that siblings from the same
    original split contribution (Transaction.split_into — one lump sum
    divided across several funds/groups) are combined back into a single
    logical entry, the way it looked before the split. Returns an ordered
    list of groups (each a list of 1+ Transaction rows); a row with no
    siblings among those passed in comes back as its own group of one.

    Grouping happens only among the rows actually passed in — e.g. if an
    export is filtered to a single fund, only the sibling(s) that fund's
    filter matches are grouped; a sibling excluded by the filter is not
    silently pulled back in, so the export always aggregates exactly what's
    on screen, nothing more.

    What makes two rows siblings is deliberately confined to identifiers that
    CANNOT be shared by two different gifts: the `split_of` link the split
    itself recorded (resolved to the ROOT of the chain, so a split of a split
    is still one gift — see _root), a bank-assigned unique identifier (the
    core_ref base, or the M-Pesa reference for that day), or the issued
    receipt number an envelope's fund lines share, which is admitted on that
    one channel only and for the reasons set out below. A row with none of
    those groups with nothing but itself.

    That last rule is the point of this function's current shape, and it was
    learned the hard way. It used to end in a "same reference text + same date
    + same direction" fallback, which for a manually-entered CASH gift — no
    core_ref, no mpesa_ref, and a reference field that is optional on
    CashEntryForm and routinely left blank for a walk-in giver — meant any two
    unrelated cash gifts recorded on the same day collapsed into ONE exported
    row: the amounts summed, the funds joined into "Fund1 + Fund2", and only
    the FIRST giver's name printed. Alice's 100 and Bob's 250 left the building
    as a single 350 from ALICE, and Bob was not in the export at all. It is the
    same false positive Transaction.strict_split_siblings() already refuses to
    make ("a plain reference like tithe or offering is payer-entered free text,
    not a unique identifier"), and the same reason EnvelopeReceiptOneBankView
    keys its sibling gather on `core_ref base or mpesa_ref or str(id)`. Wrongly
    showing one gift as two rows is visible and merely untidy; wrongly merging
    two givers is invisible and loses a name — so the tie breaks toward not
    grouping.

    The one place a reference alone still groups is the ENVELOPE channel, and
    that is deliberate. `_save_envelope` posts one ENVELOPE-channel row per
    fund line of a receipt: no `split_of` link (nothing was split_into — each
    line was entered as its own row), no core_ref, no mpesa_ref, no bank
    receipt, and the only thing the lines of one receipt share is the
    reference it stamps on every one of them, "envelope R001". Refuse that and
    a two-fund envelope exports as two half-rows. It is safe here where free
    text is not because the text is not free: it is Envelope.receipt_no, which
    is unique=True, so no two envelopes can present the same reference and be
    mistaken for one receipt. The branch is also gated on channel == ENVELOPE,
    so no cash or bank row reaches it however its payer worded the reference,
    and it sits LAST before "solo", so a row that does carry a real identifier
    is already grouped by that instead — the legacy import's ENVELOPE-channel
    bank rows all share the constant reference "Processed via envelope", and
    they stay apart only because each one also carries its own core_ref.
    The channel alone cannot prove a row came from an envelope — CashEntryForm
    offers ENVELOPE as a channel with a free-text reference, so two hand-keyed
    rows both saying "tithe" would have combined, the original defect surviving
    on a narrower path. So the branch requires the reference to be one the
    system ISSUED, in `_save_envelope`'s own "envelope <receipt_no>" form,
    rather than any text that happens to sit on an envelope-channel row. A
    hand-keyed reference falls through to "solo" and exports as its own row."""
    # split_into() stamps `split_of` on the CHILDREN only — the original keeps
    # its own id and points at nothing — so a parent is recognised by being
    # pointed AT. Gathered once from the rows in hand instead of asking the
    # database per row (this runs over a whole export), which costs nothing in
    # correctness: grouping is confined to the rows passed in anyway, so a
    # parent that the filter excluded has no sibling here to join.
    parent_of = {t.pk: t.split_of_id for t in transactions if t.split_of_id}
    parent_ids = set(parent_of.values())

    def _root(pk):
        """Walk to the TRUE root of a split chain, not merely the immediate
        parent. A part of a split can be split again — split_into() sets
        `split_of` to whatever row it was called on, so X -> X-S1 ->
        X-S1-S1 is an ordinary two-level chain, not corruption — and keying
        on the immediate parent gave the grandchild a key of its own: ONE
        gift left the export as two rows with its amount torn between them,
        the fund label on each naming only part of where the money went.
        Nested splits are the whole reason the key is resolved rather than
        read off the row.

        The `seen` set guards against corrupt data only. `split_of` is a
        nullable self-FK and nothing in the database forbids a cycle; an
        unguarded walk would spin forever, and this function runs on the
        transactions page and the pending-receipt export as well as here, so
        one bad row would hang the whole surface instead of merely
        mis-grouping. A cycle terminates at the row we re-enter, which
        leaves its members in separate groups — the same direction every
        other tie here breaks: showing one gift as two rows is untidy and
        visible, merging two gifts is invisible and loses a name.
        """
        seen = set()
        while pk in parent_of and pk not in seen:
            seen.add(pk)
            pk = parent_of[pk]
        return pk

    def _key(t):
        # a reversal (or a reversed original) is a correction entry, never a
        # split sibling — it must never be silently combined with anything
        # else, even if it happens to share a core_ref/mpesa_ref/reference
        # with some unrelated row, so it always gets its own unique key
        if t.is_reversed or t.is_reversal:
            return ("solo", t.pk)
        # the `split_of` link FIRST, in the same order and for the same reason
        # as Transaction.split_siblings(): two rows are siblings because the
        # database says so, not because they look alike. It is also the only
        # thing that can recognise a split of a CASH entry, which has no
        # bank-assigned identifier of any kind to fall back on — so dropping
        # the loose reference match costs genuine cash splits nothing.
        base = t.split_of_id or (t.pk if t.pk in parent_ids else None)
        if base:
            # keyed on the ROOT of the chain so every generation of a nested
            # split lands in one group. A chain whose middle row the filter
            # excluded stops walking at that absent row rather than reaching
            # the true root, so the surviving ends group separately — the
            # same rule as everywhere else in here: only the rows actually
            # passed in may be joined, never one the filter took out.
            return ("split", _root(base))
        if t.core_ref:
            return ("core", t.core_ref.split("-S")[0], t.direction)
        if t.mpesa_ref:
            return ("mpesa", t.mpesa_ref, t.date, t.direction)
        ref = (t.reference or "").strip().lower()
        # The reference must be one the SYSTEM issued, not merely one that
        # arrived on an envelope-channel row. `_save_envelope` stamps exactly
        # "envelope <receipt_no>" on every line of a receipt, and receipt_no is
        # unique — that is the whole basis for trusting this text where free
        # text is never trusted. The channel alone does not carry that promise:
        # CashEntryForm offers ENVELOPE as a channel with a free-text
        # reference, so two hand-keyed rows both saying "tithe" would have
        # merged into one exported row and dropped a giver's name, which is the
        # very defect this function was fixed for, surviving on a narrower path.
        if (t.channel == Transaction.Channel.ENVELOPE
                and ref.startswith("envelope ")):
            return ("envelope", ref, t.direction)
        return ("solo", t.pk)

    groups, order = {}, []
    for t in transactions:
        key = _key(t)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(t)
    # the first (lowest-id) sibling is always the representative row — it's
    # the original entry split_into() keeps as `self`, regardless of what
    # order the underlying queryset happens to list rows in (e.g. a "most
    # recent first" display ordering)
    return [sorted(groups[k], key=lambda t: t.id) for k in order]


def _combined_fund_label(members):
    """The fund label for a (possibly combined) group: the single department's
    name if there's only one, otherwise the split fund that caused the
    original split (found via the allocation rule for the group's shared
    reference), falling back to a plain join of the distinct fund names."""
    from .models import AllocationRule
    dept_ids = {t.department_id for t in members if t.department_id}
    if len(dept_ids) <= 1:
        first = members[0]
        if first.department_id:
            return first.department.name
        return ("Excluded (via envelope)" if first.excluded_from_income
                else "Unallocated")
    ref = (members[0].reference or "").strip().lower()
    if ref:
        rule = (AllocationRule.objects.filter(reference=ref, split_fund__isnull=False)
                .select_related("split_fund").first())
        if rule:
            return rule.split_fund.name
    names = sorted({t.department.name for t in members if t.department_id})
    return " + ".join(names)


class TransactionListView(PrefPaginationMixin, ReadAccessMixin, ListView):
    model = Transaction
    template_name = "giving/transaction_list.html"
    context_object_name = "transactions"
    paginate_by = 50

    def get(self, request, *args, **kwargs):
        export = request.GET.get("export")
        # The old "trust-" keys still work: a bookmark, and the Telegram bot's
        # /pending route, both point at them. Renaming a URL a user has saved is
        # not a rename, it is a breakage.
        if export in ("pending-receipt", "trust-pending-receipt"):
            return self._pending_receipt_export(request)
        if export in ("pending-receipt-pdf", "trust-pending-receipt-pdf"):
            return self._pending_receipt_pdf(request)
        if export in ("csv", "xlsx"):
            from reports.exports import csv_response, xlsx_response
            from core.models import SiteConfig
            qs = self.get_queryset()
            header = ["Date", "Sabbath", "Channel", "Direction", "Payer", "Member",
                      "Phone", "Fund", "Dev group", "Reference", "M-Pesa ref",
                      "Core ref", "Bank receipt", "Receipt status", "Status",
                      "Confirmed", "Entry status", "Amount"]

            def _receipt_status(t):
                if t.has_vouchers:
                    return "Payment linked to voucher(s)"
                if t.is_banking:
                    return "Deposit of counted cash"
                if t.is_bank_memo:
                    return "Memo — receipted manually (cash on envelope entry)"
                if t.is_cash_neutral:
                    return "Reversal of bank-only record"
                if t.processed_via_envelope or t.channel == Transaction.Channel.ENVELOPE:
                    return "Receipted (envelope)"
                if t.manual_receipt:
                    return "Receipted (manual)"
                if t.excluded_from_income:
                    return "Non-income (loan / financing)"
                return "Not receipted"

            def _dev_group_label(members):
                labels = {t.dev_group.label for t in members if t.dev_group_id}
                return " + ".join(sorted(labels)) if labels else ""

            def _entry_status(t):
                if t.is_reversal:
                    return "Reversal"
                if t.is_reversed:
                    return "Reversed"
                return ""

            rows = []
            for members in _group_split_siblings(list(qs)):
                first = members[0]
                # The Amount column is the row's TRUE effect on cash, signed
                # the one canonical way (Transaction.signed_cash_amount): a
                # reversal nets its original to zero, and a manually-receipted
                # bank memo contributes zero (its cash lives on the envelope
                # entry — the Receipt status column says so) — so summing the
                # column equals reality instead of double-counting reversed or
                # manually-receipted money.
                total = sum((t.signed_cash_amount for t in members), Decimal(0))
                rows.append([first.date.isoformat(),
                     first.service_sabbath.isoformat() if first.service_sabbath else "",
                     first.get_channel_display(), first.get_direction_display(),
                     first.payer_name or (first.member.name if first.member else ""),
                     first.member.name if first.member_id else "",
                     first.payer_phone or (first.member.receipt_phone if first.member_id else "") or "",
                     ("Matched payment" if first.has_vouchers and not first.department_id
                      else _combined_fund_label(members)),
                     _dev_group_label(members),
                     first.reference or "", first.mpesa_ref or "", first.core_ref or "",
                     first.bank_receipt or "", _receipt_status(first),
                     first.get_allocation_status_display(),
                     "Yes" if first.confirmed else "",
                     _entry_status(first),
                     float(total)])   # signed_cash_amount already carries direction
            if export == "xlsx":
                return xlsx_response("transactions.xlsx", header, rows,
                                     title="Transactions", church=SiteConfig.get().church_name)
            return csv_response("transactions.csv", header, rows)
        return super().get(request, *args, **kwargs)

    def _pending_receipt_export(self, request):
        """Credits in a RECEIPTABLE fund not yet formally receipted — Date,
        Phone, Member, Amount, Reference, M-Pesa Reference.

        "Receiptable" is Trust funds AND the Local Church Budget family (the LCB
        funds configured in Settings, plus their subgroups) — the same "Trust +
        LCB" the Sabbath-confirm scope names, and now the same code behind it
        (`departments.models.receiptable_fund_ids`). This list was Trust-only,
        so LCB money a church receipts exactly as it receipts trust money never
        appeared — which is why it was called "Trust pending receipt", a name
        that described the bug rather than the intent.

        A split contribution (one lump sum divided across several funds, e.g.
        Combined Offering = 50% trust + 50% local) is posted as several ledger
        rows sharing a payment reference; here they're recombined into one row
        with the FULL original amount and the split fund's own name. A giver who
        contributed 40 to "Combined Offering" gets one receipt for 40, not one
        for the 20 that happened to land in a trust account. A group qualifies
        whenever ANY of its parts landed in a receiptable fund — the whole gift
        is one receipt, so receipting half of it is not a thing.

        Sorted by name and a repeated name highlighted — same as the on-page
        view and the PDF (including the one the Telegram bot sends): one
        function decides the order and the duplicates, so none of these three
        can quietly disagree.

        The Fund column is deliberately absent from the downloads (it remains
        on the page, where you can also sort by it): this sheet is worked
        through name by name to issue receipts, and the fund is settled by the
        receipt itself."""
        from reports.exports import xlsx_response
        from core.models import SiteConfig
        from giving.services.pending_receipt import (HEADER, duplicate_name_flags,
                                                     export_rows,
                                                     pending_receipt_rows)

        pr_rows = pending_receipt_rows()
        dup_flags = duplicate_name_flags(pr_rows)
        # A repeated name is shown by the row highlight alone \u2014 no "repeats"
        # label appended to the name, which also kept the Member column clean
        # for anyone sorting or matching on it.
        rows = [[d.isoformat(), phone, name, float(amount), ref, mpesa]
               for (d, phone, name, amount, ref, mpesa) in export_rows(pr_rows)]
        return xlsx_response("pending_receipt.xlsx", HEADER, rows,
                             title="Items pending receipt",
                             church=SiteConfig.get().church_name,
                             row_highlight=dup_flags)

    def _pending_receipt_pdf(self, request):
        """The same data as a PDF — for printing, or for a copy someone
        wants outside a spreadsheet (e.g. via the Telegram bot's /pending
        pdf route)."""
        from django.http import HttpResponse
        from core.models import SiteConfig
        from giving.services.pending_receipt import pending_receipt_pdf_bytes
        pdf = pending_receipt_pdf_bytes(church=SiteConfig.get().church_name)
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = 'attachment; filename="pending_receipt.pdf"'
        return resp

    def get_queryset(self):
        order = ("date", "id") if self.request.GET.get("sort") == "oldest" else ("-date", "-id")
        from django.db.models import Exists, OuterRef
        vouchers = Expense.objects.filter(bank_transaction_id=OuterRef("pk"))
        qs = (Transaction.objects.annotate(has_vouchers=Exists(vouchers))
              .select_related("department", "member", "dev_group",
                                                  "expense_refund", "reverses__original")
              .order_by(*order))
        q = (self.request.GET.get("q") or "").strip()
        channel = self.request.GET.get("channel")
        status = self.request.GET.get("status")
        dept = self.request.GET.get("department")
        if q:
            cond = (Q(member__name__icontains=q) | Q(payer_phone__icontains=q) |
                    Q(payer_name__icontains=q) | Q(reference__icontains=q) |
                    Q(core_ref__icontains=q) | Q(raw_narration__icontains=q) |
                    Q(mpesa_ref__icontains=q) | Q(bank_receipt__icontains=q))
            # let the same box find an entry by its amount, e.g. "250" or "1,250.50"
            try:
                qstr = q.replace(",", "").strip()
                amt = Decimal(qstr)
                # Long phone numbers and numeric references are text searches.
                if not amt.is_finite() or amt.copy_abs() >= 10 ** 10:
                    raise InvalidOperation
                if "." in qstr:
                    cond |= Q(amount=amt)            # decimals: exact
                else:
                    cond |= Q(amount__gte=amt) & Q(amount__lt=amt + 1)  # "1234" finds 1234.x
            except (InvalidOperation, AttributeError):
                pass
            qs = qs.filter(cond)
        if channel:
            qs = qs.filter(channel=channel)
        if status:
            qs = qs.filter(allocation_status=status)
        if dept == "none":
            qs = qs.filter(department__isnull=True)
        elif dept == "unallocated":
            qs = qs.active().filter(department__isnull=True, excluded_from_income=False,
                                    has_vouchers=False)
        elif dept:
            qs = qs.filter(department_id=dept)
        # parse defensively: an invalid date string would otherwise raise and
        # break the page; ignore anything that isn't a real YYYY-MM-DD date.
        from core.utils import default_to_current_month
        df, dtv = default_to_current_month(self.request)
        if df:
            qs = qs.filter(date__gte=df)
        if dtv:
            qs = qs.filter(date__lte=dtv)

        direction = self.request.GET.get("direction")
        if direction:
            qs = qs.filter(direction=direction)
        amt_min = self.request.GET.get("amount_min")
        amt_max = self.request.GET.get("amount_max")
        try:
            if amt_min not in (None, ""):
                qs = qs.filter(amount__gte=Decimal(amt_min))
        except InvalidOperation:
            pass
        try:
            if amt_max not in (None, ""):
                qs = qs.filter(amount__lte=Decimal(amt_max))
        except InvalidOperation:
            pass
        member_q = self.request.GET.get("member")
        if member_q:
            qs = qs.filter(Q(member__name__icontains=member_q) |
                          Q(payer_name__icontains=member_q))
        bank_account = self.request.GET.get("bank_account")
        if bank_account:
            qs = qs.filter(bank_account_id=bank_account)
        imported_by = self.request.GET.get("imported_by")
        if imported_by:
            qs = qs.filter(statement_import__uploaded_by_id=imported_by)
        if self.request.GET.get("reversed_only"):
            qs = qs.filter(Q(is_reversed=True) | Q(is_reversal=True))
        if self.request.GET.get("receipted_only"):
            qs = qs.filter(Q(processed_via_envelope=True) | Q(manual_receipt=True))
        if self.request.GET.get("manual_receipt_only"):
            qs = qs.filter(manual_receipt=True)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["departments"] = Department.objects.filter(active=True, selectable=True)
        ctx["channels"] = Transaction.Channel.choices
        ctx["statuses"] = Transaction.Status.choices
        ctx["directions"] = Transaction.Direction.choices
        # The date inputs must show what's ACTUALLY being filtered on, including
        # the current-month default applied on a bare visit (see
        # default_to_current_month) — not stay blank while secretly filtering,
        # which would look like "all data" is showing when it isn't.
        from core.utils import default_to_current_month
        filters = self.request.GET.copy()
        df, dtv = default_to_current_month(self.request)
        import datetime as dt
        today = dt.date.today()
        month_start = today.replace(day=1)
        last_day = month_start - dt.timedelta(days=1)
        ctx["period_start"], ctx["period_end"] = df, dtv
        ctx["periods"] = [
            (label, start.isoformat() if start else "", end.isoformat() if end else "",
             (df, dtv) == (start, end))
            for label, start, end in (
                ("This month", month_start, today),
                ("Last month", last_day.replace(day=1), last_day),
                ("All dates", None, None))
        ]
        filters["date_from"] = df.isoformat() if df else ""
        filters["date_to"] = dtv.isoformat() if dtv else ""
        ctx["filters"] = filters
        ctx["date_default_applied"] = not self.request.GET
        from statements.models import BankAccount
        from django.contrib.auth.models import User
        ctx["bank_accounts"] = BankAccount.objects.filter(active=True).order_by("name")
        ctx["importers"] = (User.objects.filter(statementimport__isnull=False)
                           .distinct().order_by("username"))
        # summary stats for the filtered set (header cards)
        from django.db.models import Sum, Count, Q as _Q
        qs = self.object_list
        signed = Transaction.signed_cash_case()
        agg = qs.aggregate(
            credits=Sum(signed, filter=_Q(direction="CREDIT")),
            debits=Sum(signed, filter=_Q(direction="DEBIT")),
            unallocated=Count("id", filter=_Q(department__isnull=True, has_vouchers=False, is_reversal=False,
                                              is_reversed=False, excluded_from_income=False)),
            review=Count("id", filter=_Q(allocation_status="REVIEW")),
            # Held money is not "in review" — the rules allocated it
            # confidently and the confirmation setting kept it back. It was
            # counted in neither card, so it sat here looking settled.
            held=Count("id", filter=_Q(confirmed=False)),
            held_total=Sum("amount", filter=_Q(confirmed=False)))
        ctx["sum_credits"] = agg["credits"] or 0
        ctx["sum_debits"] = -(agg["debits"] or 0)
        ctx["sum_net"] = ctx["sum_credits"] - ctx["sum_debits"]
        ctx["sum_count"] = ctx["paginator"].count
        ctx["unallocated_count"] = agg["unallocated"]
        ctx["sum_review"] = agg["review"] or 0
        ctx["sum_held"] = agg["held"] or 0
        ctx["sum_held_total"] = agg["held_total"] or 0
        ctx["has_filters"] = any(self.request.GET.get(k) for k in
                                 ("q", "channel", "status", "department",
                                  "date_from", "date_to", "direction", "amount_min",
                                  "amount_max", "member", "bank_account", "imported_by",
                                  "reversed_only", "receipted_only", "manual_receipt_only"))
        # Fetch the audit links only for this page, in one query for all
        # linked bank lines. A split payment must still only occupy one row.
        linked = {t.pk: t for t in ctx["transactions"] if t.has_vouchers}
        if linked:
            for t in linked.values():
                t.vouchers = []
            for voucher in Expense.objects.filter(bank_transaction_id__in=linked).values(
                    "pk", "voucher_no", "bank_transaction_id", "department__name"):
                linked[voucher["bank_transaction_id"]].vouchers.append(voucher)
        ctx["sort"] = "oldest" if filters.get("sort") == "oldest" else "newest"
        ctx["running_balances"] = self._running_balances(
            ctx["transactions"], qs, first_chronological=(
                not ctx["page_obj"].has_previous() if ctx["sort"] == "oldest"
                else not ctx["page_obj"].has_next()))
        return ctx

    def _running_balances(self, page_items, filtered_qs, *, first_chronological=False):
        """Balance after each transaction on the current page, computed
        chronologically (oldest to newest) and scoped to whatever filters
        are currently applied — so filtering to one fund shows that fund's
        own running balance, not the whole church's.

        Every row is signed by the CANONICAL Transaction.signed_cash_case /
        signed_cash_amount definition: a reversal cancels its original's sign,
        and a manually-receipted bank row contributes
        ZERO — its cash lives on its envelope counterpart, and counting both
        halves of that pair was inflating the running balance by every
        manually-receipted amount (the memo row stays visible, badged, so the
        audit trail is intact).

        Only ever queries the current page's rows plus one aggregate for
        "everything before this page" — never the full, unbounded history —
        so this stays cheap regardless of how many transactions exist."""
        page_list = list(page_items)
        if not page_list:
            return {}
        chrono = sorted(page_list, key=lambda t: (t.date, t.id))
        earliest = chrono[0]

        opening = Decimal(0)
        if not first_chronological:
            opening = filtered_qs.filter(
                Q(date__lt=earliest.date)
                | Q(date=earliest.date, id__lt=earliest.id)).signed_cash_total()

        balances = {}
        running = opening
        for t in chrono:
            running += t.signed_cash_amount
            balances[t.id] = running
        return balances


class PendingReceiptView(ReadAccessMixin, View):
    """Credits pending receipt, on screen — not just as a download.

    Same data, same order and the same idea of "duplicate" as the Excel/PDF
    downloads and the PDF the Telegram bot sends (`pending_receipt_rows` /
    `duplicate_name_flags` in giving.services.pending_receipt — one function
    each, read by all four surfaces, so none of them can quietly disagree).
    Sorted by name by default so the same giver's entries sit together, with
    any name that appears more than once highlighted — someone paying twice
    for the same thing, or a name recorded two slightly different ways, is
    exactly the kind of thing that's obvious at a glance and easy to miss
    reading top to bottom by date. "Same name" is order-insensitive
    (`members.models.name_key`), the same test the system already uses for
    member matching.
    """
    template_name = "giving/pending_receipt.html"

    def get(self, request):
        from members.models import name_key
        from giving.services.pending_receipt import (duplicate_name_flags,
                                                     pending_receipt_rows)

        raw_rows = pending_receipt_rows()          # already name-sorted
        dup_flags = duplicate_name_flags(raw_rows)
        sort = request.GET.get("sort") or "name"

        rows = []
        for (date, phone, name, amount, fund, reference, mpesa_ref), is_dup \
                in zip(raw_rows, dup_flags):
            rows.append({
                "date": date, "phone": phone, "name": name, "amount": amount,
                "fund": fund, "reference": reference, "mpesa_ref": mpesa_ref,
                "name_key": name_key(name or ""), "is_duplicate_name": is_dup,
                # What a reader sorts by is the name in front of them, not the
                # order-insensitive key used to match two spellings together.
                "sort_name": (name or "").strip().upper() or "~",
            })

        if sort == "date":
            rows.sort(key=lambda r: (r["date"], r["sort_name"]))
        elif sort == "amount":
            rows.sort(key=lambda r: -r["amount"])
        elif sort == "fund":
            rows.sort(key=lambda r: (r["fund"] or "", r["sort_name"]))
        else:
            sort = "name"   # rows are already in this order; re-sort is a no-op,
                            # kept explicit so a stable sort always holds even if
                            # pending_receipt_rows' own order ever changes

        # When sorted by name the same giver's rows sit together, so mark where
        # each new giver starts and how many rows/how much they account for.
        # A flat list of 80+ highlighted rows is hard to work through; reading
        # it as one block per giver is what a treasurer is actually doing.
        if sort == "name":
            for i, r in enumerate(rows):
                prev = rows[i - 1]["name_key"] if i else None
                r["group_start"] = r["name_key"] != prev
            for r in rows:
                if r["group_start"]:
                    same = [x for x in rows if x["name_key"] == r["name_key"]]
                    r["group_count"] = len(same)
                    r["group_total"] = sum((x["amount"] for x in same), Decimal(0))
        else:
            for r in rows:
                r["group_start"] = False

        total = sum((r["amount"] for r in rows), Decimal(0))
        duplicate_names = len({r["name_key"] for r in rows if r["is_duplicate_name"]})

        return render(request, self.template_name, {
            "rows": rows, "sort": sort, "total": total,
            "count": len(rows), "duplicate_names": duplicate_names,
            "distinct_givers": len({r["name_key"] for r in rows if r["name_key"]}),
        })


class QueueSearchMixin:
    """Filter before pagination so a bank reference can be found on any page."""
    def search_queue(self, rows):
        term = self.request.GET.get("q", "").strip()[:100]
        if not term:
            return rows
        match = (Q(reference__icontains=term) | Q(core_ref__icontains=term)
                 | Q(mpesa_ref__icontains=term) | Q(bank_receipt__icontains=term)
                 | Q(raw_narration__icontains=term) | Q(payer_name__icontains=term)
                 | Q(payer_phone__icontains=term) | Q(bank_account__name__icontains=term))
        number = term.replace(",", "")
        if number.replace(".", "", 1).isdecimal() and len(number) <= 13:
            match |= Q(amount=Decimal(number))
        return rows.filter(match)

    def get_context_data(self, **kwargs):
        from django.db.models import Sum
        ctx = super().get_context_data(**kwargs)
        ctx["queue_search"] = self.request.GET.get("q", "").strip()[:100]
        ctx["queue_count"] = ctx["paginator"].count
        ctx["queue_amount"] = self.object_list.aggregate(total=Sum("amount"))["total"] or 0
        return ctx


class ReviewQueueView(ReadAccessMixin, QueueSearchMixin, ListView):
    template_name = "giving/queue.html"
    context_object_name = "items"
    paginate_by = 25

    def get_queryset(self):
        # Only credits (giving) awaiting allocation belong here; bank debits with a
        # REVIEW status are handled in the separate bank-debit queue. Anything
        # already receipted (system envelope) or marked as a manual paper receipt
        # is handled and must not appear here.
        return self.search_queue(Transaction.objects.filter(Transaction.review_credits())
                                 .select_related("member", "bank_account").order_by("date", "id"))

    def get_context_data(self, **kwargs):
        from core import roles
        from departments.models import DevelopmentGroup
        from giving.models import SplitFund
        ctx = super().get_context_data(**kwargs)
        ctx["departments"] = Department.objects.filter(active=True, selectable=True)
        ctx["split_funds"] = SplitFund.objects.filter(active=True).order_by("name")
        ctx["dev_groups"] = DevelopmentGroup.objects.filter(active=True).order_by("number")
        # item 5: gifts in the ledger that still need a fund but aren't in the queue
        ctx["unallocated_in_ledger"] = FetchUnallocatedView.pending_qs().count()
        ctx["can_resolve_credit"] = roles.can_allocate(self.request.user)
        ctx["can_resolve_debit"] = roles.can_classify_debits(self.request.user)
        if ctx["can_resolve_credit"] and ctx["items"]:
            from .views_narration import suggest_for_page
            suggest_for_page(ctx["items"])
            from cashbook.models import PettyCashBankDeposit
            from collections import defaultdict
            from core.models import blocked_reasons
            credits = [t for t in ctx["items"] if t.channel == Transaction.Channel.BANK
                       and t.confirmed and not t.department_id and not t.excluded_from_income
                       and not t.split_of_id]
            if not credits:
                return ctx
            candidates = list(PettyCashBankDeposit.objects.filter(
                bank_transaction=None, amount__in={t.amount for t in credits},
                date__lte=max(t.date for t in credits)))
            locks = blocked_reasons((d.date for d in candidates), check_sabbath=False)
            deposits = defaultdict(list)
            for dep in candidates:
                dep.locked = dep.date in locks
                deposits[dep.amount].append(dep)
            for t in credits:
                t.petty_candidates = [d for d in deposits[t.amount] if d.date <= t.date]
        return ctx


class NamelessGiftQueueView(DataEntryRequiredMixin, View):
    """Bank credits that settled without a usable giver name.

    Typical source: STK Push from another site — the Co-op credit arrives with
    a purpose code (``DEVGR21``) where the name should be, and a phone that is
    not on the register. Matching refuses to invent a member from that code;
    this queue is where a treasurer links the gift to the right person, one at
    a time or in bulk — or leaves selected rows as they are.
    """
    template_name = "giving/nameless_queue.html"
    paginate_by = 50

    def get(self, request):
        from django.core.paginator import Paginator
        from django.db.models import Count, Sum
        from giving.services.nameless import nameless_gifts_qs
        qs = nameless_gifts_qs()
        agg = qs.aggregate(n=Count("id"), total=Sum("amount"))
        page = Paginator(qs, self.paginate_by).get_page(request.GET.get("page"))
        return render(request, self.template_name, {
            "items": page, "page_obj": page, "is_paginated": page.has_other_pages(),
            "queue_count": agg["n"] or 0,
            "queue_amount": agg["total"] or 0,
        })

    def post(self, request):
        from giving.services.nameless import (
            leave_as_is, link_to_member, nameless_gifts_qs)
        from members.models import Member
        ids = request.POST.getlist("ids")
        action = (request.POST.get("action") or "link").strip()
        if not ids:
            messages.info(request, "No gifts were selected.")
            return redirect("nameless_queue")
        allowed = {t.pk: t for t in nameless_gifts_qs().filter(pk__in=ids)}

        if action == "leave":
            left = 0
            for pk in ids:
                try:
                    pk = int(pk)
                except (TypeError, ValueError):
                    continue
                txn = allowed.get(pk)
                if txn and leave_as_is(txn):
                    left += 1
            if left:
                messages.success(
                    request,
                    f"Left {left} entr{'ies' if left != 1 else 'y'} as they are "
                    f"(removed from this queue, still unlinked).")
            else:
                messages.warning(request, "Nothing was updated.")
            return redirect("nameless_queue")

        if action == "create":
            from members.services.matching import is_person_name, match_or_create_member
            name = (request.POST.get("new_name") or "").strip()
            phone = (request.POST.get("new_phone") or "").strip()
            if not is_person_name(name):
                messages.error(request, "Enter a real person’s name to create a member.")
                return redirect("nameless_queue")
            member, _outcome = match_or_create_member(name, phone)
            if member is None:
                messages.error(request, "Could not create that member.")
                return redirect("nameless_queue")
            linked = 0
            for pk in ids:
                try:
                    pk = int(pk)
                except (TypeError, ValueError):
                    continue
                txn = allowed.get(pk)
                if txn and link_to_member(txn, member):
                    linked += 1
                    try:
                        from pledges.services.matching import resync_contribution_pledges
                        resync_contribution_pledges(txn)
                    except Exception:
                        from core.utils import log_exception as _lx; _lx('giving/views.py')
            if linked:
                messages.success(
                    request,
                    f"Created {member.name} and linked {linked} gift"
                    f"{'s' if linked != 1 else ''}.")
            else:
                messages.warning(request, f"Member {member.name} is ready, but "
                                          f"nothing in the selection was linked.")
            return redirect("nameless_queue")

        raw_member = (request.POST.get("member") or "").strip()
        member = Member.objects.filter(pk=raw_member).first() if raw_member.isdigit() else None
        if not member:
            messages.error(request, "Choose the member these gifts belong to, "
                                    "or use Create member.")
            return redirect("nameless_queue")
        linked = 0
        for pk in ids:
            try:
                pk = int(pk)
            except (TypeError, ValueError):
                continue
            txn = allowed.get(pk)
            if txn and link_to_member(txn, member):
                linked += 1
                try:
                    from pledges.services.matching import resync_contribution_pledges
                    resync_contribution_pledges(txn)
                except Exception:
                    from core.utils import log_exception as _lx; _lx('giving/views.py')
        if linked:
            messages.success(request,
                f"Linked {linked} gift{'s' if linked != 1 else ''} to {member.name}.")
        else:
            messages.warning(request, "Nothing was linked — those rows may already "
                                      "have a member, or were not in this queue.")
        return redirect("nameless_queue")


class RunRulesOnQueueView(AllocateRequiredMixin, View):
    """Re-run allocation rules over the items still in the review queue, so rules
    added after an import can clear matching items without re-importing the file."""

    def post(self, request):
        from giving.services.allocation import reallocate_pending
        r = reallocate_pending()
        if r["scanned"] == 0:
            messages.info(request, "The review queue is empty — nothing to allocate.")
        elif r["allocated"]:
            msg = (f"Allocated {r['allocated']} of {r['scanned']} item(s) using the "
                   f"current rules. {r['remaining']} still need attention.")
            extra = []
            if r["skipped_locked"]:
                extra.append(f"{r['skipped_locked']} in a locked period were skipped")
            if r["skipped_split"]:
                extra.append(f"{r['skipped_split']} split-fund match(es) could not be expanded")
            if extra:
                msg += " (" + "; ".join(extra) + ")."
            messages.success(request, msg)
        else:
            note = ""
            if r["skipped_locked"]:
                note = f" {r['skipped_locked']} were in a locked period."
            messages.info(request, "No queued items matched the current rules — "
                                   "check the rule reference and match type." + note)
        return redirect("queue")


def _bulk_posting_failed(request, destination):
    from core.utils import log_exception
    log_exception("bulk receipt posting")
    messages.error(request, "The ledger could not be updated. This batch was rolled back.")
    return redirect(destination)


class BulkAllocateView(AllocateRequiredMixin, View):
    """Allocate several review-queue contributions in one action.

    Two modes:
      * Shared fund — ``department`` (+ optional ``dev_group``) applies to every
        checked row (legacy bulk bar).
      * Per-row picks — parallel ``pick_dept`` / ``pick_grp`` lists (same order
        as ``txn``), so each card can keep its own fund/group across a refresh.
    """

    def post(self, request):
        try:
            with db_tx.atomic():
                return self._allocate(request)
        except BulkPostingError:
            if request.headers.get("Accept") == "application/json":
                from django.http import JsonResponse
                from core.utils import log_exception
                log_exception("bulk receipt posting")
                return JsonResponse({"allocated": [], "message": "Ledger update failed. The batch was rolled back."}, status=409)
            return _bulk_posting_failed(request, "queue")

    def _allocate(self, request):
        from departments.models import DevelopmentGroup
        from giving.models import SplitFund
        ids = request.POST.getlist("txn")
        pick_depts = request.POST.getlist("pick_dept")
        pick_grps = request.POST.getlist("pick_grp")
        raw_dept = request.POST.get("department", "")
        if not ids or any(not value.isdecimal() or len(value) > 18 for value in ids):
            msg = "Select at least one valid contribution to allocate."
            if request.headers.get("Accept") == "application/json":
                from django.http import JsonResponse
                return JsonResponse({"allocated": [], "message": msg}, status=400)
            messages.error(request, msg)
            return redirect("queue")

        base = {t.pk: t for t in Transaction.objects.select_for_update().filter(
            Transaction.review_credits(), id__in=ids).order_by("pk")}

        # Per-row mode when the form posted a pick for every selected id.
        use_picks = (len(pick_depts) == len(ids)
                     and any((d or "").strip() for d in pick_depts))

        # Look every fund, split and group up ONCE. Resolving them inside the
        # per-row loop cost two queries per contribution on top of the save.
        targets = {v.strip() for v in (pick_depts if use_picks else [raw_dept])}
        group_ids = pick_grps if use_picks else [request.POST.get("dev_group", "")]
        def numeric(values):
            return [int(v) for v in values if v.isdecimal() and len(v) < 19]
        depts = {str(d.pk): d for d in Department.objects.filter(
            pk__in=numeric(targets), active=True, selectable=True)}
        groups = {str(g.pk): g for g in DevelopmentGroup.objects.filter(
            pk__in=numeric(group_ids), active=True)}
        splits = {f"sf:{sf.pk}": sf for sf in SplitFund.objects.filter(
            pk__in=numeric(v[3:] for v in targets if v.startswith("sf:")), active=True)}
        now = timezone.now()
        pending = []      # plain fund allocations, saved together at the end
        done = set()
        from core.models import blocked_reasons
        locked_dates = blocked_reasons((t.date for t in base.values()),
                                       check_sabbath=False)
        locked_skipped = []

        def _apply_one(txn, raw, grp_raw):
            if not txn or not raw or txn.pk in done:
                return False
            if txn.date in locked_dates:
                if txn.pk not in locked_skipped:
                    locked_skipped.append(txn.pk)
                return False
            if raw.startswith("sf:"):
                sf = splits.get(raw)
                if not sf:
                    return False
                try:
                    parts = [(d, amt, None) for d, amt in sf.allocation_parts(txn.amount)]
                    txn.split_into(parts, user=request.user, allow_single=True)
                except (ValueError, ArithmeticError, ValidationError):
                    return False
                txn.claimed_by = request.user
                txn.claimed_at = now
                txn.save(update_fields=["claimed_by", "claimed_at"])
                done.add(txn.pk)
                return True
            dept = depts.get(raw.strip())
            if not dept:
                return False
            grp = None
            if dept.category == Department.Category.DEVELOPMENT and grp_raw:
                grp = groups.get(str(grp_raw).strip())
                if not grp:
                    return False
            txn.department = dept
            txn.dev_group = grp
            txn.allocation_status = Transaction.Status.MANUAL
            txn.claimed_by = request.user
            txn.claimed_at = now
            pending.append(txn)
            done.add(txn.pk)
            return True

        def _flush():
            Transaction.bulk_save_changed(
                pending, ("department", "dev_group", "allocation_status",
                          "claimed_by", "claimed_at"),
                user=request.user, reason="Allocated from review queue")

        shared_grp = request.POST.get("dev_group") or ""
        for i, raw_id in enumerate(ids):
            target = pick_depts[i].strip() if use_picks else raw_dept
            group = (pick_grps[i] if i < len(pick_grps) else "") if use_picks else shared_grp
            _apply_one(base.get(int(raw_id)), target, group)
        _flush()
        n = len(done)
        if n:
            msg = f"Allocated {n} contribution(s)" + (" from your saved picks." if use_picks else ".")
        elif not raw_dept and not use_picks:
            msg = "Choose a fund for the selection, or set a fund on each row."
        else:
            msg = "No matching contributions to allocate."
        if locked_skipped:
            msg += f" {len(locked_skipped)} left in review because their period is locked."
        if n and n + len(locked_skipped) < len(set(ids)):
            msg += " Some rows changed or have no valid fund. Refresh to check them."
        if request.headers.get("Accept") == "application/json":
            from django.http import JsonResponse
            return JsonResponse({"allocated": sorted(done), "message": msg})
        (messages.success if n else messages.warning)(request, msg)
        return redirect("queue")


class QueueInquirySmsEditView(AllocateRequiredMixin, View):
    """Edit the review-queue inquiry SMS wording and treasurer callback number."""
    template_name = "giving/queue_inquiry_sms.html"

    def get(self, request):
        from core.models import SiteConfig
        from giving.services.queue_inquiry import build_inquiry_text

        cfg = SiteConfig.get()
        sample = Transaction(
            amount=Decimal("1500"),
            date=timezone.localdate(),
            reference="SAMPLE123",
            payer_name="SAMPLE GIVER",
            payer_phone="254700000000",
        )
        return render(request, self.template_name, {
            "phone": cfg.queue_inquiry_phone or "",
            "template": cfg.queue_inquiry_sms_template or "",
            "preview": build_inquiry_text(sample, cfg),
            "sms_enabled": cfg.sms_active,
        })

    def post(self, request):
        from core.models import SiteConfig

        cfg = SiteConfig.get()
        cfg.queue_inquiry_phone = (request.POST.get("queue_inquiry_phone") or "").strip()
        cfg.queue_inquiry_sms_template = (
            request.POST.get("queue_inquiry_sms_template") or "").strip()
        cfg.save(update_fields=[
            "queue_inquiry_phone", "queue_inquiry_sms_template", "updated_at"])
        messages.success(request, "Queue inquiry SMS saved.")
        return redirect("queue_inquiry_sms")


class QueueInquirySmsSendView(AllocateRequiredMixin, View):
    """Text selected review-queue gifts asking for the purpose of the payment."""

    def post(self, request):
        from core.models import SiteConfig
        from giving.services.queue_inquiry import send_inquiry_sms

        ids = request.POST.getlist("txn")
        if not ids:
            messages.error(request, "Select at least one contribution to inquire about.")
            return redirect("queue")
        cfg = SiteConfig.get()
        if not (cfg.queue_inquiry_phone or "").strip():
            messages.error(
                request,
                "Set the treasurer callback number on the inquiry SMS page first.")
            return redirect("queue_inquiry_sms")
        txns = list(Transaction.objects.filter(
            id__in=ids, allocation_status=Transaction.Status.REVIEW,
            direction=Transaction.Direction.CREDIT,
            processed_via_envelope=False, manual_receipt=False,
        ).select_related("member"))
        sent = failed = skipped = 0
        for txn in txns:
            log, reason = send_inquiry_sms(txn, cfg)
            if reason:
                skipped += 1
                continue
            if log and log.status == log.Status.SENT:
                sent += 1
            elif log and log.status == log.Status.DISABLED:
                skipped += 1
            else:
                failed += 1
        parts = []
        if sent:
            parts.append(f"Sent {sent}")
        if failed:
            parts.append(f"{failed} failed")
        if skipped:
            parts.append(f"{skipped} skipped (no phone or SMS off)")
        if parts:
            messages.success(request, "Inquiry SMS: " + "; ".join(parts) + ".")
        else:
            messages.info(request, "No inquiry SMS was sent.")
        return redirect("queue")


def _unlocked_transactions(rows):
    """Filter a mixed queue or import batch by the actual posting dates."""
    from core.models import blocked_reasons
    locked = blocked_reasons((t.date for t in rows), check_sabbath=False)
    return [t for t in rows if t.date not in locked]


class FetchUnallocatedView(AllocateRequiredMixin, View):
    """Item 5: pull credits that still need a fund — sitting in the ledger without
    a department but not currently in the review queue — into the queue so they
    can be allocated. A contribution can fall out of REVIEW (e.g. imported already
    'confirmed' but with no fund); this gathers them back for allocation."""

    @staticmethod
    def pending_qs():
        return Transaction.objects.filter(
            direction=Transaction.Direction.CREDIT, department__isnull=True,
            processed_via_envelope=False, manual_receipt=False,
            is_reversal=False, is_reversed=False,
            excluded_from_income=False).exclude(
            allocation_status=Transaction.Status.REVIEW)

    @db_tx.atomic
    def post(self, request):
        rows = list(self.pending_qs().select_for_update().only("pk", "date"))
        pending = _unlocked_transactions(rows)
        if len(rows) != len(pending):
            messages.warning(request, "Contributions in locked periods were left unchanged.")
        n = self.pending_qs().filter(pk__in=[t.pk for t in pending]).update(
            allocation_status=Transaction.Status.REVIEW)
        if n:
            messages.success(request,
                f"Fetched {n} unallocated contribution(s) from the ledger into the queue.")
        else:
            messages.info(request, "No unallocated contributions found in the ledger.")
        return redirect("queue")


class ClaimResolveView(AllocateRequiredMixin, View):
    """Claim + resolve a review item; optionally remember the rule."""

    def post(self, request, pk):
        pending = Transaction.objects.filter(Transaction.review_credits())
        kind = request.POST.get("kind")
        if kind == "petty_to_bank":
            return self._petty_to_bank(request, pending, pk)

        try:
            with db_tx.atomic():
                txn = get_object_or_404(pending.select_for_update(), pk=pk)
                if _block_if_locked(request, txn.date):
                    return redirect("queue")
                if kind == "banking":
                    return self._banking(request, txn)
                return self._allocate(request, txn, pending)
        except BulkPostingError:
            return _bulk_posting_failed(request, "queue")

    def _allocate(self, request, txn, pending):

        # --- split allocation: one bank gift meant for several funds ---
        if request.POST.get("split") == "1":
            from departments.models import Department as _D, DevelopmentGroup as _G
            from giving.models import SplitFund as _SF
            from decimal import Decimal as _Dec
            parts = []
            grps = request.POST.getlist("split_grp")
            for n, (d_id, amt) in enumerate(zip(request.POST.getlist("split_dept"),
                                                request.POST.getlist("split_amount"))):
                if not d_id or not str(amt).strip():
                    continue
                # a split-fund target sub-divides this part across its components
                if str(d_id).startswith("sf:"):
                    sf = _SF.objects.filter(pk=d_id[3:], active=True).first()
                    if not sf:
                        continue
                    try:
                        row_amt = _Dec(str(amt))
                    except (ArithmeticError, ValueError):
                        continue
                    try:
                        for sub_d, sub_amt in sf.allocation_parts(row_amt):
                            parts.append((sub_d, sub_amt, None))
                    except ValidationError as e:
                        messages.error(request, f"Could not split: {' '.join(e.messages)}")
                        return redirect("queue")
                    continue
                d = _D.objects.filter(pk=d_id, active=True).first()
                if not d:
                    continue
                grp = None
                if d.category == Department.Category.DEVELOPMENT and n < len(grps) and grps[n]:
                    grp = _G.objects.filter(pk=grps[n]).first()
                parts.append((d, amt, grp))
            try:
                txn.split_into(parts, user=request.user)
            except (ValueError, ArithmeticError) as e:
                messages.error(request, f"Could not split: {e}")
                return redirect("queue")
            txn.claimed_by = request.user
            txn.claimed_at = timezone.now()
            txn.save(update_fields=["claimed_by", "claimed_at"])
            messages.success(request,
                f"Split across {len(parts)} funds: " +
                ", ".join(f"{d.name} {a}" for d, a, _ in parts) + ".")
            return redirect("queue")

        # --- split fund (e.g. Combined Offering = 50% Trust + 50% Local) ---
        raw_dept = request.POST.get("department", "")
        if raw_dept.startswith("sf:"):
            from giving.models import SplitFund
            sf = SplitFund.objects.filter(pk=raw_dept[3:], active=True).first()
            if not sf:
                messages.error(request, "That split fund is no longer available.")
                return redirect("queue")
            try:
                parts = [(d, amt, None) for d, amt in sf.allocation_parts(txn.amount)]
                txn.split_into(parts, user=request.user, allow_single=True)
            except (ValueError, ArithmeticError, ValidationError) as e:
                messages.error(request, f"Could not split: {e}")
                return redirect("queue")
            txn.claimed_by = request.user
            txn.claimed_at = timezone.now()
            txn.save(update_fields=["claimed_by", "claimed_at"])
            if request.POST.get("remember_rule") and txn.reference:
                ref = normalize_reference(txn.reference)
                AllocationRule.objects.update_or_create(
                    reference=ref,
                    defaults={"split_fund": sf, "department": None,
                              "source": AllocationRule.Source.LEARNED})
            messages.success(request,
                f"Allocated to {sf.name} — split into " +
                ", ".join(f"{d.name} {a}" for d, a, _ in parts) +
                ". The trust portion is queued for receipting.")
            return redirect("queue")

        form = QueueResolveForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Pick a fund to allocate to.")
            return redirect("queue")

        dept = form.cleaned_data["department"]
        txn.department = dept
        if dept.category == Department.Category.DEVELOPMENT and request.POST.get("dev_group"):
            from departments.models import DevelopmentGroup as _G
            txn.dev_group = _G.objects.filter(pk=request.POST["dev_group"]).first()
        txn.allocation_status = Transaction.Status.MANUAL
        txn.claimed_by = request.user
        txn.claimed_at = timezone.now()
        txn.save()

        resolved_similar = 0
        if form.cleaned_data["remember_rule"] and txn.reference:
            ref = normalize_reference(txn.reference)
            AllocationRule.objects.update_or_create(
                reference=ref,
                defaults={"department": dept, "split_fund": None,
                          "source": AllocationRule.Source.LEARNED},
            )
            # A learned rule may span a year boundary. Apply it only to open
            # credits and keep their history and journal postings in sync.
            similar = list(pending.select_for_update().filter(
                reference__iexact=txn.reference).exclude(pk=txn.pk).order_by("pk"))
            eligible = _unlocked_transactions(similar)
            if len(eligible) != len(similar):
                messages.warning(request, "Similar contributions in locked periods were left unchanged.")
            for other in eligible:
                other.department = dept
                other.allocation_status = Transaction.Status.LEARNED
            resolved_similar = Transaction.bulk_save_changed(
                eligible, ["department", "allocation_status"], user=request.user,
                reason="Applied a learned allocation rule")

        msg = f"Allocated to {dept.name}."
        if resolved_similar:
            msg += f" Rule applied to {resolved_similar} similar item(s)."
        messages.success(request, msg)
        return redirect("queue")

    @staticmethod
    def _can_bank(txn):
        return (txn.channel == Transaction.Channel.BANK and txn.confirmed
                and not txn.excluded_from_income and not txn.department_id and not txn.split_of_id
                and not txn.split_children.exists() and not hasattr(txn, "envelope")
                and not txn.envelope_lines.exists() and not hasattr(txn, "petty_bank_deposit"))

    def _banking(self, request, txn):
        """Classify the locked bank line in place. The original receipts own the income."""
        note = (request.POST.get("deposit_reference") or "").strip()
        if not self._can_bank(txn):
            messages.error(request, "Only a confirmed, unallocated bank credit can be marked as a cash deposit.")
            return redirect("queue")
        if request.POST.get("deposit_amount") != str(txn.amount):
            messages.error(request, "The deposit amount has changed. Check the bank credit again.")
            return redirect("queue")
        if len(note) > 80 or request.POST.get("verified") != "1":
            messages.error(request, "Confirm the full amount was recorded. Optional references may contain up to 80 characters.")
            return redirect("queue")
        reason = f"Cash deposit: {note}" if note else "Cash deposit already recorded"
        self._mark_bank_transfer(request, txn, reason)
        messages.success(request, f"Bank deposit of {txn.amount:,.2f} marked as already recorded. "
                         "No new income or petty-cash movement.")
        return redirect("queue")

    @staticmethod
    def _mark_bank_transfer(request, txn, reason):
        # A deposit moves existing cash. The statement credit must not post income.
        txn.is_banking = txn.excluded_from_income = True
        txn.sabbath_confirm_pending = False
        txn.member = txn.dev_group = txn.campaign = None
        txn.campaign_group = ""
        txn.attributed_via_code = False
        txn.allocation_status = Transaction.Status.MANUAL
        txn.claimed_by = request.user
        txn.claimed_at = timezone.now()
        # Preserve the bank's original narration and identifiers for reconciliation.
        txn._change_reason = reason
        txn.save(update_fields=[
            "is_banking", "excluded_from_income", "sabbath_confirm_pending",
            "member", "dev_group", "campaign", "campaign_group", "attributed_via_code",
            "allocation_status", "claimed_by", "claimed_at"])

    def _petty_to_bank(self, request, pending, pk):
        """Take the petty-float lock FIRST, then check and record inside it, so
        two deposits claimed at once can't both pass against the same float
        (recommendation #3). The lock opens the transaction the old
        ``@db_tx.atomic`` used to."""
        from cashbook.services.locks import petty_float_lock
        with petty_float_lock():
            txn = get_object_or_404(pending.select_for_update(), pk=pk,
                                    channel=Transaction.Channel.BANK)
            return self._petty_to_bank_locked(request, txn)

    def _petty_to_bank_locked(self, request, txn):
        """Link a recorded transfer, or reduce the float once for a new deposit."""
        from cashbook.models import PettyCashBankDeposit
        from cashbook.services.treasury_position import petty_balance_asof

        if _block_if_locked(request, txn.date):
            return redirect("queue")

        if not self._can_bank(txn):
            messages.error(request, "Choose a confirmed, unallocated bank credit.")
            return redirect("queue")
        choice = request.POST.get("petty_deposit", "")
        # Older one-click forms sent only the kind. Always validate a displayed
        # amount, and require it when the user picks from possible matches.
        if (choice or "deposit_amount" in request.POST) and request.POST.get("deposit_amount") != str(txn.amount):
            messages.error(request, "The credit amount changed. Review it again.")
            return redirect("queue")
        available = PettyCashBankDeposit.objects.filter(
            amount=txn.amount, date__lte=txn.date, bank_transaction=None)
        if choice and choice != "new":
            deposit = (available.select_for_update().filter(pk=choice).first()
                       if choice.isdecimal() and len(choice) <= 18 else None)
            if not deposit:
                messages.error(request, "This deposit or credit has changed. Review the match again.")
                return redirect("queue")
            if _block_if_locked(request, deposit.date):
                return redirect("queue")
            deposit.bank_transaction = txn
            deposit._change_reason = f"Linked bank credit {txn.pk}"
            deposit.save(update_fields=["bank_transaction"])
            self._mark_bank_transfer(request, txn, f"Linked petty cash deposit {deposit.pk}")
            messages.success(request, "Bank credit linked. The float was already reduced on the deposit date.")
            return redirect("queue")
        if not choice and available.exists():
            messages.warning(request, "A recorded deposit has this amount. Review it before reducing the float.")
            return redirect("queue")

        float_bal = petty_balance_asof(txn.date)
        if txn.amount > float_bal:
            messages.error(
                request,
                f"The petty-cash float on {txn.date:%d %b %Y} is only "
                f"{float_bal:,.2f} — cannot deposit {txn.amount:,.2f} to the bank.")
            return redirect("queue")

        note = (request.POST.get("description") or txn.raw_narration
                or "Excess petty cash deposited to bank")[:200]
        PettyCashBankDeposit.objects.create(
            date=txn.date, amount=txn.amount, note=note,
            bank_transaction=txn, recorded_by=request.user)
        self._mark_bank_transfer(request, txn, "Petty cash returned to bank")
        messages.success(
            request,
            f"Recorded as petty cash deposited to the bank — the float is "
            f"reduced by {txn.amount:,.2f}.")
        return redirect("queue")


class CashEntryListView(TransactionListView):
    """A focused, filterable table of cash collections (channel = CASH), so cash
    entries can be checked the same way envelopes are."""
    def get_queryset(self):
        return super().get_queryset().filter(channel="CASH",
                                             direction=Transaction.Direction.CREDIT)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["cash_only"] = True
        return ctx


class CashEntryCreate(DataEntryRequiredMixin, CreateView):
    right = "record_giving"
    model = Transaction
    form_class = CashEntryForm
    template_name = "giving/cash_form.html"
    success_url = reverse_lazy("transaction_list")

    def form_valid(self, form):
        if _block_if_locked(self.request, form.cleaned_data.get("date")):
            return redirect("cash_new")
        # H3: guard against double-entering the same collection (e.g. once by the
        # assistant and once by the treasurer). Require explicit confirmation.
        if not self.request.POST.get("confirm_duplicate") and _cash_duplicate(
                form.cleaned_data.get("date"), form.cleaned_data.get("department"),
                form.cleaned_data.get("amount"), form.cleaned_data.get("payer_name")):
            messages.warning(self.request,
                "A cash entry for this fund, date and amount already exists. If this is a "
                "separate collection, tick \u201cThis is not a duplicate\u201d and save again.")
            ctx = self.get_context_data(form=form)
            ctx["duplicate_warning"] = True
            return self.render_to_response(ctx)
        split = form.split_fund
        if split:
            base = form.save(commit=False)
            from core.utils import sabbath_of as _sof
            _svc = _sof(base.date) if base.date else None
            try:
                parts = split.allocation_parts(base.amount)
            except ValidationError as e:
                form.add_error(None, e)
                return self.form_invalid(form)
            with db_tx.atomic():
                for dept, amt in parts:
                    Transaction.objects.create(
                        date=base.date, channel=base.channel,
                        direction=Transaction.Direction.CREDIT,
                        allocation_status=Transaction.Status.MANUAL,
                        sabbath_week=sabbath_week_of(base.date),
                        service_sabbath=_svc,
                        amount=amt, department=dept, member=base.member,
                        reference=base.reference, payer_name=base.payer_name)
            messages.success(self.request, f"Entry recorded and split across {split.name}.")
            return redirect(self.success_url)
        txn = form.save(commit=False)
        txn.direction = Transaction.Direction.CREDIT
        txn.allocation_status = Transaction.Status.MANUAL
        txn.sabbath_week = sabbath_week_of(txn.date)
        # the treasurer dated this cash to a specific Sabbath; honour it directly
        # rather than rolling a "closed" Sabbath forward (that roll is for bank
        # gifts that physically arrive after a Sabbath, not counted cash).
        from core.utils import sabbath_of as _sof
        if txn.date and txn.service_sabbath is None:
            txn.service_sabbath = _sof(txn.date)
        txn.save()
        # offer/apply a pledge match if this giver has an active pledge
        try:
            from pledges.services.matching import handle_new_contribution
            note = handle_new_contribution(txn, user=self.request.user)
        except Exception:
            from core.utils import log_exception as _lx; _lx('giving/views.py')
            note = None
        if note:
            messages.success(self.request, f"Entry recorded — {note}.")
        else:
            messages.success(self.request, "Entry recorded.")
        return redirect(self.success_url)


class RuleListView(DataEntryRequiredMixin, ListView):
    right = "manage_rules"
    model = AllocationRule
    template_name = "giving/rule_list.html"
    context_object_name = "rules"
    paginate_by = 50

    def get_queryset(self):
        view = self.request.GET.get("view", "active")
        qs = (AllocationRule.objects.select_related("department", "split_fund")
              .order_by("reference", "id"))
        if view == "archived":
            qs = qs.filter(archived=True)
        elif view == "expired":
            import datetime as _d
            qs = qs.filter(archived=False, valid_to__lt=_d.date.today())
        else:  # active = not archived
            qs = qs.filter(archived=False)
        return qs

    def get_context_data(self, **kwargs):
        import datetime as _d
        ctx = super().get_context_data(**kwargs)
        ctx["form"] = RuleForm()
        ctx["view"] = self.request.GET.get("view", "active")
        ctx["archived_count"] = AllocationRule.objects.filter(archived=True).count()
        ctx["expired_count"] = AllocationRule.objects.filter(
            archived=False, valid_to__lt=_d.date.today()).count()
        ctx["today"] = _d.date.today()
        return ctx


class RuleCreateView(DataEntryRequiredMixin, CreateView):
    right = "manage_rules"
    model = AllocationRule
    form_class = RuleForm
    template_name = "giving/rule_form.html"
    success_url = reverse_lazy("rule_list")

    def form_valid(self, form):
        form.instance.reference = normalize_reference(form.instance.reference)
        messages.success(self.request, "Rule saved.")
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, "That reference already has a rule.")
        return redirect("rule_list")


class RuleDeleteView(TreasurerRequiredMixin, View):
    right = "manage_rules"
    def post(self, request, pk):
        from django.shortcuts import get_object_or_404
        rule = get_object_or_404(AllocationRule, pk=pk)
        ref = rule.reference
        rule.delete()
        messages.success(request, f"Deleted allocation rule “{ref}”.")
        return redirect("rule_list")

    def get(self, request, *args, **kwargs):
        return self.post(request, *args, **kwargs)


from django.views.generic import UpdateView
from .forms import TransactionEditForm


def _locked_split(request, siblings):
    """An edited split can have posting dates on both sides of the close."""
    from core.models import blocked_reasons
    blocked = blocked_reasons((t.date for t in siblings), check_sabbath=False)
    if blocked:
        messages.error(request, next(iter(blocked.values())))
    return bool(blocked)


class TransactionUpdateView(DataEntryRequiredMixin, UpdateView):
    model = Transaction
    form_class = TransactionEditForm
    template_name = "giving/transaction_form.html"

    def get_success_url(self):
        return reverse_lazy("transaction_list")

    def form_valid(self, form):
        # M6: block if either the original or the new date falls in a locked period
        original = type(self.object).objects.filter(pk=self.object.pk).values_list(
            "date", flat=True).first()
        if _block_if_locked(self.request, form.instance.date) or \
           (original and _block_if_locked(self.request, original)):
            return redirect("transaction_list")
        from loans.services.corrections import transaction_edit_refusal
        refusal = (_expense_refund_refusal(self.object)
                   or transaction_edit_refusal(self.object, form.changed_data))
        if refusal:
            messages.error(self.request, refusal)
            return redirect("transaction_list")
        # did the "manual receipt" box change on this save? (reversible both ways)
        changed_manual = "manual_receipt" in form.changed_data
        if changed_manual and _locked_split(self.request, form.instance.split_siblings()):
            return redirect("transaction_list")
        new_value = form.instance.manual_receipt
        response = super().form_valid(form)
        # Keep pledge payment links honest after a manual edit (reallocate,
        # reassign member). The post_save signal also does this; calling it
        # here means the redirect-to-list path cannot miss an on_commit hook.
        try:
            from pledges.services.matching import resync_contribution_pledges
            resync_contribution_pledges(self.object)
        except Exception:
            from core.utils import log_exception as _lx; _lx('giving/views.py')
        if changed_manual:
            # marking on: pull it (and split siblings) out of the queues so it
            # isn't receipted again. Un-marking: clear the flag on the whole gift
            # so it becomes eligible for a system receipt once more.
            n = self.object.mark_manual_receipt(value=new_value, cascade_split=True)
            if new_value and n > 1:
                messages.success(self.request,
                    f"Marked {n} split parts as manual receipts and cleared them "
                    f"from the queue.")
            elif new_value:
                messages.success(self.request, "Marked as a manual receipt.")
            else:
                messages.success(self.request,
                    "Manual-receipt mark removed — this contribution can be receipted again.")
        else:
            messages.success(self.request, "Entry updated.")
        from core.models import reconciled_period_warning
        warn = reconciled_period_warning(self.object.date)
        if warn:
            messages.warning(self.request, warn)
        return response


# ---- Bank-statement debit handling ----
from cashbook.models import Expense


def _float_fund():
    fund, _ = Department.objects.get_or_create(
        name="Float / Cash on hand",
        defaults=dict(fund_type=Department.FundType.LOCAL,
                      category=Department.Category.HOLDING))
    return fund


def _dept_from_post(request, field="department"):
    """Look up a Department from a POST field, tolerating a blank/missing value
    (an empty '— fund —' option, or a hidden field the JS never revealed) rather
    than letting Department.objects.filter(pk='') raise a ValueError."""
    raw = (request.POST.get(field) or "").strip()
    if not raw:
        return None
    if not raw.isdecimal() or len(raw) > 18:
        return None
    return Department.objects.filter(pk=raw, active=True, collection_only=False).first()


class DebitQueueView(DebitClassifyRequiredMixin, QueueSearchMixin, ListView):
    """Bank-statement debits awaiting classification."""
    template_name = "giving/debit_queue.html"
    context_object_name = "debits"
    paginate_by = 50

    def get_queryset(self):
        return self.search_queue(Transaction.objects.filter(Transaction.review_debits())
                                 .select_related("bank_account").order_by("-date", "-id"))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        from departments.models import expense_departments
        ctx["funds"] = expense_departments()
        ctx["remittance_funds"] = Department.objects.filter(
            active=True, selectable=True, collection_only=False, fund_type=Department.FundType.TRUST)
        ctx["categories"] = Expense.Category.choices
        # Payment Register suggestions: for each debit on this page, an
        # outstanding instrument matched by number-in-narration or unique
        # exact amount — one click marks it cleared on the debit's date
        from cashbook.services.payments import suggest_instruments_for_debits
        ctx["instrument_suggestions"] = suggest_instruments_for_debits(ctx["debits"])
        # open remittance batches — a trust remittance debit usually settles a
        # whole batch (one payment covering several trust funds), so it should
        # be matched to the batch's per-fund lines rather than one fund
        from cashbook.models import RemittanceBatch
        ctx["open_batches"] = (RemittanceBatch.objects
            .filter(status__in=[RemittanceBatch.Status.DRAFT,
                                RemittanceBatch.Status.APPROVED])
            .order_by("-date", "-id")[:20])
        return ctx


class DebitMatchesView(DebitClassifyRequiredMixin, View):
    def get(self, request, pk):
        from django.http import JsonResponse
        from .debit_matches import matches
        debit = get_object_or_404(Transaction.objects.filter(Transaction.review_debits()), pk=pk)
        choices = matches(debit, request.GET.get("q", "").strip()[:100])
        response = JsonResponse({"choices": choices})
        response["Cache-Control"] = "private, no-store"
        return response


class DebitResolveView(DebitClassifyRequiredMixin, View):
    """Classify one debit as a bank charge, a general expense, a float
    withdrawal, or a match to an existing expense."""

    @staticmethod
    def _would_restate_closed_expense(request, expenses):
        # An approved voucher is already charged to its fund. Paying it
        # later is legitimate. A pending voucher would be a new charge
        # on its original date, even when the debit is in an open month.
        for exp in expenses:
            if exp.status == Expense.Status.REJECTED:
                messages.error(request, "A rejected expense cannot be paid.")
                return True
            if exp.status == Expense.Status.PENDING and _block_if_locked(request, exp.date):
                return True
        return False

    @db_tx.atomic
    def post(self, request, pk):
        txn = get_object_or_404(
            Transaction.objects.select_for_update().filter(Transaction.review_debits()), pk=pk)
        # a debit carries a date; resolving it posts an expense/transfer on that
        # date, so it must honour the period lock just like any other entry.
        if _block_if_locked(request, txn.date):
            return redirect("debit_queue")
        kind = request.POST.get("kind")

        if Expense.objects.filter(bank_transaction=txn).exists():
            messages.error(request, "A voucher is already linked to this debit. Review its history.")
            return redirect("debit_queue")

        if kind in ("bank_charge", "expense"):
            from departments.models import is_directly_chargeable
            dept = _dept_from_post(request)
            if kind == "bank_charge" and not (request.POST.get("department") or "").strip():
                dept = _float_fund()
            if not dept or not is_directly_chargeable(dept):
                messages.error(request, "Choose a fund that accepts expenses.")
                return redirect("debit_queue")

        if kind == "bank_charge":
            Expense.objects.create(
                date=txn.date, sabbath_week=sabbath_week_of(txn.date), department=dept,
                description=(txn.raw_narration or "Bank charge")[:200], amount=txn.amount,
                category=Expense.Category.BANK_CHARGE, method=Expense.Method.BANK,
                status=Expense.Status.PAID, paid_date=txn.date,
                recorded_by=request.user, approved_by=request.user, bank_transaction=txn)
            txn.department = dept
            txn.allocation_status = Transaction.Status.MANUAL
            txn.save(update_fields=["department", "allocation_status"])
            messages.success(request, "Recorded as a bank charge.")

        elif kind == "expense":
            cat = request.POST.get("category") or Expense.Category.OTHER
            Expense.objects.create(
                date=txn.date, sabbath_week=sabbath_week_of(txn.date), department=dept,
                description=(request.POST.get("description") or txn.raw_narration or "Expense")[:200],
                amount=txn.amount, category=cat, method=Expense.Method.BANK,
                status=Expense.Status.PAID, paid_date=txn.date,
                recorded_by=request.user, approved_by=request.user, bank_transaction=txn)
            txn.department = dept
            txn.allocation_status = Transaction.Status.MANUAL
            txn.save(update_fields=["department", "allocation_status"])
            messages.success(request, "Recorded as an expense.")

        elif kind == "remittance_batch":
            # a trust remittance usually settles a whole batch — one bank payment
            # covering several trust funds. Match the debit to the batch: every
            # per-fund expense line in it becomes PAID (each fund is charged its
            # own share), so the payment is never forced onto a single fund.
            from cashbook.models import RemittanceBatch
            raw = (request.POST.get("batch") or "").strip()
            batch = (RemittanceBatch.objects.filter(pk=raw).first()
                     if raw.isdigit() else None)
            if not batch:
                messages.error(request, "Choose the remittance batch this payment settles.")
                return redirect("debit_queue")
            if batch.status == RemittanceBatch.Status.REMITTED:
                messages.error(request, f"Batch {batch.batch_number} is already marked sent.")
                return redirect("debit_queue")
            if abs((batch.total_amount or Decimal(0)) - txn.amount) > Decimal("0.01"):
                messages.error(request,
                    f"This debit is {txn.amount:,.2f} but batch {batch.batch_number} "
                    f"totals {batch.total_amount:,.2f}. Match it to the right batch, "
                    "or adjust the batch first.")
                return redirect("debit_queue")
            from django.utils import timezone as _tz
            from django.db import transaction as _db_transaction
            from reports.views import _repost_to_ledger
            with _db_transaction.atomic():
                if self._would_restate_closed_expense(request, batch.expenses.select_for_update()):
                    return redirect("debit_queue")
                batch.status = RemittanceBatch.Status.REMITTED
                batch.remitted_at = _tz.now()
                batch.save(update_fields=["status", "remitted_at"])
                batch.expenses.update(status=Expense.Status.PAID, paid_date=txn.date)
                _repost_to_ledger(batch.expenses.all())
                txn.allocation_status = Transaction.Status.MANUAL
                txn.raw_narration = (txn.raw_narration or "") + \
                    f"\n[Settles remittance batch {batch.batch_number} — " \
                    f"{batch.expenses.count()} trust fund(s)]"
                txn.save(update_fields=["allocation_status", "raw_narration"])
            messages.success(request,
                f"Matched to batch {batch.batch_number}: {batch.expenses.count()} "
                "trust fund line(s) marked paid — each fund charged its own share.")

        elif kind == "remittance":
            dept = _dept_from_post(request)
            if not dept or not dept.is_trust:
                messages.error(request, "Choose the trust fund being remitted.")
                return redirect("debit_queue")
            # if there's a recent DRAFT/APPROVED remittance batch that hasn't been
            # sent yet, link this expense to it — this is very likely the payment
            # that settles it, and keeps the batch's status accurate.
            from cashbook.models import RemittanceBatch
            recent_batch = (RemittanceBatch.objects
                            .filter(status__in=[RemittanceBatch.Status.DRAFT,
                                                RemittanceBatch.Status.APPROVED])
                            .order_by("-created_at").first())
            exp = Expense.objects.create(
                date=txn.date, sabbath_week=sabbath_week_of(txn.date), department=dept,
                description=(request.POST.get("description") or "Remittance to field")[:200],
                amount=txn.amount, category=Expense.Category.REMITTANCE,
                method=Expense.Method.BANK, status=Expense.Status.PAID,
                paid_date=txn.date, recorded_by=request.user, approved_by=request.user,
                bank_transaction=txn, remittance_batch=recent_batch)
            txn.department = dept
            txn.allocation_status = Transaction.Status.MANUAL
            txn.save(update_fields=["department", "allocation_status"])
            if recent_batch:
                messages.success(request, f"Recorded as a trust remittance for {dept.name} "
                    f"and linked to remittance batch {recent_batch.batch_number}.")
            else:
                messages.success(request, f"Recorded as a trust remittance for {dept.name}. "
                    "No open remittance batch was found to link it to.")

        elif kind == "match":
            ids = request.POST.getlist("expense")
            if any(not i.isdecimal() or len(i) > 18 for i in ids):
                messages.error(request, "Choose valid expenses.")
                return redirect("debit_queue")
            exps = list(Expense.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
            if self._would_restate_closed_expense(request, exps):
                return redirect("debit_queue")
            if any(exp.bank_transaction_id and exp.bank_transaction_id != txn.pk for exp in exps):
                messages.error(request, "A selected expense already has a different bank debit.")
                return redirect("debit_queue")
            if not exps or len(exps) != len(ids):
                messages.error(request, "Choose valid, distinct expenses to match.")
                return redirect("debit_queue")
            total = sum((e.amount for e in exps), Decimal(0))
            if total != txn.amount:
                messages.error(
                    request, f"The selected expense(s) total {total:,.2f} but the "
                             f"debit is {txn.amount:,.2f} — they must match.")
                return redirect("debit_queue")
            from .debit_matches import valid_payment_selection
            if not valid_payment_selection(txn, exps):
                messages.error(request, "Check the bank account and select all vouchers for each payment.")
                return redirect("debit_queue")
            if any(e.status not in (Expense.Status.APPROVED, Expense.Status.PAID) for e in exps):
                messages.error(request, "Approve pending vouchers before matching the payment.")
                return redirect("debit_queue")
            # Payment Register integration: the matched expenses' outstanding
            # payment instruments are cleared with THIS DEBIT'S DATE as the
            # cleared date (the bank's clearance date) and linked to the debit
            # for the reconciliation trail — no duplicate records, and
            # historical reconciliations pick the right date automatically.
            from cashbook.services.payments import clear_for_bank_debit, link_recorded_vouchers
            try:
                link_recorded_vouchers(txn, exps)
                cleared_insts = clear_for_bank_debit(txn, request.user, exps)
            except ValidationError as exc:
                db_tx.set_rollback(True)
                messages.error(request, " ".join(exc.messages))
                return redirect("debit_queue")
            dept_ids = {e.department_id for e in exps}
            note = (f" across {len(dept_ids)} funds" if len(dept_ids) > 1 else "")
            pay_note = (f" {len(cleared_insts)} payment instrument(s) marked "
                        f"cleared on {txn.date:%d %b}." if cleared_insts else "")
            messages.success(
                request, f"Matched {len(exps)} expense(s) totalling {total:,.2f}{note} "
                         f"to this debit. No additional fund charge.{pay_note}")

        elif kind == "clear_instrument":
            # the debit IS the clearance of a known outstanding instrument:
            # mark it cleared on the debit's date, link both ways, and settle
            # the instrument's source expense(s) if still unpaid
            from cashbook.models import PaymentInstrument
            from cashbook.services.payments import apply_event
            inst = PaymentInstrument.objects.select_for_update().filter(
                pk=request.POST.get("instrument")).first()
            if not inst:
                messages.error(request, "Choose the payment instrument this debit clears.")
                return redirect("debit_queue")
            if inst.bank_transaction_id:
                messages.error(request, "That instrument is already cleared by another debit.")
                return redirect("debit_queue")
            from .debit_matches import same_bank, valid_payment_selection
            if not same_bank(txn, inst):
                messages.error(request, "This payment belongs to a different bank account.")
                return redirect("debit_queue")
            if inst.amount != txn.amount:
                messages.error(request,
                    f"The debit is {txn.amount:,.2f} but the instrument is "
                    f"{inst.amount:,.2f} — they must match.")
                return redirect("debit_queue")
            voucher_ids = [e.pk for e in inst.all_expenses]
            vouchers = list(Expense.objects.select_for_update().filter(pk__in=voucher_ids).order_by("pk"))
            if vouchers and (self._would_restate_closed_expense(request, vouchers)
                             or any(e.bank_transaction_id for e in vouchers)
                             or sum(e.amount for e in vouchers) != txn.amount
                             or not valid_payment_selection(txn, vouchers)):
                messages.error(request, "Review the linked vouchers before clearing this payment.")
                return redirect("debit_queue")
            try:
                apply_event(inst, "CLEAR", request.user, on=txn.date,
                            bank_transaction=txn,
                            comment="Cleared from the debit review queue")
            except Exception as exc:  # noqa: BLE001 — surface validation errors
                messages.error(request, str(exc))
                return redirect("debit_queue")
            if vouchers:
                from cashbook.services.payments import link_recorded_vouchers
                link_recorded_vouchers(txn, vouchers)
            else:
                txn.allocation_status = Transaction.Status.MANUAL
                txn.save(update_fields=["allocation_status"])
            messages.success(request,
                f"{inst.get_method_display()} {inst.instrument_number or inst.pk} "
                f"marked cleared on {txn.date:%d %b %Y}.")

        elif kind == "float":
            fund = _float_fund()
            txn.department = fund
            txn.allocation_status = Transaction.Status.MANUAL
            txn.save(update_fields=["department", "allocation_status"])
            messages.success(
                request, "Marked as a float withdrawal (cash on hand). Record "
                         "expenses against it as they are paid.")

        elif kind == "petty_cash":
            # the bank withdrawal funded the petty-cash float: record a top-up so
            # the float reflects it. This moves money bank -> cash on hand; it
            # doesn't reduce total cash, so the debit is not booked as an expense.
            from cashbook.models import PettyCashTopUp
            PettyCashTopUp.objects.create(
                date=txn.date, amount=txn.amount,
                note=(request.POST.get("description") or txn.raw_narration
                      or "Bank withdrawal to petty cash")[:200],
                recorded_by=request.user)
            txn.department = _float_fund()
            txn.allocation_status = Transaction.Status.MANUAL
            txn.save(update_fields=["department", "allocation_status"])
            messages.success(
                request, f"Allocated to petty cash — the float has been topped up by "
                         f"{txn.amount:,.2f}.")
        elif kind == "already_accounted":
            # the treasurer confirms this payment was already recorded elsewhere
            # (e.g. entered manually, a duplicate, or out of scope) — resolve the
            # queue item without creating an expense or touching any fund balance.
            reason = (request.POST.get("description") or "").strip()
            if not reason:
                messages.error(request, "Add a short note on why this is already accounted for.")
                return redirect("debit_queue")
            txn.allocation_status = Transaction.Status.MANUAL
            txn.raw_narration = (txn.raw_narration or "") + \
                f"\n[Marked already accounted for — {reason} — by {request.user.get_username()}]"
            txn.save(update_fields=["allocation_status", "raw_narration"])
            messages.success(request, "Marked as already accounted for. It won't "
                             "affect any fund balance.")

        else:
            messages.error(request, "Choose how to treat this debit.")
        return redirect("debit_queue")


# ---- Review-queue export / import (offline matching) ----
import csv as _csv
import io as _io
from django.http import HttpResponse


class QueueExportView(ReadAccessMixin, View):
    """Download the giving review queue as CSV for offline allocation."""
    def get(self, request):
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="review_queue.csv"'
        w = _csv.writer(resp)
        w.writerow(["id", "date", "amount", "payer_name", "payer_phone",
                    "reference", "narration", "allocate_to_fund"])
        for t in Transaction.objects.filter(Transaction.review_credits()).order_by("date", "id"):
            w.writerow([t.id, t.date, t.amount, t.payer_name, t.payer_phone,
                        t.reference, (t.raw_narration or "").replace("\n", " "), ""])
        return resp


class QueueImportView(DataEntryRequiredMixin, View):
    """Upload the filled queue CSV: each row's 'allocate_to_fund' (a fund name)
    allocates that transaction. Optionally remembers a rule for the reference."""
    right = "import_statements"
    template_name = "giving/queue_import.html"

    def get(self, request):
        return render(request, self.template_name, {})

    def post(self, request):
        try:
            with db_tx.atomic():
                return self._import_allocations(request)
        except BulkPostingError:
            return _bulk_posting_failed(request, "queue_import")

    def _import_allocations(self, request):
        f = request.FILES.get("file")
        remember = request.POST.get("remember") == "1"
        if not f:
            messages.error(request, "Choose the filled CSV.")
            return redirect("queue_import")
        try:
            reader = _csv.DictReader(_io.TextIOWrapper(f.file, encoding="utf-8-sig"))
        except Exception:
            from core.utils import log_exception as _lx; _lx('giving/views.py')
            messages.error(request, "Could not read that CSV.")
            return redirect("queue_import")
        funds = {d.name.lower(): d for d in Department.objects.filter(active=True)}
        wanted = []
        for row in reader:
            fund_name = (row.get("allocate_to_fund") or "").strip().lower()
            tid = (row.get("id") or "").strip()
            if not fund_name or not tid.isdigit():
                continue
            wanted.append((int(tid), funds.get(fund_name)))
        txns = Transaction.objects.active().select_for_update().filter(
            direction=Transaction.Direction.CREDIT, processed_via_envelope=False,
            manual_receipt=False, is_banking=False).in_bulk(
            list({tid for tid, _ in wanted})) if wanted else {}
        from core.models import blocked_reasons
        locked_dates = blocked_reasons((t.date for t in txns.values()),
                                       check_sabbath=False)
        done = skipped = locked = 0
        pending, seen = [], set()
        for tid, dept in wanted:
            txn = txns.get(tid)
            if (not dept or not txn or tid in seen
                    or txn.allocation_status != Transaction.Status.REVIEW):
                skipped += 1
                continue
            if txn.date in locked_dates:
                locked += 1
                continue
            seen.add(tid)
            txn.department = dept
            txn.allocation_status = Transaction.Status.MANUAL
            pending.append(txn)
            done += 1
            if remember and txn.reference:
                from .services.allocation import normalize_reference
                AllocationRule.objects.get_or_create(
                    reference=normalize_reference(txn.reference),
                    defaults=dict(department=dept, source=AllocationRule.Source.LEARNED))
        with db_tx.atomic():
            Transaction.bulk_save_changed(
                pending, ("department", "allocation_status"), user=request.user,
                reason="Allocated from queue CSV import")
        msg = f"Allocated {done} item(s)."
        if skipped:
            msg += f" Skipped {skipped} (unknown fund or already allocated)."
        if locked:
            msg += f" {locked} left in the queue because their period is locked."
        messages.success(request, msg)
        return redirect("queue")


class MarkProcessedImportView(DataEntryRequiredMixin, View):
    """Bulk-mark bank entries as 'processed via envelope' — handled already, so
    kept out of the receipting/review flow, but NOT receipted (no envelope record
    is created). This is for contributions a member wrote on a physical envelope: the
    money is on the bank statement, but it must not be receipted again.

    Two input paths feed the same confirm-then-apply flow:
      1. Upload a .csv/.xlsx with REFERENCE (+ optional AMOUNT) per row.
      2. Paste M-Pesa / bank refs (one per line, or comma/space separated).

    The first POST builds a match plan and shows a confirmation screen; nothing
    is marked until the treasurer confirms.
    """
    right = "import_statements"
    template_name = "giving/mark_processed_import.html"
    SESSION_KEY = "mark_processed_plan"

    def get(self, request):
        if request.GET.get("template"):
            return self._template()
        return render(request, self.template_name, {"stage": "upload"})

    def post(self, request):
        if request.POST.get("apply"):
            try:
                return self._apply(request)
            except BulkPostingError:
                return _bulk_posting_failed(request, "mark_processed_import")
        return self._parse(request)

    def _template(self):
        from django.http import HttpResponse
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="mark_processed_template.csv"'
        w = _csv.writer(resp)
        w.writerow(["reference", "amount"])
        w.writerow(["UER2Q5NF2W", "1500"])
        w.writerow(["AC0C40FD2E26", "2000"])
        return resp

    def _rows_from_upload(self, f):
        """Yield (reference, amount_or_None) from a .csv or .xlsx upload, tolerant
        of header names and column order."""
        name = (getattr(f, "name", "") or "").lower()
        rows = []
        if name.endswith((".xlsx", ".xls")):
            import openpyxl
            wb = openpyxl.load_workbook(f, data_only=True)
            ws = wb.active
            data = list(ws.iter_rows(values_only=True))
            if not data:
                return rows
            header = [str(c).strip().lower() if c is not None else "" for c in data[0]]
            ref_i = next((i for i, h in enumerate(header)
                          if h in ("reference", "ref", "core ref", "receipt")), 0)
            amt_i = next((i for i, h in enumerate(header)
                          if h in ("amount", "amt", "value")), 1)
            for r in data[1:]:
                ref = str(r[ref_i]).strip() if ref_i < len(r) and r[ref_i] not in (None, "") else ""
                amt = r[amt_i] if amt_i < len(r) else None
                if ref:
                    rows.append((ref, amt))
        else:
            reader = _csv.DictReader(_io.TextIOWrapper(f.file, encoding="utf-8-sig"))
            # normalise header keys
            for raw in reader:
                row = { (k or "").strip().lower(): v for k, v in raw.items() }
                ref = (row.get("reference") or row.get("ref")
                       or row.get("core ref") or row.get("receipt") or "").strip()
                amt = row.get("amount") or row.get("amt") or row.get("value")
                if ref:
                    rows.append((ref, amt))
        return rows

    def _rows_from_paste(self, text):
        """Parse pasted M-Pesa / bank refs: one per line, or comma / whitespace /
        semicolon separated. Amounts are not expected; split-fund gifts that share
        a reference are confirmed as one group in `_build_plan` when the matches
        form a single split (same gift), without needing an amount."""
        import re
        rows = []
        seen = set()
        for ref in re.split(r"[\s,;]+", text or ""):
            ref = ref.strip()
            if not ref:
                continue
            key = ref.casefold()
            if key in seen:
                continue
            seen.add(key)
            rows.append((ref, None))
        return rows

    def _parse_amount(self, raw_amt):
        if raw_amt in (None, ""):
            return None
        try:
            return Decimal(str(raw_amt).replace(",", "").strip())
        except Exception:
            from core.utils import log_exception as _lx; _lx('giving/views.py')
            return None

    def _match_display(self, txn):
        return {
            "id": txn.id,
            "date": txn.date.isoformat(),
            "date_display": txn.date.strftime("%d %b %Y"),
            "amount": str(txn.amount),
            "payer": (txn.payer_name or txn.raw_narration or "")[:80],
            "reference": txn.reference or "",
            "mpesa_ref": txn.mpesa_ref or "",
            "manual_receipt": bool(txn.manual_receipt),
        }

    def _index_bank_credits_by_ref(self, refs):
        """References → bank-credit matches by casefolded key.

        Pass 1 is a plain ``IN`` on the spellings people actually paste (as
        typed, upper, lower) — no per-row SQL function, so the database can use
        its indexes (core_ref, bank_receipt, mpesa_ref are indexed/unique).
        Pass 2 runs the case-insensitive ``Lower()`` scan only for references
        pass 1 did not find (odd mixed case), instead of forcing every lookup
        through it — that scan is what made large reviews slow."""
        from collections import defaultdict
        from django.db.models.functions import Lower
        wanted = {(r or "").casefold(): r for r in refs if r}
        by_ref = defaultdict(list)
        if not wanted:
            return by_ref
        base = Transaction.objects.filter(
            channel=Transaction.Channel.BANK,
            direction=Transaction.Direction.CREDIT,
            is_reversal=False, is_reversed=False)
        fields = ("reference", "core_ref", "bank_receipt", "mpesa_ref")
        linked = set()
        # Keep the bound-parameter count well under SQLite's limit on a
        # large paste (each reference is bound once per column).
        step = 200

        def _collect(qs, keys):
            for t in qs:
                for f in fields:
                    val = getattr(t, f)
                    if not val:
                        continue
                    k = val.casefold()
                    if k in keys and (t.pk, k) not in linked:
                        linked.add((t.pk, k))
                        by_ref[k].append(t)

        keys = list(wanted)
        for i in range(0, len(keys), step):
            part = keys[i:i + step]
            spellings = set()
            for k in part:
                raw = wanted[k].strip()
                spellings.update({raw, raw.upper(), raw.lower()})
            exact = Q()
            for f in fields:
                exact |= Q(**{f + "__in": spellings})
            _collect(base.filter(exact), set(part))

        missing = [k for k in keys if k not in by_ref]
        for i in range(0, len(missing), step):
            part = missing[i:i + step]
            fallback = (base.annotate(_ref=Lower("reference"), _core=Lower("core_ref"),
                                      _bank=Lower("bank_receipt"), _mpesa=Lower("mpesa_ref"))
                        .filter(Q(_ref__in=part) | Q(_core__in=part)
                                | Q(_bank__in=part) | Q(_mpesa__in=part)))
            _collect(fallback, set(part))
        return by_ref

    def _build_plan(self, rows):
        """Match each (ref, amount) row against bank credits. Returns a list of
        plan dicts (JSON-safe for the session) — nothing is marked here."""
        by_ref = self._index_bank_credits_by_ref([r for r, _ in rows])
        plan = []
        for ref, raw_amt in rows:
            matches = list(by_ref.get((ref or "").casefold(), []))
            n = len(matches)
            amt = self._parse_amount(raw_amt)
            amt_s = str(amt) if amt is not None else None
            base = {
                "reference": ref,
                "amount": amt_s,
                "txn_ids": [],
                "matches": [self._match_display(t) for t in matches],
            }

            if n == 0:
                plan.append({**base, "status": "not_found",
                             "detail": "no matching bank entry"})
                continue

            if n == 1:
                txn = matches[0]
                if amt is not None and txn.amount != amt:
                    plan.append({**base, "status": "mismatched",
                                 "detail": f"amount {amt} ≠ recorded {txn.amount}"})
                    continue
                if txn.manual_receipt:
                    plan.append({**base, "status": "already",
                                 "txn_ids": [txn.id],
                                 "detail": "already marked as manual receipt"})
                else:
                    plan.append({**base, "status": "ok",
                                 "txn_ids": [txn.id],
                                 "detail": f"{txn.amount:,.2f} on {txn.date:%d %b %Y}"})
                continue

            # --- multiple matches: most often a SPLIT-FUND gift -----------------
            # A split gift (e.g. Combined Offering) is posted as several rows that
            # share the reference but divide the amount. Spreadsheet uploads send
            # the original lump sum (equals the SUM of the group). Paste sends no
            # amount — confirm only when the matches form one split group (same
            # gift via split_of / shared core_ref base / mpesa_ref), not when they
            # are unrelated gifts that happen to share a reference string.
            total = sum((t.amount for t in matches), Decimal(0))
            groups = _group_split_siblings(matches)
            is_one_split = len(groups) == 1 and len(groups[0]) == n
            if is_one_split and (amt is None or total == amt):
                ids = [t.id for t in matches]
                if all(t.manual_receipt for t in matches):
                    plan.append({**base, "status": "already", "txn_ids": ids,
                                 "detail": f"all {n} split parts already marked"})
                else:
                    plan.append({**base, "status": "ok", "txn_ids": ids,
                                 "detail": f"{n} split parts totalling {total:,.2f}"})
                continue
            if amt is not None:
                exact = [t for t in matches if t.amount == amt]
                if len(exact) == 1:
                    txn = exact[0]
                    if txn.manual_receipt:
                        plan.append({**base, "status": "already",
                                     "txn_ids": [txn.id],
                                     "detail": "already marked as manual receipt"})
                    else:
                        plan.append({**base, "status": "ok",
                                     "txn_ids": [txn.id],
                                     "detail": f"{txn.amount:,.2f} on {txn.date:%d %b %Y}"})
                    continue
            if amt is None:
                hint = f"not a single split gift (sum is {total})"
            else:
                hint = f"amount {amt} ≠ any row and ≠ split total {total}"
            plan.append({**base, "status": "ambiguous",
                         "detail": f"matches {n} entries — {hint}"})
        return plan

    def _parse(self, request):
        f = request.FILES.get("file")
        refs_text = (request.POST.get("refs_text") or "").strip()
        if f:
            try:
                rows = self._rows_from_upload(f)
            except Exception:
                from core.utils import log_exception as _lx; _lx('giving/views.py')
                messages.error(request, "Could not read that file — upload the .csv or "
                                        ".xlsx from the template.")
                return redirect("mark_processed_import")
        elif refs_text:
            rows = self._rows_from_paste(refs_text)
        else:
            messages.error(request, "Upload a file, or paste M-Pesa / bank references.")
            return redirect("mark_processed_import")
        if not rows:
            messages.warning(request, "No rows with a reference were found.")
            return redirect("mark_processed_import")

        plan = self._build_plan(rows)
        request.session[self.SESSION_KEY] = plan
        ready = sum(1 for p in plan if p["status"] == "ok")
        problems = sum(1 for p in plan if p["status"] not in ("ok", "already"))
        already = sum(1 for p in plan if p["status"] == "already")
        return render(request, self.template_name, {
            "stage": "review", "plan": plan,
            "ready": ready, "problems": problems, "already": already,
        })

    # Apply in chunks so a large paste does not hold one mega-transaction
    # open for the whole run. Each chunk is a handful of queries (one fetch,
    # one bulk update, one ledger delete), not one save + signal fan-out per
    # entry, so the chunk can be large.
    _APPLY_CHUNK = 500

    def _apply(self, request):
        plan = request.session.get(self.SESSION_KEY)
        if not plan:
            messages.error(request, "Your review session expired — please upload or paste again.")
            return redirect("mark_processed_import")

        marked = already = not_found = mismatched = ambiguous = 0
        problems = []
        ok_ids = []

        for p in plan:
            status = p.get("status")
            ref = p.get("reference", "")
            if status == "ok":
                ids = list(p.get("txn_ids") or [])
                if ids:
                    ok_ids.extend(ids)
                else:
                    already += 1
            elif status == "already":
                already += 1
            elif status == "not_found":
                not_found += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: {p.get('detail') or 'no matching bank entry'}")
            elif status == "mismatched":
                mismatched += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: {p.get('detail') or 'amount mismatch'}")
            elif status == "ambiguous":
                ambiguous += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: {p.get('detail') or 'ambiguous'}")

        # Preserve plan order while de-duping (a split group can list an id once
        # per plan row only, but paste mistakes can still repeat).
        seen, unique_ids = set(), []
        for pk in ok_ids:
            try:
                pk = int(pk)
            except (TypeError, ValueError):
                continue
            if pk not in seen:
                seen.add(pk)
                unique_ids.append(pk)

        locked = 0
        for i in range(0, len(unique_ids), self._APPLY_CHUNK):
            chunk = unique_ids[i:i + self._APPLY_CHUNK]
            with db_tx.atomic():
                txns = list(Transaction.objects.select_for_update().filter(pk__in=chunk))
                open_txns = _unlocked_transactions(txns)
                locked += len(txns) - len(open_txns)
                txns = open_txns
                # Cascade off: the plan already resolved the full split group.
                changed = Transaction.bulk_mark_manual_receipt(
                    txns, value=True, user=request.user)
                marked += changed
                already += len(txns) - changed

        request.session.pop(self.SESSION_KEY, None)
        parts = [f"{marked} marked as manual receipt"]
        if already:
            parts.append(f"{already} already marked")
        if locked:
            parts.append(f"{locked} left unchanged (period locked)")
        if mismatched:
            parts.append(f"{mismatched} amount mismatch")
        if ambiguous:
            parts.append(f"{ambiguous} ambiguous")
        if not_found:
            parts.append(f"{not_found} not found")
        msg = ", ".join(parts) + "."
        if problems:
            msg += " Issues: " + "; ".join(problems)
        (messages.success if marked else messages.warning)(request, msg)
        return redirect("transaction_list")


class TransactionRecategorizeView(TreasurerRequiredMixin, View):
    """Move wrongly auto-allocated entries to the correct fund by reference.

    The treasurer pastes M-Pesa codes, core refs, or bank receipt numbers
    (or uploads the same list) and chooses the fund they should have gone
    to. A confirmation list is shown first; nothing moves until they
    confirm. Each matched row keeps its amount, date, and payer — only the
    fund changes, and the status becomes Manual so it no longer looks like
    the rule's decision. Receipted entries and locked periods are left
    alone. A split gift moves as a whole when the reference identifies it,
    so one half is not left in the old fund.
    """
    template_name = "giving/transaction_recategorize.html"
    SESSION_KEY = "recategorize_plan"
    # A shared allocation word ("tithe") can hit dozens of unrelated gifts.
    # Past that, the reference is not identifying entries — refuse, and ask
    # for each gift's own M-Pesa or core ref.
    _TOO_MANY = 20

    def get(self, request):
        if request.GET.get("template"):
            return self._template()
        return render(request, self.template_name, {
            "stage": "upload",
            "departments": self._funds(),
        })

    def post(self, request):
        if request.POST.get("apply"):
            return self._apply(request)
        return self._parse(request)

    def _funds(self):
        return Department.objects.filter(active=True, selectable=True).order_by("name")

    def _template(self):
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="move_by_reference_template.csv"'
        w = _csv.writer(resp)
        w.writerow(["reference", "amount"])
        w.writerow(["UER2Q5NF2W", ""])
        w.writerow(["AC0C40FD2E26", "2000"])
        return resp

    def _fund_from_post(self, request):
        raw = (request.POST.get("department") or "").strip()
        if not raw.isdigit():
            return None
        return self._funds().filter(pk=int(raw)).first()

    def _match_display(self, txn):
        return {
            "id": txn.id,
            "date_display": txn.date.strftime("%d %b %Y"),
            "amount": f"{txn.amount:,.2f}",
            "payer": (txn.payer_name or txn.raw_narration or "")[:80],
            "fund": txn.department.name if txn.department_id else "No fund",
            "status": txn.get_allocation_status_display(),
        }

    def _index_by_ref(self, refs):
        from collections import defaultdict
        from django.db.models.functions import Lower
        keys = list({(r or "").casefold() for r in refs if r})
        by_ref = defaultdict(list)
        if not keys:
            return by_ref
        qs = (Transaction.objects.filter(is_reversal=False, is_reversed=False)
              .select_related("department")
              .annotate(_ref=Lower("reference"), _core=Lower("core_ref"),
                        _bank=Lower("bank_receipt"), _mpesa=Lower("mpesa_ref"))
              .filter(Q(_ref__in=keys) | Q(_core__in=keys)
                      | Q(_bank__in=keys) | Q(_mpesa__in=keys)))
        for t in qs:
            seen = set()
            for val in (t.reference, t.core_ref, t.bank_receipt, t.mpesa_ref):
                if not val:
                    continue
                k = val.casefold()
                if k not in keys or k in seen:
                    continue
                seen.add(k)
                by_ref[k].append(t)
        return by_ref

    def _with_split_family(self, seeds):
        """The pasted ref may be only one part of a split (the core ref on
        the original, while the other part is stored as CORE-S1). Pull the
        rest of that gift in so it is not left half-moved."""
        found = {}
        stack = list(seeds)
        while stack:
            t = stack.pop()
            if t.pk in found:
                continue
            found[t.pk] = t
            for sib in t.strict_split_siblings().select_related("department"):
                if sib.is_reversed or sib.is_reversal or sib.pk in found:
                    continue
                stack.append(sib)
        return list(found.values())

    def _blocked(self, txn):
        from core.models import period_locked
        if txn.is_banking:
            return ("banking",
                    "a banking deposit is not allocated to a fund")
        if (txn.manual_receipt or txn.processed_via_envelope
                or txn.channel == Transaction.Channel.ENVELOPE):
            return ("receipted",
                    "already receipted — the receipt names the fund, so it was left unchanged")
        lock = period_locked(txn.date)
        if lock:
            return ("locked", f"{lock} is locked")
        return None

    def _judge(self, txns, amt, target_id):
        total = sum((t.amount for t in txns), Decimal(0))
        base = {
            "txn_ids": [],
            "matches": [self._match_display(t) for t in sorted(txns, key=lambda t: t.id)[:8]],
        }
        if amt is not None and total != amt:
            return {**base, "status": "mismatched",
                    "detail": f"amount {amt:,.2f} ≠ {total:,.2f} on "
                              f"{len(txns)} entr{'y' if len(txns) == 1 else 'ies'}"}
        for t in txns:
            blocked = self._blocked(t)
            if blocked:
                return {**base, "status": blocked[0], "detail": blocked[1]}
        moving = [t for t in txns if t.department_id != target_id]
        if not moving:
            return {**base, "status": "already",
                    "detail": "already in the chosen fund"}
        n = len(moving)
        detail = (f"{n} entr{'y' if n == 1 else 'ies'}"
                  + (f" of a split gift totalling {total:,.2f}" if len(txns) > 1 else
                     f" · {moving[0].amount:,.2f}"))
        return {**base, "status": "ok",
                "txn_ids": [t.id for t in moving],
                "detail": detail}

    def _build_plan(self, rows, target_id):
        by_ref = self._index_by_ref([r for r, _ in rows])
        plan = []
        for ref, raw_amt in rows:
            direct = list(by_ref.get((ref or "").casefold(), []))
            amt = MarkProcessedImportView._parse_amount(self, raw_amt)
            base = {"reference": ref, "amount": str(amt) if amt is not None else None,
                    "txn_ids": [], "matches": []}
            if not direct:
                plan.append({**base, "status": "not_found",
                             "detail": "no matching entry"})
                continue
            if len(direct) > self._TOO_MANY:
                plan.append({**base, "status": "ambiguous",
                             "detail": f"matches {len(direct)} entries — paste each "
                                       "gift's own M-Pesa or core reference"})
                continue
            family = self._with_split_family(direct)
            groups = _group_split_siblings(family)
            if len(groups) != 1:
                exact = [t for t in direct if amt is not None and t.amount == amt]
                if len(exact) == 1:
                    family = self._with_split_family(exact)
                    groups = _group_split_siblings(family)
                else:
                    groups = None
            if not groups or len(groups) != 1:
                shown = [self._match_display(t) for t in direct[:8]]
                plan.append({**base, "status": "ambiguous", "matches": shown,
                             "detail": f"matches {len(direct)} separate gifts — "
                                       "paste each gift's own M-Pesa or core reference"})
                continue
            plan.append({**base, **self._judge(family, amt, target_id)})
        return plan

    def _parse(self, request):
        dept = self._fund_from_post(request)
        if not dept:
            messages.error(request, "Choose the fund these entries should move to.")
            return redirect("transaction_recategorize")
        f = request.FILES.get("file")
        refs_text = (request.POST.get("refs_text") or "").strip()
        if f:
            try:
                rows = MarkProcessedImportView._rows_from_upload(self, f)
            except Exception:
                from core.utils import log_exception as _lx; _lx('giving/views.py')
                messages.error(request, "Could not read that file — upload a .csv or .xlsx "
                                        "with a reference column.")
                return redirect("transaction_recategorize")
        elif refs_text:
            rows = MarkProcessedImportView._rows_from_paste(self, refs_text)
        else:
            messages.error(request, "Paste reference numbers, or upload a file.")
            return redirect("transaction_recategorize")
        if not rows:
            messages.warning(request, "No reference numbers were found.")
            return redirect("transaction_recategorize")

        plan = self._build_plan(rows, dept.id)
        request.session[self.SESSION_KEY] = {
            "department_id": dept.id,
            "department_name": dept.name,
            "plan": plan,
        }
        ready_txns = []
        for p in plan:
            if p["status"] == "ok":
                ready_txns.extend(p["txn_ids"])
        ready_txns = list(dict.fromkeys(ready_txns))
        return render(request, self.template_name, {
            "stage": "review",
            "plan": plan,
            "department": dept,
            "ready": len(ready_txns),
            "ready_refs": sum(1 for p in plan if p["status"] == "ok"),
            "already": sum(1 for p in plan if p["status"] == "already"),
            "problems": sum(1 for p in plan if p["status"] not in ("ok", "already")),
        })

    _APPLY_CHUNK = 40

    def _apply(self, request):
        data = request.session.get(self.SESSION_KEY) or {}
        plan = data.get("plan")
        if not plan:
            messages.error(request, "That review expired — paste the references again.")
            return redirect("transaction_recategorize")
        dept = self._funds().filter(pk=data.get("department_id")).first()
        if not dept:
            messages.error(request, "That fund is no longer available. Choose it again.")
            return redirect("transaction_recategorize")

        moved = already = not_found = mismatched = ambiguous = blocked = 0
        problems = []
        ok_ids = []
        for p in plan:
            status = p.get("status")
            ref = p.get("reference", "")
            if status == "ok":
                ok_ids.extend(p.get("txn_ids") or [])
            elif status == "already":
                already += 1
            elif status == "not_found":
                not_found += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: no matching entry")
            elif status == "mismatched":
                mismatched += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: {p.get('detail') or 'amount mismatch'}")
            elif status == "ambiguous":
                ambiguous += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: {p.get('detail') or 'ambiguous'}")
            else:
                blocked += 1
                if len(problems) < 12:
                    problems.append(f"“{ref}”: {p.get('detail') or status}")

        seen, unique_ids = set(), []
        for pk in ok_ids:
            try:
                pk = int(pk)
            except (TypeError, ValueError):
                continue
            if pk not in seen:
                seen.add(pk)
                unique_ids.append(pk)

        clear_group = dept.category != Department.Category.DEVELOPMENT
        for i in range(0, len(unique_ids), self._APPLY_CHUNK):
            chunk = unique_ids[i:i + self._APPLY_CHUNK]
            with db_tx.atomic():
                txns = {t.pk: t for t in Transaction.objects.filter(pk__in=chunk)}
                for pk in chunk:
                    txn = txns.get(pk)
                    if not txn or txn.is_reversed or txn.is_reversal:
                        continue
                    if txn.department_id == dept.id:
                        already += 1
                        continue
                    if self._blocked(txn):
                        blocked += 1
                        continue
                    txn.department = dept
                    txn.allocation_status = Transaction.Status.MANUAL
                    fields = ["department", "allocation_status"]
                    if clear_group and txn.dev_group_id:
                        txn.dev_group = None
                        fields.append("dev_group")
                    txn.save(update_fields=fields)
                    moved += 1

        request.session.pop(self.SESSION_KEY, None)
        parts = [f"{moved} moved to {dept.name}"]
        if already:
            parts.append(f"{already} already in that fund")
        if not_found:
            parts.append(f"{not_found} not found")
        if mismatched:
            parts.append(f"{mismatched} amount mismatch")
        if ambiguous:
            parts.append(f"{ambiguous} ambiguous")
        if blocked:
            parts.append(f"{blocked} left unchanged (receipted or locked)")
        msg = ", ".join(parts) + "."
        if problems:
            msg += " Issues: " + "; ".join(problems)
        (messages.success if moved else messages.warning)(request, msg)
        return redirect("transaction_list")


def _expense_refund_refusal(t):
    """A credit recorded as an expense refund is changed from the refund, or
    the refund would go on counting money the ledger no longer shows."""
    if not t.excluded_from_income:
        return None
    from cashbook.models import ExpenseRefund
    ref = ExpenseRefund.objects.filter(bank_transaction_id=t.pk).first()
    if ref is None:
        return None
    return (f"This credit is recorded as a refund on expense #{ref.expense_id}. "
            f"Remove the refund there first; the credit then returns to the "
            f"review queue.")


def _review_family(txn):
    """Find every live part before reversing any of them.

    Ordinary envelope lines have neither a split parent nor a bank reference.
    Follow the actual envelope links. Never match cash by payer or free text.
    """
    from envelopes.models import Envelope, EnvelopeLine
    ids = {txn.pk}
    if txn.channel == Transaction.Channel.BANK:
        ids.update(txn.strict_split_siblings().active().values_list("pk", flat=True))
    envelopes = set()
    pending = ids.copy()
    while pending:
        # Include nested splits by their real FK in either direction.
        parents = Transaction.objects.filter(pk__in=pending).values("split_of_id")
        linked = set(Transaction.objects.active().filter(
            Q(split_of_id__in=pending) | Q(pk__in=parents)).values_list("pk", flat=True))
        line_envelopes = EnvelopeLine.objects.filter(
            transaction_id__in=pending).values("envelope_id")
        receipts = Envelope.objects.filter(
            Q(pk__in=line_envelopes) | Q(bank_transaction_id__in=pending))
        for receipt in receipts.exclude(pk__in=envelopes):
            envelopes.add(receipt.pk)
            linked.update(t.pk for t in receipt.linked_transactions)
        pending = linked - ids
        ids.update(pending)
    return ids, envelopes


@db_tx.atomic
def _send_receipt_to_review(txn, user, reason):
    """Reverse one complete receipt and create its replacement together."""
    from core.models import period_locked
    from envelopes.models import Envelope, EnvelopeLine
    from loans.services.corrections import transaction_reclassification_refusal

    ids, envelopes = _review_family(txn)
    # A click on either sibling locks the same rows in the same order.
    group = list(Transaction.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    receipts = list(Envelope.objects.select_for_update().filter(
        pk__in=envelopes).order_by("pk"))
    if receipts:
        list(EnvelopeLine.objects.select_for_update().filter(
            envelope_id__in=envelopes).order_by("pk").values_list("pk", flat=True))
    current = next((m for m in group if m.pk == txn.pk), None)
    if (len(group) != len(ids) or len(receipts) != len(envelopes) or not current
            or _review_family(current) != (ids, envelopes)):
        raise ValidationError("The receipt changed. Reload it before trying again.")
    if current.allocation_status == Transaction.Status.REVIEW or not current.department_id:
        raise ValidationError("This entry has no allocation to undo.")

    for member in group:
        refusal = _expense_refund_refusal(member) or transaction_reclassification_refusal(member)
        if refusal:
            raise ValidationError(refusal)
        if (member.is_reversed or member.is_reversal or period_locked(member.date)
                or member.excluded_from_income or member.is_cash_neutral):
            raise ValidationError("A linked entry is locked, reversed or not a giving receipt.")
        if (member.direction != Transaction.Direction.CREDIT
                or member.channel != current.channel or member.date != current.date
                or member.bank_account_id != current.bank_account_id
                or member.confirmed != current.confirmed or member.member_id != current.member_id):
            raise ValidationError("The linked entries do not describe one receipt. Review them first.")

    total = sum((m.amount for m in group), Decimal(0))
    Transaction._meta.get_field("amount").clean(total, current)
    for member in group:
        member.reverse(user, reason=reason or "Sent back to review for re-allocation")
    for receipt in receipts:
        # Every linked row was checked and reversed exactly once above.
        receipt.delete()
    Transaction.objects.create(
        date=current.date, sabbath_week=current.sabbath_week,
        service_sabbath=current.service_sabbath, sabbath_confirm_pending=current.sabbath_confirm_pending,
        channel=current.channel, direction=current.direction, amount=total,
        member=current.member, reference=current.reference, payer_name=current.payer_name,
        payer_phone=current.payer_phone, mpesa_ref=current.mpesa_ref, confirmed=current.confirmed,
        bank_account_id=current.bank_account_id, statement_import_id=current.statement_import_id,
        allocation_status=Transaction.Status.REVIEW,
        raw_narration=(f"Replaces #{', #'.join(str(m.pk) for m in group)} — "
                       "sent back to review for correct allocation"
                       + (f': "{reason}"' if reason else "")))
    return ids, total


class TransactionSendToReviewView(TreasurerRequiredMixin, View):
    """Undo one complete allocation and send it to the review queue."""
    def post(self, request, pk):
        txn = get_object_or_404(Transaction, pk=pk)
        try:
            ids, total = _send_receipt_to_review(
                txn, request.user, (request.POST.get("reason") or "").strip())
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("transaction_list")

        n = len(ids)
        messages.success(request,
            f"{n} entr{'y' if n == 1 else 'ies'} reversed and combined into one new "
            f"entry of {total:,.2f} in the review queue — allocate it to the right "
            f"fund from there.")
        return redirect("queue")


class TransactionHistoryView(ReadAccessMixin, View):
    """The audit trail for one ledger entry — who created it and every
    change since, from django-simple-history's own tracking (already
    recorded on every save; this view is the first place it's actually
    surfaced to a user for a single transaction, rather than only in the
    all-models Audit Log report)."""
    def get(self, request, pk):
        from django.shortcuts import render
        t = get_object_or_404(Transaction, pk=pk)
        records = list(t.history.all().select_related("history_user").order_by("history_date"))
        FIELDS = ["amount", "department_id", "dev_group_id", "allocation_status",
                 "confirmed", "is_reversed", "is_reversal", "manual_receipt",
                 "processed_via_envelope", "reference", "payer_name", "payer_phone"]
        entries = []
        prev = None
        for rec in records:
            changes = []
            if prev is not None:
                for f in FIELDS:
                    old, new = getattr(prev, f, None), getattr(rec, f, None)
                    if old != new:
                        changes.append((f, old, new))
            entries.append({"record": rec, "changes": changes})
            prev = rec
        entries.reverse()   # most recent first
        return render(request, "giving/transaction_history.html",
                     {"txn": t, "entries": entries})


class TransactionReverseView(TreasurerRequiredMixin, View):
    """Reverse a ledger entry (treasury never deletes — it posts a contra entry).
    Blocked inside a locked period unless an admin overrides."""
    right = "reverse_transactions"
    @db_tx.atomic
    def post(self, request, pk):
        from core.models import period_locked
        t = get_object_or_404(Transaction, pk=pk)
        lock = period_locked(t.date)
        if lock:
            messages.error(request, f"{lock} is locked. An administrator must unlock "
                                    "the period before this entry can be reversed.")
            return redirect(request.META.get("HTTP_REFERER") or "transaction_list")
        from loans.services.corrections import transaction_reverse_refusal
        refusal = _expense_refund_refusal(t) or transaction_reverse_refusal(t)
        if refusal:
            messages.error(request, refusal)
            return redirect(request.META.get("HTTP_REFERER") or "transaction_list")
        try:
            with db_tx.atomic():
                t.reverse(request.user, reason=(request.POST.get("reason") or "").strip())
                removed_envelope = self._delete_linked_envelope(t, request.user)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(request.META.get("HTTP_REFERER") or "transaction_list")

        if removed_envelope:
            messages.success(request, "Entry reversed and its envelope receipt removed "
                                      "— contra postings remain on the ledger for audit.")
        else:
            messages.success(request, "Entry reversed — a contra posting was created and "
                                      "both remain on the ledger for the audit trail.")
        return redirect(request.META.get("HTTP_REFERER") or "transaction_list")

    @staticmethod
    def _delete_linked_envelope(txn, user):
        """If `txn` belongs to an envelope, reverse the envelope's other ledger
        entries and delete the envelope (and its lines). Returns True if done."""
        from envelopes.models import Envelope
        env = (Envelope.objects.filter(lines__transaction=txn).first()
               or Envelope.objects.filter(bank_transaction=txn).first())
        if env is None:
            return False
        from core.models import period_locked
        if period_locked(env.date):
            raise ValueError("The linked envelope belongs to a locked period.")
        for st in env.linked_transactions:
            if st and st.pk != txn.pk and not st.is_reversed and not st.is_reversal:
                st.reverse(user, reason=f"Envelope #{env.receipt_no} reversed")
        env.delete()   # cascades EnvelopeLine rows; reversed ledger entries remain
        return True


class TransactionSplitView(TreasurerRequiredMixin, View):
    """Split one lump-sum entry across several funds and/or development groups
    (e.g. a single 2,000 bank deposit meant for two groups)."""
    template_name = "giving/transaction_split.html"

    def _blocked_reason(self, t):
        """Splitting must never be allowed once a receipt has already been
        issued for this entry (envelope or manual) — dividing the ledger row
        afterward would create a mismatch with what the issued receipt says,
        letting someone alter an already-allocated receipt without realising
        it. Also blocked for a reversed original or a reversal itself, which
        are correction entries, not something to further subdivide."""
        if t.is_reversed or t.is_reversal:
            return "This entry has been reversed and can't be split."
        if t.processed_via_envelope or t.manual_receipt:
            return "This entry has already been receipted and can't be split."
        from loans.services.corrections import transaction_reclassification_refusal
        return _expense_refund_refusal(t) or transaction_reclassification_refusal(t)

    def get(self, request, pk):
        from departments.models import Department, DevelopmentGroup
        t = get_object_or_404(Transaction, pk=pk)
        reason = self._blocked_reason(t)
        if reason:
            messages.error(request, reason)
            return redirect("transaction_list")
        return render(request, self.template_name, {
            "txn": t,
            "departments": Department.objects.filter(active=True, selectable=True).order_by("name"),
            "dev_groups": DevelopmentGroup.objects.filter(active=True).order_by("number"),
        })

    def post(self, request, pk):
        from departments.models import Department, DevelopmentGroup
        from core.models import period_locked
        t = get_object_or_404(Transaction, pk=pk)
        reason = self._blocked_reason(t)
        if reason:
            messages.error(request, reason)
            return redirect("transaction_list")
        lock = period_locked(t.date)
        if lock:
            messages.error(request, f"{lock} is locked. Unlock the period first.")
            return redirect("transaction_list")
        depts = request.POST.getlist("department")
        amounts = request.POST.getlist("amount")
        groups = request.POST.getlist("dev_group")
        parts = []
        for i, did in enumerate(depts):
            amt = amounts[i] if i < len(amounts) else None
            if not did or amt in (None, ""):
                continue
            dept = Department.objects.filter(pk=did).first()
            gid = groups[i] if i < len(groups) else ""
            grp = DevelopmentGroup.objects.filter(pk=gid).first() if gid else None
            parts.append((dept, amt, grp))
        try:
            out = t.split_into(parts, request.user)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("transaction_split", pk=pk)
        messages.success(request, f"Split into {len(out)} allocations.")
        return redirect("transaction_list")


class TransactionShiftSabbathView(TreasurerRequiredMixin, View):
    """Move a contribution to the next or previous Sabbath WITHOUT changing its real
    transaction date — used for late/after-cutoff items so a closed Sabbath is
    never altered. Audit-tracked via history."""
    def post(self, request, pk):
        from django.shortcuts import get_object_or_404
        from django.urls import reverse
        import datetime as _dt
        from core.utils import sabbath_of, sabbath_week_of
        t = get_object_or_404(Transaction, pk=pk)
        direction = request.POST.get("dir", "next")
        current = t.service_sabbath or sabbath_of(t.date)
        new = current + _dt.timedelta(days=7 if direction == "next" else -7)
        from core.models import blocked_reasons
        blocked = blocked_reasons([t.date, current, new], check_sabbath=False)
        if blocked:
            messages.error(request, next(iter(blocked.values())))
            return redirect(request.META.get("HTTP_REFERER", reverse("transaction_list")))
        t.service_sabbath = new
        t.sabbath_week = sabbath_week_of(new)
        t.save(update_fields=["service_sabbath", "sabbath_week"])
        messages.success(request, f"Contribution moved to the Sabbath of {new:%d %b %Y} "
                                  f"(transaction date unchanged: {t.date:%d %b %Y}).")
        return redirect(request.META.get("HTTP_REFERER", reverse("transaction_list")))


class SabbathConfirmQueueView(DataEntryRequiredMixin, View):
    """Contributions imported after their service Sabbath had already passed — confirm
    whether each stays on that Sabbath or moves to the next one. Grouped per
    Sabbath so a whole import can be confirmed in one click."""
    template_name = "giving/sabbath_queue.html"

    def _qs(self):
        return (Transaction.objects.filter(sabbath_confirm_pending=True)
                .select_related("department", "member")
                .order_by("service_sabbath", "-date", "-id"))

    def get(self, request):
        from itertools import groupby
        qs = list(self._qs())
        groups = []
        for sab, items in groupby(qs, key=lambda t: t.service_sabbath):
            items = list(items)
            groups.append({"sabbath": sab, "items": items,
                           "count": len(items),
                           "total": sum((t.amount for t in items), Decimal(0))})
        return render(request, self.template_name, {"groups": groups,
                                                    "pending_total": len(qs)})

    def post(self, request):
        import datetime as _dt
        from core.models import next_open_sabbath, entry_blocked
        from core.utils import sabbath_week_of as _swk
        action = request.POST.get("action")
        ids = request.POST.getlist("txn")
        sab_raw = request.POST.get("sabbath")
        qs = Transaction.objects.filter(sabbath_confirm_pending=True)
        if sab_raw and not ids:        # whole-group action
            try:
                qs = qs.filter(service_sabbath=_dt.date.fromisoformat(sab_raw))
            except ValueError:
                qs = qs.none()
        elif ids:
            qs = qs.filter(id__in=ids)
        else:
            qs = qs.none()
        from core.models import blocked_reasons
        rows = list(qs.values_list("pk", "date", "service_sabbath"))
        blocked = blocked_reasons((d for _, day, sab in rows for d in (day, sab)),
                                  check_sabbath=False)
        if blocked:
            messages.warning(request, "Contributions in locked periods were left unchanged.")
            qs = qs.exclude(pk__in=[pk for pk, day, sab in rows
                                   if day in blocked or sab in blocked])
        n = 0
        if action == "keep":
            n = qs.update(sabbath_confirm_pending=False)
            messages.success(request, f"Kept {n} contribution(s) on their original Sabbath.")
        elif action == "move":
            for t in qs:
                target = next_open_sabbath(t.service_sabbath + _dt.timedelta(days=7))
                why = entry_blocked(target)
                if why:
                    messages.error(request, f"Could not move a contribution: {why}")
                    continue
                t.service_sabbath = target
                t.sabbath_week = _swk(target)
                t.sabbath_confirm_pending = False
                t.save(update_fields=["service_sabbath", "sabbath_week",
                                      "sabbath_confirm_pending"])
                n += 1
            messages.success(request, f"Moved {n} contribution(s) to the next Sabbath.")
        return redirect("sabbath_queue")


# ===========================================================================
# Allocation-rules Excel import (item 1)
# ===========================================================================
class RuleImportView(TreasurerRequiredMixin, View):
    """Bulk-load allocation rules from a spreadsheet: reference, match type, the
    fund (or split fund) to allocate to, and optional valid-from/to dates."""
    right = "manage_rules"
    template_name = "giving/rule_import.html"

    MATCH_LABELS = {
        "EXACT": "EXACT", "EXACTLY": "EXACT", "MATCHES EXACTLY": "EXACT", "IS": "EXACT",
        "STARTS": "STARTS", "STARTS WITH": "STARTS", "BEGINS": "STARTS", "PREFIX": "STARTS",
        "ENDS": "ENDS", "ENDS WITH": "ENDS", "SUFFIX": "ENDS",
        "CONTAINS": "CONTAINS", "INCLUDES": "CONTAINS", "HAS": "CONTAINS",
        "REGEX": "REGEX", "PATTERN": "REGEX", "MATCHES A PATTERN (REGEX)": "REGEX",
    }

    def get(self, request):
        if request.GET.get("download"):
            return self._download()
        return render(request, self.template_name, {"stage": "upload"})

    def post(self, request):
        if request.POST.get("apply"):
            return self._apply(request)
        return self._parse(request)

    def _download(self):
        import io, openpyxl
        from openpyxl.styles import Font, PatternFill
        from openpyxl.worksheet.datavalidation import DataValidation
        from django.http import HttpResponse
        from departments.models import Department
        from giving.models import SplitFund
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Rules"
        head = ["Reference", "Match type", "Fund", "Split fund", "Valid from", "Valid to"]
        ws.append(head)
        for c in range(1, len(head) + 1):
            ws.cell(1, c).font = Font(bold=True, color="FFFFFF")
            ws.cell(1, c).fill = PatternFill("solid", fgColor="1F5F4F")
        ws.append(["tithe", "Exact", "TITHE", "", "", ""])
        ws.append(["grp12dev", "Exact", "DEVELOPMENT", "", "", ""])
        ws.append(["expense1", "Starts with", "", "Combined Offering", "", ""])
        ref = wb.create_sheet("Lists")
        ref["A1"] = "Funds"; ref["A1"].font = Font(bold=True)
        funds = list(Department.objects.filter(active=True, selectable=True).order_by("name"))
        for i, d in enumerate(funds, start=2):
            ref.cell(i, 1, d.name)
        ref["B1"] = "Match types"; ref["B1"].font = Font(bold=True)
        for i, m in enumerate(["Exact", "Starts with", "Ends with", "Contains"], start=2):
            ref.cell(i, 2, m)
        ref["C1"] = "Split funds"; ref["C1"].font = Font(bold=True)
        splits = list(SplitFund.objects.filter(active=True).order_by("name"))
        for i, s in enumerate(splits, start=2):
            ref.cell(i, 3, s.name)
        nrows = 400
        if funds:
            dv = DataValidation(type="list", formula1=f"=Lists!$A$2:$A${len(funds)+1}", allow_blank=True)
            ws.add_data_validation(dv); dv.add(f"C2:C{nrows}")
        dvm = DataValidation(type="list", formula1="=Lists!$B$2:$B$5", allow_blank=True)
        ws.add_data_validation(dvm); dvm.add(f"B2:B{nrows}")
        if splits:
            dvs = DataValidation(type="list", formula1=f"=Lists!$C$2:$C${len(splits)+1}", allow_blank=True)
            ws.add_data_validation(dvs); dvs.add(f"D2:D{nrows}")
        ws.column_dimensions["A"].width = 24
        ws.column_dimensions["C"].width = 22
        ws.column_dimensions["D"].width = 20
        info = wb.create_sheet("How to fill this in")
        for i, line in enumerate([
            "Allocation rules import",
            "",
            "One row per rule. A rule sends a payment reference to a fund.",
            "  - Reference — the M-Pesa/bank reference text (e.g. tithe, grp12dev).",
            "      It is matched case- and space-insensitively.",
            "  - Match type — Exact / Starts with / Ends with / Contains. Use",
            "      'Contains' to catch variations (e.g. exp1, expense1 all contain 'exp1'?",
            "      pick the common fragment).",
            "  - Fund — the fund to allocate to (pick from the list). Leave blank if",
            "      you are using a Split fund instead.",
            "  - Split fund — if the reference should split across funds (e.g. a",
            "      combined offering), name it here and leave Fund blank.",
            "  - Valid from / Valid to — optional (YYYY-MM-DD). Leave both blank for a",
            "      permanent rule.",
            "",
            "Give either a Fund or a Split fund on each row, not both.",
            "Existing rules with the same reference are updated.",
        ], start=1):
            info.cell(i, 1, line)
        info.column_dimensions["A"].width = 76
        buf = io.BytesIO(); wb.save(buf)
        resp = HttpResponse(buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="allocation_rules_template.xlsx"'
        return resp

    def _parse(self, request):
        import openpyxl, datetime as dt
        from departments.models import Department
        from giving.models import SplitFund
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose a spreadsheet to upload.")
            return redirect("rule_import")
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:
            from core.utils import log_exception as _lx; _lx('giving/views.py')
            messages.error(request, "Could not read that file — please upload a .xlsx.")
            return redirect("rule_import")
        ws = wb["Rules"] if "Rules" in wb.sheetnames else wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            messages.error(request, "The sheet is empty.")
            return redirect("rule_import")
        header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]

        def col(*names):
            for n in names:
                if n in header:
                    return header.index(n)
            return None
        c_ref = col("reference", "ref")
        c_match = col("match type", "match", "type")
        c_fund = col("fund", "department")
        c_split = col("split fund", "split")
        c_from = col("valid from", "from")
        c_to = col("valid to", "to")
        if c_ref is None:
            messages.error(request, "Couldn't find a Reference column — use the template.")
            return redirect("rule_import")

        funds = {d.name.strip().lower(): d for d in Department.objects.all()}
        splits = {s.name.strip().lower(): s for s in SplitFund.objects.all()}

        def cell(r, idx):
            if idx is None or idx >= len(r) or r[idx] in (None, ""):
                return ""
            return str(r[idx]).strip()

        def pdate(r, idx):
            if idx is None or idx >= len(r) or r[idx] in (None, ""):
                return None
            v = r[idx]
            if isinstance(v, dt.datetime):
                return v.date().isoformat()
            if isinstance(v, dt.date):
                return v.isoformat()
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
                try:
                    return dt.datetime.strptime(str(v).strip(), fmt).date().isoformat()
                except ValueError:
                    continue
            return None

        plan = []
        for r in rows[1:]:
            ref = normalize_reference(cell(r, c_ref))
            if not ref:
                continue
            match = self.MATCH_LABELS.get(cell(r, c_match).upper(), "EXACT")
            fund_raw = cell(r, c_fund)
            split_raw = cell(r, c_split)
            fund = funds.get(fund_raw.lower()) if fund_raw else None
            split = splits.get(split_raw.lower()) if split_raw else None
            plan.append({
                "reference": ref, "match_type": match,
                "fund_raw": fund_raw, "fund_id": fund.id if fund else None,
                "fund_name": fund.name if fund else None,
                "split_raw": split_raw, "split_id": split.id if split else None,
                "split_name": split.name if split else None,
                "valid_from": pdate(r, c_from), "valid_to": pdate(r, c_to),
                "ok": bool(fund or split) and not (fund and split),
            })
        if not plan:
            messages.error(request, "No rules with a reference were found.")
            return redirect("rule_import")
        request.session["rule_import_plan"] = plan
        return render(request, self.template_name, {
            "stage": "review", "plan": plan,
            "ready": sum(1 for p in plan if p["ok"]),
            "problems": sum(1 for p in plan if not p["ok"]),
        })

    @db_tx.atomic
    def _apply(self, request):
        from departments.models import Department
        from giving.models import SplitFund
        plan = request.session.get("rule_import_plan")
        if not plan:
            messages.error(request, "Your import session expired — please upload again.")
            return redirect("rule_import")
        created = updated = skipped = 0
        for p in plan:
            if not p["ok"]:
                skipped += 1
                continue
            fund = Department.objects.filter(pk=p["fund_id"]).first() if p["fund_id"] else None
            split = SplitFund.objects.filter(pk=p["split_id"]).first() if p["split_id"] else None
            if not fund and not split:
                skipped += 1
                continue
            obj, was_created = AllocationRule.objects.update_or_create(
                reference=p["reference"],
                defaults={"match_type": p["match_type"], "department": fund,
                          "split_fund": split, "source": AllocationRule.Source.SEED,
                          "valid_from": p["valid_from"], "valid_to": p["valid_to"]})
            created += 1 if was_created else 0
            updated += 0 if was_created else 1
        request.session.pop("rule_import_plan", None)
        parts = [f"{created} rule(s) created"]
        if updated:
            parts.append(f"{updated} updated")
        if skipped:
            parts.append(f"{skipped} skipped (no fund, or both fund and split set)")
        messages.success(request, ", ".join(parts) + ".")
        return redirect("rule_list")


class CashEntryDeleteView(DataEntryRequiredMixin, View):
    """Delete a loose cash entry. A cash entry IS its ledger row (one Transaction),
    so this removes the single record — there's no separate copy to fall out of
    sync. Split cash entries delete all their parts together. Edits still happen
    at the ledger. Guarded: only manual CASH credits that aren't reconciled,
    reversed, receipted via an envelope, or in a locked period."""
    right = "record_giving"

    def post(self, request, pk):
        txn = get_object_or_404(Transaction, pk=pk)
        # only loose cash credits may be deleted here
        if txn.channel != Transaction.Channel.CASH or \
           txn.direction != Transaction.Direction.CREDIT:
            messages.error(request, "Only cash collections can be deleted here. "
                           "Use the ledger for other entries.")
            return redirect("cash_list")
        if _block_if_locked(request, txn.date):
            return redirect("cash_list")
        # don't delete something tied to other records or already reversed
        blockers = []
        if txn.is_reversed or txn.is_reversal:
            blockers.append("it has already been reversed")
        if getattr(txn, "processed_via_envelope", False):
            blockers.append("it was receipted via an envelope")
        if txn.envelope_lines.exists():
            blockers.append("it is linked to an envelope")
        if blockers:
            messages.error(request, "Can't delete this cash entry because "
                           + " and ".join(blockers) + ". Reverse it at the ledger instead.")
            return redirect("cash_list")
        siblings = list(txn.split_siblings()) + [txn]
        if _locked_split(request, siblings):
            return redirect("cash_list")
        from loans.services.corrections import transaction_reclassification_refusal
        for sibling in siblings:
            refusal = transaction_reclassification_refusal(sibling)
            if refusal:
                messages.error(request, refusal)
                return redirect("cash_list")
        n = len(siblings)
        with db_tx.atomic():
            for s in siblings:
                s.delete()
        messages.success(request,
            f"Cash entry deleted{f' ({n} split parts)' if n > 1 else ''}. "
            "The ledger row was removed with it.")
        return redirect("cash_list")


# --- Campaign fallback allocation -------------------------------------------
class CampaignListView(ReadAccessMixin, View):
    """Manage campaigns (e.g. Camp Meeting): their fund, trigger words and the
    member→group table used as a fallback when the normal rules miss."""
    template_name = "giving/campaign_list.html"

    def get(self, request):
        from giving.models import Campaign
        from departments.models import Department
        from django.db.models import Count
        camps = (Campaign.objects.select_related("department")
                 .annotate(n_members=Count("members", distinct=True),
                           n_txns=Count("transactions", distinct=True))
                 .order_by("-active", "name"))
        return render(request, self.template_name, {
            "campaigns": camps,
            "funds": Department.objects.filter(active=True, selectable=True).order_by("name"),
        })


class CampaignCreateView(DataEntryRequiredMixin, View):
    right = "manage_campaigns"
    def post(self, request):
        from giving.models import Campaign
        from departments.models import Department
        name = (request.POST.get("name") or "").strip()
        dept = Department.objects.filter(pk=request.POST.get("department")).first()
        triggers = (request.POST.get("triggers") or "").strip()
        if not name or not dept:
            messages.error(request, "A campaign needs a name and a fund.")
            return redirect("campaign_list")
        camp, created = Campaign.objects.get_or_create(
            name=name, defaults={"department": dept, "triggers": triggers})
        if not created:
            camp.department = dept
            camp.triggers = triggers
            camp.active = True
            camp.save()
        messages.success(request, f"Campaign “{name}” saved. Now upload its members.")
        return redirect("campaign_list")


class CampaignMemberImportView(DataEntryRequiredMixin, View):
    """Upload the Name / Mobile / Group sheet for a campaign. Reads .xlsx or .csv
    tolerantly, skips unusable rows and reports what happened — a bad row never
    aborts the whole upload."""
    right = "manage_campaigns"
    @staticmethod
    def _phone_cell(v):
        # a numeric phone cell arrives as int/float (e.g. 254791896792.0)
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v).strip()

    def _read(self, f):
        name = (getattr(f, "name", "") or "").lower()
        rows = []
        if name.endswith((".xlsx", ".xls")):
            import openpyxl
            ws = openpyxl.load_workbook(f, data_only=True).active
            data = list(ws.iter_rows(values_only=True))
            if not data:
                return rows
            hdr = [str(c).strip().lower() if c else "" for c in data[0]]
            ni = next((i for i, h in enumerate(hdr) if "name" in h), 0)
            pi = next((i for i, h in enumerate(hdr) if h in ("mobile", "phone", "msisdn")), 1)
            gi = next((i for i, h in enumerate(hdr) if "group" in h), 2)
            for r in data[1:]:
                nm = str(r[ni]).strip() if ni < len(r) and r[ni] not in (None, "") else ""
                rows.append((nm, self._phone_cell(r[pi] if pi < len(r) else None),
                             str(r[gi]).strip() if gi < len(r) and r[gi] else ""))
        else:
            import csv as _csv, io as _io
            for raw in _csv.DictReader(_io.TextIOWrapper(f.file, encoding="utf-8-sig")):
                row = {(k or "").strip().lower(): v for k, v in raw.items()}
                rows.append(((row.get("name") or "").strip(),
                             (row.get("mobile") or row.get("phone") or "").strip(),
                             (row.get("group") or "").strip()))
        return rows

    def post(self, request, pk):
        from giving.models import Campaign, CampaignMember
        camp = get_object_or_404(Campaign, pk=pk)
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose a .xlsx or .csv with Name, Mobile, Group columns.")
            return redirect("campaign_list")
        try:
            rows = self._read(f)
        except Exception:
            from core.utils import log_exception as _lx; _lx('giving/views.py')
            messages.error(request, "Could not read that file — use the sample layout "
                                    "(Name, Mobile, Group). Try downloading the sample.")
            return redirect("campaign_list")
        if not rows:
            messages.warning(request, "That file had no data rows.")
            return redirect("campaign_list")
        camp.members.all().delete()          # replace the table
        made = skipped = 0
        for nm, ph, grp in rows:
            if not nm:
                skipped += 1
                continue
            try:
                CampaignMember.objects.create(campaign=camp, name=nm, phone=ph, group=grp)
                made += 1
            except Exception:
                from core.utils import log_exception as _lx; _lx('giving/views.py')
                skipped += 1
        msg = f"Loaded {made} members into “{camp.name}”."
        if skipped:
            msg += f" {skipped} row(s) skipped (no name or unreadable)."
        (messages.success if made else messages.warning)(request, msg)
        return redirect("campaign_list")


class CampaignTemplateView(ReadAccessMixin, View):
    """Download a sample member-upload file (CSV)."""
    def get(self, request):
        import csv as _csv
        from django.http import HttpResponse
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="campaign_members_sample.csv"'
        w = _csv.writer(resp)
        w.writerow(["Name", "Mobile", "Group"])
        w.writerow(["Amos Ndegwa", "254791896792", "CAMP_1"])
        w.writerow(["Calvince Ouma", "0726410608", "CAMP_1"])
        w.writerow(["Caroline Nyalick", "254705321239", "CAMP_2"])
        return resp


class CampaignDeleteView(TreasurerRequiredMixin, View):
    """Delete a finished campaign: its member table goes; rows it allocated keep
    their group tag (campaign link is set null)."""
    right = "manage_campaigns"
    def post(self, request, pk):
        from giving.models import Campaign
        camp = get_object_or_404(Campaign, pk=pk)
        nm = camp.name
        camp.delete()
        messages.success(request, f"Campaign “{nm}” deleted. Past allocations keep their group tag.")
        return redirect("campaign_list")


class TransactionBulkReverseView(TreasurerRequiredMixin, View):
    """Bulk actions on several selected ledger entries at once: reverse them,
    or send them back to the review queue for re-allocation. Treasury never
    hard-deletes — each becomes a contra posting (and a linked envelope
    receipt is removed, its siblings reversed). Locked-period rows and ones
    already reversed (or that are themselves reversals) are skipped and
    counted."""
    right = "reverse_transactions"
    def post(self, request):
        ids = request.POST.getlist("ids")
        if not ids:
            messages.info(request, "No entries were selected.")
            return redirect(request.META.get("HTTP_REFERER") or "transaction_list")
        if request.POST.get("action") == "send_to_review":
            return self._send_to_review(request, ids)
        return self._reverse(request, ids)

    @db_tx.atomic
    def _reverse(self, request, ids):
        from core.models import period_locked
        reason = (request.POST.get("reason") or "").strip()
        done = skipped = 0
        from loans.services.corrections import transaction_reverse_refusal
        for t in Transaction.objects.filter(pk__in=ids):
            if (t.is_reversed or t.is_reversal or period_locked(t.date)
                    or _expense_refund_refusal(t) or transaction_reverse_refusal(t)):
                skipped += 1
                continue
            try:
                with db_tx.atomic():
                    t.reverse(request.user, reason=reason)
                    TransactionReverseView._delete_linked_envelope(t, request.user)
            except ValueError:
                skipped += 1
                continue
            done += 1
        msg = f"{done} entr{'y' if done == 1 else 'ies'} reversed (contra postings kept for audit)."
        if skipped:
            msg += f" {skipped} skipped (locked period, already reversed, or linked correction required)."
        (messages.success if done else messages.info)(request, msg)
        return redirect(request.META.get("HTTP_REFERER") or "transaction_list")

    @db_tx.atomic
    def _send_to_review(self, request, ids):
        """Groups selected entries by split family so ticking both siblings
        of the same split contribution still produces exactly one combined
        replacement, not two — the same underlying logic as
        TransactionSendToReviewView, applied to a multi-select batch."""
        reason = (request.POST.get("reason") or "").strip()
        seen_ids = set()
        groups_done = entries_done = skipped = 0
        total_combined = Decimal(0)
        for t in Transaction.objects.filter(pk__in=ids).order_by("id"):
            if t.pk in seen_ids:
                continue
            try:
                group_ids, group_total = _send_receipt_to_review(t, request.user, reason)
            except ValidationError:
                skipped += 1
                continue
            seen_ids.update(group_ids)
            entries_done += len(group_ids)
            total_combined += group_total
            groups_done += 1

        if groups_done:
            messages.success(request,
                f"{entries_done} entr{'y' if entries_done == 1 else 'ies'} reversed and "
                f"combined into {groups_done} new entr{'y' if groups_done == 1 else 'ies'} "
                f"(total {total_combined:,.2f}) in the review queue."
                + (f" {skipped} skipped." if skipped else ""))
            return redirect("queue")
        messages.info(request, "Nothing could be sent back to review (already in "
                              "review, already reversed, or the period is locked).")
        return redirect(request.META.get("HTTP_REFERER") or "transaction_list")


class RuleEditView(DataEntryRequiredMixin, View):
    """Edit an allocation rule (reference / match type / target fund)."""
    right = "manage_rules"
    template_name = "giving/rule_form.html"

    def get(self, request, pk):
        rule = get_object_or_404(AllocationRule, pk=pk)
        return render(request, self.template_name,
                      {"form": RuleForm(instance=rule), "edit_obj": rule})

    def post(self, request, pk):
        rule = get_object_or_404(AllocationRule, pk=pk)
        form = RuleForm(request.POST, instance=rule)
        if form.is_valid():
            form.instance.reference = normalize_reference(form.instance.reference)
            form.save()
            messages.success(request, "Rule updated.")
            return redirect("rule_list")
        return render(request, self.template_name, {"form": form, "edit_obj": rule})


# ===================== Development-group reference patterns (#8) =============
class DevPatternForm(forms.ModelForm):
    class Meta:
        from giving.models import DevGroupPattern
        model = DevGroupPattern
        fields = ["label", "pattern", "kind", "enabled", "sort_order", "note"]
        widgets = {"kind": forms.Select(attrs={"class": "field--select"})}


class DevExemptionForm(forms.ModelForm):
    class Meta:
        from giving.models import DevGroupExemption
        model = DevGroupExemption
        fields = ["label", "kind", "value", "enabled", "note"]
        widgets = {"kind": forms.Select(attrs={"class": "field--select"})}


class DevPatternListView(TreasurerRequiredMixin, View):
    """Manage the regexes that recognise development-group references, and the
    exemptions that keep false matches (e.g. ``aymissiongrp2``) out of
    development, with a live tester for both."""
    template_name = "giving/dev_patterns.html"

    def get(self, request):
        from giving.models import DevGroupPattern, DevGroupExemption
        from giving.services.allocation import (normalize_reference, detect_dev_group,
                                                is_dev_exempt)
        patterns = DevGroupPattern.objects.all()
        exemptions = DevGroupExemption.objects.all()
        sample = request.GET.get("test", "")
        result = None
        if sample:
            norm = normalize_reference(sample)
            exempt = is_dev_exempt(norm)
            hit = detect_dev_group(norm)
            if hit and hit[0] == "NUMBER":
                result = {"ok": True, "msg": f"Matches → development group {hit[1]}.",
                          "norm": norm}
            elif hit and hit[0] == "WORD":
                result = {"ok": True, "msg": "Matches as development (no number) → "
                          "booked to development, awaiting a group.", "norm": norm}
            elif exempt:
                # Would have matched a pattern, or merely sits under an exemption
                # that fires first — either way, development detection skips it.
                which = next((ex.label for ex in exemptions
                              if ex.enabled and ex.matches(norm)), "an exemption")
                result = {"ok": False, "msg": f"Exempted by “{which}” — not treated "
                          "as development giving.", "norm": norm}
            else:
                result = {"ok": False, "msg": "No development pattern matches this "
                          "reference.", "norm": norm}
        return render(request, self.template_name, {
            "patterns": patterns, "exemptions": exemptions,
            "form": DevPatternForm(), "exemption_form": DevExemptionForm(),
            "sample": sample, "result": result})

    def post(self, request):
        from giving.models import DevGroupPattern, DevGroupExemption
        if request.POST.get("form") == "exemption":
            pk = request.POST.get("id")
            instance = DevGroupExemption.objects.filter(pk=pk).first() if pk else None
            form = DevExemptionForm(request.POST, instance=instance)
            ok_msg = "Exemption saved." if instance else "Exemption added."
        else:
            pk = request.POST.get("id")
            instance = DevGroupPattern.objects.filter(pk=pk).first() if pk else None
            form = DevPatternForm(request.POST, instance=instance)
            ok_msg = "Pattern saved." if instance else "Pattern added."
        if form.is_valid():
            obj = form.save(commit=False)
            if not obj.created_by_id:
                obj.created_by = request.user
            try:
                obj.full_clean()
            except Exception as exc:  # noqa: BLE001
                from django.core.exceptions import ValidationError
                msg = "; ".join(m for v in exc.message_dict.values() for m in v) \
                    if isinstance(exc, ValidationError) else str(exc)
                messages.error(request, msg)
                return redirect("dev_patterns")
            obj.save()
            messages.success(request, ok_msg)
        else:
            messages.error(request, "; ".join(
                f"{f}: {', '.join(e)}" for f, e in form.errors.items()))
        return redirect("dev_patterns")


class DevPatternToggle(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from giving.models import DevGroupPattern
        p = get_object_or_404(DevGroupPattern, pk=pk)
        p.enabled = not p.enabled
        p.save()
        messages.success(request, f"{p.label} {'enabled' if p.enabled else 'disabled'}.")
        return redirect("dev_patterns")


class DevPatternDelete(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from giving.models import DevGroupPattern
        p = get_object_or_404(DevGroupPattern, pk=pk)
        p.delete()
        messages.success(request, "Pattern removed.")
        return redirect("dev_patterns")


class DevExemptionToggle(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from giving.models import DevGroupExemption
        ex = get_object_or_404(DevGroupExemption, pk=pk)
        ex.enabled = not ex.enabled
        ex.save()
        messages.success(request,
            f"{ex.label} {'enabled' if ex.enabled else 'disabled'}.")
        return redirect("dev_patterns")


class DevExemptionDelete(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from giving.models import DevGroupExemption
        ex = get_object_or_404(DevGroupExemption, pk=pk)
        ex.delete()
        messages.success(request, "Exemption removed.")
        return redirect("dev_patterns")


# ===================== Allocation-rule lifecycle (#9) =======================
class RuleArchiveView(TreasurerRequiredMixin, View):
    """Archive a single rule (soft) or, with ?action=restore, bring it back."""
    right = "manage_rules"
    def post(self, request, pk):
        rule = get_object_or_404(AllocationRule, pk=pk)
        if request.POST.get("action") == "restore":
            rule.restore()
            messages.success(request, "Rule restored — it can allocate giving again.")
        else:
            rule.archive()
            messages.success(request, "Rule archived — kept for the audit trail but "
                "no longer used for new giving.")
        return redirect(f"{reverse_lazy('rule_list')}?view="
                        f"{request.POST.get('view', 'active')}")


class RuleArchiveExpiredView(TreasurerRequiredMixin, View):
    """Bulk-archive every rule whose validity window has already ended."""
    right = "manage_rules"
    def post(self, request):
        import datetime as _d
        qs = AllocationRule.objects.filter(archived=False, valid_to__lt=_d.date.today())
        n = 0
        for r in qs:
            r.archive(); n += 1
        messages.success(request, f"Archived {n} expired rule{'s' if n != 1 else ''}.")
        return redirect("rule_list")


class AllocationSettingsView(TreasurerRequiredMixin, View):
    """Allocation & categories — its own page.

    Moved out of Settings → Channels, where it sat as a card among bank
    accounts and opening balances that have nothing to do with it. Allocation is
    a *rules* concern: it belongs next to the allocation rules and the
    development-group patterns a treasurer manages, not buried in a settings tab
    they open once a year.

    The old dev-group "extra prefixes" field is gone from here. It built exactly
    the regex a DevGroupPattern of kind NUMBERED builds, but could not be
    labelled, ordered, disabled or audited — two places to configure one
    behaviour, neither able to see the other. Migration `giving.0025` turned
    whatever any church had configured into real patterns on the
    Development-group patterns page, which is where such things now live.
    """
    right = "manage_rules"
    template_name = "giving/allocation_settings.html"

    def get(self, request):
        from giving.forms import AllocationSettingsForm
        from core.models import SiteConfig
        return render(request, self.template_name,
                      {"form": AllocationSettingsForm(instance=SiteConfig.get())})

    def post(self, request):
        from giving.forms import AllocationSettingsForm
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        form = AllocationSettingsForm(request.POST, instance=cfg)
        if form.is_valid():
            cfg.save(update_fields=[*form.Meta.fields, "updated_at"])
            messages.success(request, "Allocation settings saved.")
            return redirect("allocation_settings")
        messages.error(request, "Check the form.")
        return render(request, self.template_name, {"form": form})


def _sms_enabled():
    from core.models import SiteConfig
    return SiteConfig.get().sms_active


class CampaignDetailView(ReadAccessMixin, View):
    """One campaign: the sheet that was uploaded, and its groups.

    The list page could say how many members a campaign had but not who they
    were, so an uploaded sheet was effectively write-only — a treasurer could
    not check that the groups had come through correctly, which is the first
    thing anyone wants to do after an import.
    """
    template_name = "giving/campaign_detail.html"

    def get(self, request, pk):
        import datetime as _dt
        from django.db.models import Sum
        from core.utils import parse_period
        from giving.models import Campaign
        from giving.services import campaign_sms

        campaign = get_object_or_404(
            Campaign.objects.select_related("department"), pk=pk)
        # Year-to-date by default — campaigns run for months, and "who has
        # given" is rarely answered by looking only at the current calendar
        # month. Explicit start/end (or a period preset) still win.
        if not any(request.GET.get(k)
                   for k in ("start", "end", "period", "year", "month")):
            today = _dt.date.today()
            start, end = _dt.date(today.year, 1, 1), today
        else:
            start, end = parse_period(request)

        progress = campaign_sms.group_progress(campaign)
        groups = progress
        behind = [r for r in progress if r["behind"]]
        met = [r for r in progress if r["has_target"] and not r["behind"]]
        # What has already gone to each group, so a treasurer can see it before
        # composing another one.
        history = {g["name"]: campaign_sms.recent_sends(campaign, g["name"], limit=3)
                   for g in groups}
        for g in groups:
            g["history"] = history.get(g["name"], [])
        period_txns = campaign.transactions.filter(
            date__gte=start, date__lte=end)
        members = list(campaign.members.order_by("group", "name"))
        giving = campaign_sms.member_contributions(campaign, start, end)
        dormant = 0
        for m in members:
            row = giving.get(m.id) or {}
            m.contributed = row.get("amount") or 0
            m.n_gifts = row.get("count") or 0
            if m.n_gifts == 0:
                dormant += 1
        for g in groups:
            for m in g["members"]:
                row = giving.get(m.id) or {}
                m.contributed = row.get("amount") or 0
                m.n_gifts = row.get("count") or 0
        export = request.GET.get("export")
        if export in ("members_xlsx", "ungrouped_xlsx"):
            from django.utils.text import slugify
            from reports.exports import xlsx_response

            header = [
                "Member", "Group", "Rallying code", "Contributions",
                "Amount contributed", "Phone", "Status",
            ]
            slug = slugify(campaign.name) or "campaign"
            if export == "members_xlsx":
                data = [
                    [
                        m.name, m.group or "", m.match_code or "", m.n_gifts,
                        float(m.contributed), m.phone or "",
                        "Active giver" if m.n_gifts else "Dormant",
                    ]
                    for m in members
                ]
                filename = (
                    f"{slug}_member_giving_{start:%Y%m%d}_{end:%Y%m%d}.xlsx"
                )
                title = (
                    f"{campaign.name} — member giving, "
                    f"{start:%d %b %Y} to {end:%d %b %Y}"
                )
            else:
                # Givers in the selected period who are not on any group in
                # the uploaded sheet. Same columns as the member workbook so
                # the two can be read side by side.
                data = [
                    [
                        r["name"], "", "", r["count"],
                        float(r["amount"]), r["phone"] or "",
                        "Not in a group",
                    ]
                    for r in campaign_sms.ungrouped_contributors(
                        campaign, start, end)
                ]
                filename = (
                    f"{slug}_not_in_a_group_{start:%Y%m%d}_{end:%Y%m%d}.xlsx"
                )
                title = (
                    f"{campaign.name} — contributed, not in a group, "
                    f"{start:%d %b %Y} to {end:%d %b %Y}"
                )
            return xlsx_response(filename, header, data, title=title)
        return render(request, self.template_name, {
            "campaign": campaign,
            "groups": groups,
            "members": members,
            "start": start,
            "end": end,
            "dormant_count": dormant,
            "total_members": sum(g["count"] for g in groups),
            "total_reachable": sum(g["reachable"] for g in groups),
            "n_txns": period_txns.count(),
            "raised": period_txns.aggregate(t=Sum("amount"))["t"] or 0,
            "placeholders": campaign_sms.PLACEHOLDERS,
            "sms_enabled": _sms_enabled(),
            # Writing to the whole campaign at once. Worth its own box rather
            # than a checkbox on a group's: it is a different-sized action, and
            # the count beside the button is what makes that plain before the
            # press rather than after it.
            "all_groups_token": campaign_sms.ALL_GROUPS,
            "all_groups_history": campaign_sms.recent_sends(
                campaign, campaign_sms.ALL_GROUPS, limit=3),
            # Chasing the groups still short of the target set on the fund's
            # budget page. Computed here so the button can say how many groups
            # and how much — a "remind the ones behind" button that does not
            # say who is behind is asking for a blind press.
            "behind_token": campaign_sms.BEHIND_TARGET,
            "progress": progress,
            "behind": behind,
            "behind_short": sum((r["short"] for r in behind), 0),
            "behind_reachable": sum(
                (r["reachable"] for r in behind), 0),
            "any_targets": any(r["has_target"] for r in progress),
            "behind_history": campaign_sms.recent_sends(
                campaign, campaign_sms.BEHIND_TARGET, limit=3),
            # And the other half: the groups that got there. Same shape as the
            # chase above, because thanking people who finished is the same
            # sized action as chasing people who have not — and a church whose
            # members only hear from the treasurer when they are short is
            # teaching them what a message from the treasurer means.
            "met_token": campaign_sms.TARGET_MET,
            "met": met,
            "met_raised": sum((r["collected"] for r in met), 0),
            "met_reachable": sum((r["reachable"] for r in met), 0),
            "met_history": campaign_sms.recent_sends(
                campaign, campaign_sms.TARGET_MET, limit=3),
        })


class CampaignMemberAddView(DataEntryRequiredMixin, View):
    """Append one register member to a campaign sheet (no wipe/replace).

    Picks from the Member register + a DevelopmentGroup; phone is required
    (autofilled from the member when known).
    """
    right = "manage_campaigns"

    def post(self, request, pk):
        from departments.models import DevelopmentGroup
        from giving.models import Campaign, CampaignMember
        from members.models import Member, normalize_phone

        campaign = get_object_or_404(Campaign, pk=pk)
        member = get_object_or_404(
            Member.objects.select_related("dev_group"),
            pk=request.POST.get("member"), active=True)
        phone = normalize_phone(request.POST.get("phone") or "") or ""
        if not phone:
            phone = normalize_phone(member.receipt_phone or member.phone or "") or ""
        if not phone:
            messages.error(
                request,
                f"{member.name} has no phone on file — enter an M-PESA number.")
            return redirect("campaign_detail", pk=pk)

        group_label = (request.POST.get("group_label") or "").strip()[:40]
        grp_id = request.POST.get("dev_group")
        if grp_id:
            dg = DevelopmentGroup.objects.filter(pk=grp_id, active=True).first()
            if dg:
                group_label = (dg.label or "")[:40]
        if not group_label and member.dev_group_id:
            group_label = (member.dev_group.label or "")[:40]

        existing = None
        if phone:
            existing = (CampaignMember.objects
                        .filter(campaign=campaign, phone=phone).first())
        if existing is None:
            existing = (CampaignMember.objects
                        .filter(campaign=campaign, name_key=member.name_key)
                        .first())

        if existing:
            existing.name = member.name
            existing.phone = phone
            existing.group = group_label
            existing.save()
            messages.success(
                request,
                f"Updated {existing.name} on the sheet"
                + (f" (group {group_label})" if group_label else "")
                + f" — code {existing.match_code}.")
        else:
            row = CampaignMember.objects.create(
                campaign=campaign, name=member.name, phone=phone,
                group=group_label)
            messages.success(
                request,
                f"Added {row.name} to the sheet"
                + (f" (group {group_label})" if group_label else "")
                + f" — code {row.match_code}.")
        return redirect("campaign_detail", pk=pk)


class CampaignGroupSmsView(TreasurerRequiredMixin, View):
    """Write to one group.

    Treasurer-level on purpose. This is the only action in the application that
    costs money on every press and cannot be recalled, so it sits with the role
    that answers for spending rather than with general data entry.

    Two steps, always: compose then confirm. The confirmation screen is built
    from the same resolution the send uses, so the number on the button is the
    number of messages that will leave.
    """
    template_name = "giving/campaign_sms_confirm.html"

    def post(self, request, pk):
        from giving.models import Campaign
        from giving.services import campaign_sms

        campaign = get_object_or_404(Campaign, pk=pk)
        group = (request.POST.get("group") or "").strip()
        template = (request.POST.get("message") or "").strip()

        if not template:
            messages.error(request, "Write the message first.")
            return redirect("campaign_detail", pk=pk)

        if request.POST.get("confirm") != "yes":
            plan = campaign_sms.preview(campaign, group, template)
            if not plan["count"]:
                messages.error(
                    request,
                    "Nobody on this campaign has a usable phone number, so "
                    "there is nothing to send."
                    if group == campaign_sms.ALL_GROUPS else
                    "Nobody in that group has a usable phone number, so there "
                    "is nothing to send.")
                return redirect("campaign_detail", pk=pk)
            return render(request, self.template_name, {
                "campaign": campaign, "group": group, "message": template,
                "group_label": campaign_sms.group_label(group),
                # "spans more than one group", not "is the all-groups send" —
                # chasing the groups behind target is equally a multi-group
                # send, and the confirmation screen has the same job for both:
                # show which groups, and show each one's own figures.
                "all_groups": group in (campaign_sms.ALL_GROUPS,
                                        campaign_sms.BEHIND_TARGET),
                "behind_send": group == campaign_sms.BEHIND_TARGET,
                "group_breakdown": campaign_sms.breakdown(plan),
                "gap_members": campaign_sms.gap_warning(plan, template),
                "plan": plan,
                # Not a block — a church may legitimately repeat a reminder —
                # but the person about to press send should know they are
                # repeating it.
                "duplicate": campaign_sms.already_sent(campaign, group, template),
                "recent": campaign_sms.recent_sends(campaign, group, limit=3),
                "sms_enabled": _sms_enabled(),
            })

        from core.services import jobs
        if jobs.enabled():
            job = jobs.enqueue_campaign_sms(campaign, group, template, user=request.user)
            messages.success(request, f"{job.total} message(s) queued. They go out in "
                             "the background; this page shows how far it has got.")
            return redirect("job_detail", pk=job.pk)
        result = campaign_sms.send(campaign, group, template, user=request.user)
        parts = [f"{result['sent']} message(s) sent to "
                 f"{campaign_sms.group_label(group)}"]
        if result["failed"]:
            parts.append(f"{result['failed']} failed")
        if result["skipped"]:
            parts.append(f"{result['skipped']} had no phone number")
        messages.success(request, ", ".join(parts) + ".")
        return redirect("campaign_detail", pk=pk)
