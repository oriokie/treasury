from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction as db_tx
from django.db.models import Sum
from django.shortcuts import redirect
from django.views.generic import ListView, DetailView, FormView

from core.models import blocked_reasons, period_locked
from core.permissions import (DataEntryRequiredMixin, ReadAccessMixin,
                              TreasurerRequiredMixin)
from .forms import UploadForm
from .models import StatementImport
from .services.importer import run_import
from .services.periods import LockedBankPeriod, require_open_periods


class StatementListView(ReadAccessMixin, ListView):
    model = StatementImport
    template_name = "statements/list.html"

    def get_context_data(self, **kwargs):
        from django.utils import timezone as _tz
        ctx = super().get_context_data(**kwargs)
        ctx["today_str"] = _tz.localdate().isoformat()
        return ctx
    context_object_name = "imports"
    paginate_by = 25


class StatementUploadView(DataEntryRequiredMixin, FormView):
    right = "import_statements"
    template_name = "statements/upload.html"
    form_class = UploadForm

    def form_valid(self, form):
        f = form.cleaned_data["file"]
        bank_account = form.cleaned_data.get("bank_account")
        force_sabbath = form.cleaned_data.get("service_sabbath")
        imp = StatementImport.objects.create(
            uploaded_by=self.request.user, filename=f.name, file=f,
            bank_account=bank_account)
        # In the background when Settings say so (B6): the file is already
        # stored on the import row, so the job only needs to name it.
        from core.services import jobs
        if jobs.enabled():
            job = jobs.enqueue_import(imp, user=self.request.user,
                                      force_sabbath=force_sabbath)
            messages.success(self.request, "The statement is queued and will be "
                             "imported in the background. This page shows its progress.")
            return redirect("job_detail", pk=job.pk)
        imp.file.seek(0)
        content = imp.file.read()
        run_import(imp, content, f.name, bank_account=bank_account,
                   force_sabbath=force_sabbath)
        if imp.status == StatementImport.Status.FAILED:
            messages.error(self.request, f"Import failed: {imp.error_detail}")
        else:
            messages.success(
                self.request,
                f"Imported {imp.imported}, queued {imp.queued_for_review}, "
                f"skipped {imp.duplicates_skipped} duplicate(s).")
        return redirect("statement_detail", pk=imp.pk)


class ImportStatusView(ReadAccessMixin, DetailView):
    model = StatementImport
    template_name = "statements/detail.html"
    context_object_name = "imp"

    def get_context_data(self, **kwargs):
        from giving.models import Transaction as _T
        ctx = super().get_context_data(**kwargs)
        base = _T.objects.filter(statement_import=self.object)
        ctx["auto_pending"] = base.active().filter(confirmed=False).count()
        # The rows this import actually created, so "View" opens the entries
        # that were added rather than only their counts. Capped — a very large
        # statement should not render ten thousand rows into one page — with the
        # ledger (filtered to this import) one click away for the full set.
        ctx["rows"] = (base.select_related("department", "member", "bank_account")
                       .order_by("-date", "-id")[:500])
        ctx["row_count"] = base.count()
        return ctx


# ---- Bank reconciliation sheet ----
from decimal import Decimal
from django.contrib import messages
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import ListView

from core.permissions import ReadAccessMixin, DataEntryRequiredMixin
from giving.models import Transaction
from .models import BankReconciliation, ReconciliationItem
from .forms import BankReconciliationForm, ReconciliationItemForm


import contextlib


@contextlib.contextmanager
def reconciliation_basis(on):
    """Every figure on a reconciliation worksheet is read the same way: dated up
    to the statement date, valued as the books now stand.

    "As the books now stand" is the part that took three attempts to get right.
    A cash book is COMPLETED AFTER THE FACT — July's expenses are keyed in
    during August and belong in July — so rebuilding the balance from what the
    system happened to know on 31 July drops every one of them and leaves the
    cash-book figure too high by exactly that much. That is what 3.41.2 did, and
    why the reconciliation stopped agreeing with the dashboard.

    So the balances are never reconstructed. What IS asked of history is one
    much smaller question, in ``balances.receipted_after``: had this particular
    bank line been receipted yet on that date? That is a fact about one row's
    flags, it is the only thing the Sabbath route needs, and a row whose history
    does not reach back is left out rather than guessed at.

    The invariant the worksheet has to keep, whichever route receipted the money
    and whenever the sheet is prepared: the money is in the cash book or in
    suspense — never both, never neither.
    """
    yield on


def _ledger_bank_balance(up_to_date):
    """Cash-book balance per the books, as of a date — the same figure the
    Statement of Financial Position shows as "cash" for that date, computed
    the same way (reports.services.balances.department_summary), so it can
    never drift from the SOFP. This is the figure the bank statement
    reconciles *to* via cash-at-hand, unpresented cheques and
    unremitted-trust adjustments — NOT the raw bank-credit total."""
    from departments.models import current_cash_position
    return current_cash_position(up_to_date)


def _recon_diagnostic(up_to_date):
    """Explain the cash-book balance and surface the things that most often make a
    post-import reconciliation refuse to balance: contributions received into the bank that
    are not (yet) in the book — still in the review queue, awaiting Sabbath
    confirmation, or unconfirmed — and bank money excluded as envelope detail."""
    from departments.models import total_opening_cash_position, current_cash_position
    from reports.services.balances import (transfers_in_by_department,
                                           transfers_out_by_department)
    from cashbook.services.refunds import awaiting_match_q, counted_refunds
    from reports.services import spend
    opening = total_opening_cash_position()
    base = Transaction.objects.filter(date__lte=up_to_date, is_reversal=False,
                                      is_reversed=False, direction=Transaction.Direction.CREDIT)
    income = (base.filter(confirmed=True, excluded_from_income=False)
              .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    # net of refunds, as the book balance is
    expenses = spend.total(end=up_to_date)
    # Recorded as returned through the bank, but no bank credit matched to it.
    # The book has the money; the bank may not, or its credit may still be
    # queued and counted in suspense as well.
    unmatched_refunds = (counted_refunds().filter(awaiting_match_q(), date__lte=up_to_date)
                         .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    # net fund transfers up to the date — zero-sum between two real funds, but
    # shown explicitly so opening + income - expenses + transfers ties exactly
    # to "book" below, the same way department_summary() accounts for them
    transfers = (sum(transfers_in_by_department(None, up_to_date).values(), Decimal(0))
                 - sum(transfers_out_by_department(None, up_to_date).values(), Decimal(0)))
    # money at the bank but NOT in the book balance
    unconfirmed = (base.filter(confirmed=False)
                   .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    in_review = (base.filter(allocation_status=Transaction.Status.REVIEW)
                 .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    # Sabbath-pending gifts that are NOT also off-book (unconfirmed / in review):
    # these are already in the cash book — only their Sabbath label is unsettled,
    # so they do NOT explain a reconciliation gap. Shown for awareness only.
    sab_pending = (base.filter(sabbath_confirm_pending=True, confirmed=True)
                   .exclude(allocation_status=Transaction.Status.REVIEW)
                   .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    excluded = (base.filter(excluded_from_income=True)
                .aggregate(t=Sum("amount"))["t"] or Decimal(0))
    # the true, exact book balance — see current_cash_position()'s docstring
    # for why this (not a hand-rebuilt opening+income-expenses+transfers sum)
    # is the authoritative figure; the components above are shown for
    # transparency and should already tie to it via +transfers
    book = current_cash_position(up_to_date)
    # Banked on or before the date and receipted afterwards: in the bank that
    # day, in a fund only later. The commonest cause of a month-end difference
    # once everything else is confirmed.
    from reports.services.balances import receipted_after
    try:
        late_receipted = receipted_after(up_to_date)
    except Exception:  # noqa: BLE001 — a diagnostic must never break the page
        late_receipted = Decimal(0)
    return {
        "opening": opening, "income": income, "expenses": expenses,
        "transfers": transfers, "book": book,
        "receipted_after": late_receipted,
        "unmatched_refunds": unmatched_refunds,
        "unconfirmed": unconfirmed, "in_review": in_review,
        "sab_pending": sab_pending, "excluded": excluded,
        # only genuinely off-book money widens a reconciliation gap
        "off_book_total": unconfirmed + in_review,
    }


class ReconciliationListView(ReadAccessMixin, ListView):
    model = BankReconciliation
    template_name = "statements/reconciliation_list.html"
    context_object_name = "reconciliations"

    def get_queryset(self):
        sheets = super().get_queryset().prefetch_related("items").order_by("-statement_date", "-pk")
        locked = blocked_reasons((r.statement_date for r in sheets), check_sabbath=False)
        for rec in sheets:
            rec.locked = rec.statement_date in locked
        return sheets


def suggested_bank_balance(on):
    """What the bank said the account held as at `on`, for pre-filling a new
    reconciliation. Returns ``(balance_or_None, note)``.

    Typing the closing balance by hand is where a reconciliation goes wrong
    before it starts — a transposed digit here sends the treasurer hunting for
    a difference that was never in the books. The register already holds the
    bank's own running balance, so when it can answer the date being
    reconciled, it answers.

    It is a suggestion and not a fact: the field stays editable, and the note
    says which date the figure actually came from, because a balance three
    weeks stale is still the bank's last word but must not be presented as the
    closing position.
    """
    from statements.services import register as register_svc
    try:
        reg = register_svc.balance_asof(on)
        live = register_svc.live_balance_asof(on)
    except Exception:  # noqa: BLE001 — a suggestion must never break the form
        from core.utils import log_exception as _lx
        _lx("recon balance suggestion")
        return None, ""
    # Whichever of the two is nearer the date asked about, matching how the
    # bank position elsewhere chooses between them.
    options = [c for c in (reg, live) if c.get("balance") is not None
               and c.get("as_at") is not None]
    if not options:
        return None, (reg.get("reason") or live.get("reason") or "")
    best = max(options, key=lambda c: c["as_at"])
    note = f"From the bank register, as at {best['as_at']:%d %b %Y}"
    stale = best.get("stale_days") or 0
    if stale:
        note += f" — {stale} day(s) before the date you are reconciling"
    return best["balance"], note + "."


#: How old the bank's latest balance may be and still set a new worksheet's
#: date. Older than this it is not "recent": the worksheet opens on today and
#: the note beside the balance says how stale the suggestion is.
RECENT_BALANCE_DAYS = 31


def default_statement_date(today=None):
    """The date a new worksheet opens on, with the balance to suggest for it.
    Returns ``(date, balance_or_None, note)``.

    Today, when the bank has given a balance for today (the live feed usually
    has). Otherwise the date of the bank's most recent balance, so the date and
    the figure pre-filled beside it describe the same moment: a worksheet dated
    today against a balance from last Thursday would be out by every movement
    in between before the treasurer had touched it. With no balance on record
    at all (or none in the last month), today, and the field is left for the
    treasurer to check.
    """
    from django.utils import timezone
    today = today or timezone.localdate()
    balance, note = suggested_bank_balance(today)
    if balance is None:
        return today, None, note
    from statements.services import register as register_svc
    as_at = None
    try:
        for src in (register_svc.balance_asof(today),
                    register_svc.live_balance_asof(today)):
            if src.get("balance") is not None and src.get("as_at") is not None:
                as_at = src["as_at"] if as_at is None else max(as_at, src["as_at"])
    except Exception:  # noqa: BLE001 — a default must never break the form
        from core.utils import log_exception as _lx
        _lx("recon default date")
        as_at = None
    if as_at is None or as_at >= today or (today - as_at).days > RECENT_BALANCE_DAYS:
        # Today's own balance, or nothing recent enough to stand in for it (the
        # note then says how old the suggested figure is).
        return today, balance, note
    # The most recent balance is a few days old: open on its date instead.
    balance, note = suggested_bank_balance(as_at)
    return as_at, balance, note


@db_tx.atomic
def start_reconciliation(*, statement_date, bank_balance, user,
                         book_balance=None, notes=""):
    """Create a reconciliation worksheet and populate its managed items.

    The single path — the view calls this and so should anything else, because
    the correctness of a worksheet is a property of ALL its figures being read
    from one moment, and that is a property of this function rather than of
    each caller remembering.
    """
    require_open_periods(statement_date)
    with reconciliation_basis(statement_date):
        if book_balance is None:
            book_balance = _ledger_bank_balance(statement_date)
        rec = BankReconciliation.objects.create(
            statement_date=statement_date, bank_balance=bank_balance,
            book_balance=book_balance, notes=notes, created_by=user)
    # creating=True: the book balance on a brand-new sheet is the one just
    # read or typed, so no suspense line can have "moved out of" it yet.
    _sync_managed_recon_items(rec, creating=True)
    return rec


class ReconciliationCreateView(DataEntryRequiredMixin, View):
    template_name = "statements/reconciliation_new.html"

    def get(self, request):
        import datetime as _dt
        raw = request.GET.get("statement_date")
        default_date = None
        if raw:
            try:
                default_date = _dt.date.fromisoformat(raw)
            except ValueError:
                pass
        if default_date is None:
            default_date, balance, note = default_statement_date()
        else:
            balance, note = suggested_bank_balance(default_date)
        form = BankReconciliationForm(initial={
            "statement_date": default_date,
            "bank_balance": balance,        # None leaves the field blank
        })
        return render(request, self.template_name, {
            "form": form, "balance_note": note,
            "balance_suggested": balance is not None,
            "balance_url": reverse("reconciliation_balance")})

    def post(self, request):
        form = BankReconciliationForm(request.POST)
        if form.is_valid():
            draft = form.save(commit=False)
            try:
                rec = start_reconciliation(
                    statement_date=draft.statement_date,
                    bank_balance=draft.bank_balance,
                    book_balance=draft.book_balance,
                    notes=draft.notes, user=request.user)
            except LockedBankPeriod as exc:
                form.add_error("statement_date", exc)
                return self._invalid(request, form)
            except _ReconciliationUnavailable:
                form.add_error(None, "Adjustments could not be calculated. No worksheet was saved. Please retry.")
                return self._invalid(request, form)
            _maybe_auto_lock_on_reconciled(rec, request)
            messages.success(request, "Reconciliation saved.")
            # Skip the detail view's immediate re-sync — create already synced.
            # Without this flag, "Start reconciliation" paid the expensive
            # managed-item pass twice in one click.
            return redirect(
                f"{reverse('reconciliation_detail', args=[rec.pk])}?just_created=1")
        return self._invalid(request, form)

    def _invalid(self, request, form):
        return render(request, self.template_name, {
            "form": form, "balance_url": reverse("reconciliation_balance")})


class ReconciliationBalanceView(DataEntryRequiredMixin, View):
    """AJAX: what the bank says the account held as at a date.

    The suggested balance depends on the date being reconciled, so changing the
    date on the form has to change the suggestion with it — otherwise the
    convenience becomes a trap, silently offering last month's closing balance
    for this month's worksheet.
    """
    def get(self, request):
        import datetime as _dt
        from django.http import JsonResponse
        try:
            on = _dt.date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            return JsonResponse({"ok": False, "note": ""})
        balance, note = suggested_bank_balance(on)
        return JsonResponse({
            "ok": balance is not None,
            "balance": str(balance) if balance is not None else "",
            "note": note,
        })


class ReconciliationDeleteView(TreasurerRequiredMixin, View):
    """Remove a recent worksheet only while its month is open."""
    @db_tx.atomic
    def post(self, request, pk):
        rec = get_object_or_404(BankReconciliation.objects.select_for_update(), pk=pk)
        if period_locked(rec.statement_date):
            messages.error(request, "This period is locked. The reconciliation was kept.")
            return redirect("reconciliation_detail", pk=rec.pk)
        if not rec.can_delete:
            messages.error(request, "This reconciliation is more than a week old "
                                    "and can no longer be deleted.")
            return redirect("reconciliation_detail", pk=rec.pk)
        when = rec.statement_date
        rec.delete()
        messages.success(request, f"Deleted the reconciliation for {when}.")
        return redirect("reconciliation_list")


#: The one managed line that is the CASH BOOK's other half rather than a
#: correction to the bank's side. Named once, because the sync writes it and
#: `_refresh_book_for_moved_suspense` has to recognise the line it wrote.
REFUNDS_IN_TRANSIT_ITEM = "Refunds not yet at the bank"
PENDING_RECEIPTS_ITEM = "Receipts pending allocation (banked, not yet in a fund)"


class _ReconciliationUnavailable(Exception):
    """An unavailable amount cannot be treated as a zero balance."""


def _sync_managed_recon_items(rec, creating=False):
    """Keep the auto-managed reconciling items in step with their current values:
    the petty-cash float, outstanding bank-funded staff advances (both cash that
    has left the bank but the cash book still holds — they ADD back), and
    unpresented cheques (issued but not yet cleared — they SUBTRACT from the bank
    balance). Each is upserted when non-zero and removed when zero, so the
    treasurer never has to add them by hand.

    Returns the cash-book balance if this sync had to move it (see
    `_refresh_book_for_moved_suspense`), otherwise None — the detail view says
    so out loud, because a stored figure rewritten during a page view with
    nothing on screen to show for it is how this went wrong in the first place.
    """
    # The stored worksheet is the period-end record. Even opening or
    # exporting it must not rewrite it from today's state after close.
    if period_locked(rec.statement_date):
        if creating:
            raise LockedBankPeriod("The period was locked while preparing the worksheet.")
        return None
    with reconciliation_basis(rec.statement_date):
        return _sync_managed_recon_items_inner(rec, creating=creating)


def _sync_managed_recon_items_inner(rec, creating=False):
    from decimal import Decimal
    from cashbook.views import (_petty_balance_asof, outstanding_bank_advances_total,
                                outstanding_petty_advances_total,
                                unpresented_cheques_total)
    ADD = ReconciliationItem.Effect.ADD
    SUB = ReconciliationItem.Effect.SUBTRACT

    def _safe(fn):
        try:
            return fn(rec.statement_date) or Decimal(0)
        except Exception as exc:
            from core.utils import log_exception
            log_exception("recon managed sync")
            raise _ReconciliationUnavailable from exc

    def _pending_at_the_date():
        """Bank credits that had arrived but are not yet in any fund.

        They are in the bank balance and not in the cash book (which is the sum
        of the fund balances), so they are a reconciling item — without them a
        month with anything sitting in the review queue could not balance at
        all.

        **Read on the same basis as the book balance**, which is the ordinary
        one: what the books say now. That coupling is the whole point, and
        getting it wrong is not a rounding error. This was briefly computed on
        the as-reported basis while the book balance stayed on the current one,
        so tithe banked on 31 July and receipted on 1 August was counted twice
        for a 31 July worksheet — once in the fund it had by then been given to,
        and again in suspense — and the reconciliation was out by exactly that
        amount.

        Reading both sides from the same moment also makes the worksheet
        self-correcting: while the credit is unallocated it sits in suspense and
        the books do not have it; once it is receipted the books have it and
        suspense drops away. Either way the two sides add to the same money, so
        a reconciliation for 31 July balances whether it is prepared on the day,
        the next morning, or in November.
        """
        from reports.services import balances
        return _safe(balances.pending_receipts_total)

    # Read every managed figure from the worksheet's own moment — see
    # reconciliation_basis for why all of them and not some.
    petty = _safe(_petty_balance_asof)
    PETTY_FLOAT = "Petty cash float (cash on hand)"
    PETTY_REFUND = "Petty cash refund due (personal funds used)"
    # Positive float = cash still on hand (ADD). Negative = personal money covered
    # church spending from an empty tin — church owes a refund (SUBTRACT abs).
    if petty and petty < 0:
        petty_desc, petty_amt, petty_effect = PETTY_REFUND, abs(petty), SUB
    else:
        petty_desc, petty_amt, petty_effect = PETTY_FLOAT, petty, ADD

    managed = [
        (petty_desc, petty_amt, ReconciliationItem.Kind.CASH_AT_HAND, petty_effect),
        (PENDING_RECEIPTS_ITEM,
         _pending_at_the_date(),
         ReconciliationItem.Kind.OTHER, SUB),
        ("Staff advances issued (not yet accounted)",
         _safe(outstanding_bank_advances_total),
         ReconciliationItem.Kind.CASH_AT_HAND, ADD),
        ("Staff advances from petty cash (not yet accounted)",
         _safe(outstanding_petty_advances_total),
         ReconciliationItem.Kind.CASH_AT_HAND, ADD),
        ("Unpresented cheques (not yet cleared)",
         _safe(unpresented_cheques_total),
         ReconciliationItem.Kind.UNPRESENTED, SUB),
    ]

    def _suspense_on_the_sheet():
        """What this worksheet currently carries in suspense, or None when it
        carries no such line at all — the two are different facts, see below."""
        it = rec.items.filter(description=PENDING_RECEIPTS_ITEM).first()
        return it.amount if it else None

    suspense_before = _suspense_on_the_sheet()
    # Drop the alternate petty description so float ↔ refund never both linger.
    stale_petty = PETTY_REFUND if petty_desc == PETTY_FLOAT else PETTY_FLOAT
    for stale in rec.items.filter(description=stale_petty, auto=True):
        stale.delete()

    for desc, amount, kind, effect in managed:
        existing = rec.items.filter(description=desc).first()
        if amount and amount > 0:
            if existing:
                if existing.amount != amount or existing.effect != effect:
                    existing.amount = amount
                    existing.effect = effect
                    existing.save(update_fields=["amount", "effect"])
            else:
                ReconciliationItem.objects.create(
                    reconciliation=rec, kind=kind, description=desc,
                    amount=amount, effect=effect, auto=True)
        elif existing and getattr(existing, "auto", False):
            existing.delete()
    _sync_refunds_in_transit(rec)
    return _refresh_book_for_moved_suspense(rec, suspense_before,
                                            _suspense_on_the_sheet(),
                                            creating=creating)


def _sync_refunds_in_transit(rec):
    """Carry refunds dated by the statement date whose bank credit came later.

    A line is only ADDED to a sheet that doesn't balance: the treasurer may
    already have entered the money in transit by hand, and matching the credit
    a month later must not count it twice on a settled sheet."""
    from reports.services.balances import refunds_in_transit
    amount = refunds_in_transit(rec.statement_date)
    item = rec.items.filter(description=REFUNDS_IN_TRANSIT_ITEM).first()
    if item is None:
        if amount and not rec.is_reconciled:
            ReconciliationItem.objects.create(
                reconciliation=rec, kind=ReconciliationItem.Kind.IN_TRANSIT,
                description=REFUNDS_IN_TRANSIT_ITEM, amount=amount,
                effect=ReconciliationItem.Effect.ADD, auto=True)
    elif not amount:
        if item.auto:
            item.delete()
    elif item.amount != amount:
        item.amount = amount
        item.save(update_fields=["amount"])


def _refresh_book_for_moved_suspense(rec, before, after, creating=False):
    """Move the stored cash-book balance whenever this sync moved the suspense
    line, because the two are one figure cut in half.

    `reconciliation_basis` states the invariant the 3.41.x fixes converged on:
    the money is in the cash book or in suspense — never both, never neither.
    The sync owns the suspense half and re-reads it from the books as they NOW
    stand; `book_balance` is a stored number, read once when the worksheet was
    prepared. Move one and leave the other and the invariant is broken by the
    app's own hand — which is exactly what happened: a July worksheet balanced
    at nil with 40,000 carried as "receipts pending allocation", the gift was
    allocated in August, and merely OPENING July's sheet deleted the 40,000 line
    and left the July cash-book figure behind it. A settled reconciliation
    un-settled itself on a page view, and with auto-lock on, July had already
    been closed on the strength of it.

    Re-read from `_ledger_bank_balance` — the same call `recompute_book` and
    `start_reconciliation` make, inside the same `reconciliation_basis` — so the
    refreshed figure is still the dashboard's closing balance and the SOFP's
    cash for that date. Nudging it by the delta instead would keep the sheet
    balanced while quietly parting it from every other page, which is the 3.41.2
    failure wearing a different hat.

    Two deliberate silences:

    * A line APPEARING for the first time (`before is None`) refreshes nothing —
      unless the fresh book plus the new line equals the stored book exactly,
      which is money the book held and has moved into suspense (see the code).
      That is the app learning of a credit it did not know about — a bank line
      imported late, say. The books never held that money, so the book side must
      not move; the sheet stops being out by it, which is the whole point of the
      line. It also keeps the create path honest: `start_reconciliation` runs
      this sync immediately, and a treasurer who typed their own cash-book
      balance into the new-worksheet form must not have it overwritten a
      millisecond later.
    * An unchanged line refreshes nothing, so "Update book balance" survives its
      own redirect and every later page view. That control exists so a treasurer
      can hold a figure the ledger does not yet know about; a sync that
      recomputed on every GET would make it unusable.

    When the suspense line does move, a hand-typed balance IS replaced — by then
    it is stale by construction, since the money it excluded has landed in the
    books for that date. The caller reports the new figure so that is visible
    rather than silent.
    """
    after = Decimal(0) if after is None else after   # deleted == nothing pending
    if before is not None and after == before:
        return None
    if before is None and (creating or not after):
        # Nothing on the sheet yet, or the sheet is being created this moment
        # (its book balance was just read or typed, so nothing has left it).
        return None
    if rec.book_balance is None:
        # No book balance at all means there is no cash-book half to keep in
        # step. A worksheet left that way has no difference and is not
        # reconciled; filling the figure in from here would silently declare it
        # settled on a page view, which is the disease and not the cure.
        return None
    fresh = _ledger_bank_balance(rec.statement_date)
    if fresh == rec.book_balance:
        return None
    if before is None and fresh + after != rec.book_balance:
        # A line appearing for the first time moves the book only when it is
        # visibly the SAME money leaving the book: the fresh cash-book figure
        # plus the new suspense line equals the stored figure to the cent. That
        # is a credit the book held on the day and has since given up — marked
        # processed later with its paper receipt dated after the statement
        # date. Anything else (a late-imported credit, a typed balance) keeps
        # the silence described above.
        return None
    rec.book_balance = fresh
    rec.save(update_fields=["book_balance"])
    return fresh


class ReconciliationDetailView(ReadAccessMixin, View):
    template_name = "statements/reconciliation_detail.html"

    def _export(self, request, rec):
        from reports.exports import csv_response, xlsx_response
        from core.models import SiteConfig
        from statements.models import ReconciliationItem
        adds = rec.items.filter(effect=ReconciliationItem.Effect.ADD)
        subs = rec.items.filter(effect=ReconciliationItem.Effect.SUBTRACT)
        header = ["Line", "Detail", "Amount"]
        rows = [["Balance per bank statement", "", rec.bank_balance]]
        for it in adds:
            rows.append(["Add", it.get_kind_display() + (f" — {it.description}"
                         if it.description else ""), it.amount])
        for it in subs:
            rows.append(["Less", it.get_kind_display() + (f" — {it.description}"
                         if it.description else ""), -it.amount])
        rows.append(["Adjusted bank balance", "", rec.adjusted_balance])
        rows.append(["Balance per cash book", "", rec.book_balance])
        rows.append(["Difference", "", rec.difference])
        fname = f"bank-reconciliation-{rec.statement_date}"
        if request.GET["export"] == "csv":
            return csv_response(fname + ".csv", header, rows)
        return xlsx_response(fname + ".xlsx", header, rows,
            title=f"Bank Reconciliation — {rec.statement_date:%d %b %Y}",
            church=SiteConfig.get().church_name)

    def get(self, request, pk):
        from core import roles
        rec = get_object_or_404(BankReconciliation, pk=pk)
        locked = bool(period_locked(rec.statement_date))
        # Fresh worksheets were just synced in start_reconciliation; re-running
        # here doubles the history/advance work on the create→detail hop.
        if (not locked and roles.can_enter_data(request.user)
                and request.GET.get("just_created") != "1"):
            try:
                with db_tx.atomic():
                    rec = get_object_or_404(BankReconciliation.objects.select_for_update(), pk=pk)
                    refreshed = _sync_managed_recon_items(rec)
            except _ReconciliationUnavailable:
                refreshed = None
                messages.warning(request, "Adjustments could not be refreshed. "
                                           "Showing the last saved figures. Please retry.")
            if refreshed is not None:
                messages.info(
                    request,
                    f"Suspense changed — cash-book balance re-read as "
                    f"KSh {refreshed:,.2f} for {rec.statement_date:%d %b %Y}.")
        if request.GET.get("export") in ("xlsx", "csv"):
            return self._export(request, rec)
        items = list(rec.items.all())
        ADD = ReconciliationItem.Effect.ADD
        SUB = ReconciliationItem.Effect.SUBTRACT
        additions = [it for it in items if it.effect == ADD]
        subtractions = [it for it in items if it.effect == SUB]
        # Diagnostics are only useful when the sheet does not balance.
        _diag = None
        _suggested_book = None
        if not locked:
            with reconciliation_basis(rec.statement_date):
                if not rec.is_reconciled:
                    _diag = _recon_diagnostic(rec.statement_date)
                _suggested_book = _ledger_bank_balance(rec.statement_date)
        return render(request, self.template_name, {
            "rec": rec, "items": items, "locked": locked,
            "item_form": ReconciliationItemForm(),
            "suggested_book": _suggested_book,
            "diag": _diag,
            "default_effects": ReconciliationItem.DEFAULT_EFFECT,
            "additions": additions,
            "subtractions": subtractions,
        })

    @db_tx.atomic
    def post(self, request, pk):
        rec = get_object_or_404(BankReconciliation.objects.select_for_update(), pk=pk)
        # The class gate is ReadAccessMixin, which admits Auditors — a role that
        # is read-only by definition. Reading a worksheet is exactly what an
        # auditor is for; CHANGING one is not, and every write below (adding or
        # deleting a reconciling item, overwriting the cash-book balance) would
        # otherwise go through unchecked. The template already hides these
        # controls behind `can_enter_data`, but a hidden button is not a
        # permission — the POST has to be refused here too. `get()` already
        # gates its own write side-effect this same way; this extends the same
        # rule to the actions.
        from core import roles
        if not roles.can_enter_data(request.user):
            messages.error(
                request, "You don't have permission to change a reconciliation.")
            return redirect("reconciliation_detail", pk=rec.pk)
        if period_locked(rec.statement_date):
            messages.error(request, "This period is locked. The worksheet is read-only.")
            return redirect("reconciliation_detail", pk=rec.pk)
        action = request.POST.get("action")
        if action == "add_item":
            form = ReconciliationItemForm(request.POST)
            if form.is_valid():
                item = form.save(commit=False)
                item.reconciliation = rec
                item.save()
                messages.success(request, "Item added.")
            else:
                messages.error(request, "Could not add item — check the amount.")
                return redirect("reconciliation_detail", pk=rec.pk)
        elif action == "delete_item":
            removed, _ = rec.items.filter(pk=request.POST.get("item_id"), auto=False).delete()
            if not removed:
                messages.error(request, "Choose a manual item on this worksheet.")
                return redirect("reconciliation_detail", pk=rec.pk)
            messages.info(request, "Item removed.")
        elif action == "set_book":
            try:
                field = BankReconciliationForm.base_fields["book_balance"]
                value = field.clean(request.POST.get("book_balance"))
                if value is None:
                    raise ValidationError("Missing book balance.")
            except ValidationError:
                messages.error(request, "Enter a valid book balance with up to two decimal places.")
                return redirect("reconciliation_detail", pk=rec.pk)
            rec.book_balance = value
            rec.save(update_fields=["book_balance"])
            messages.success(request, "Cash-book balance updated.")
        elif action == "recompute_book":
            # refresh the stored cash-book balance from the current ledger, as of
            # this reconciliation's statement date (older worksheets can go stale
            # after later edits/imports — this pulls the up-to-date figure).
            with reconciliation_basis(rec.statement_date):
                rec.book_balance = _ledger_bank_balance(rec.statement_date)
            rec.save(update_fields=["book_balance"])
            messages.success(request,
                f"Cash-book balance recomputed from the ledger: "
                f"KSh {rec.book_balance:,.2f}.")
        else:
            return redirect("reconciliation_detail", pk=rec.pk)
        _maybe_auto_lock_on_reconciled(rec, request)
        return redirect("reconciliation_detail", pk=rec.pk)


def _maybe_auto_lock_on_reconciled(rec, request):
    """When SiteConfig.auto_lock_on_reconciliation is on and this worksheet now
    balances, lock its accounting month so a later edit can't silently
    invalidate the completed reconciliation. Never blocks the reconciliation
    action itself if locking fails for any reason."""
    try:
        from core.models import SiteConfig, PeriodLock
        if not rec.is_reconciled or not SiteConfig.get().auto_lock_on_reconciliation:
            return
        d = rec.statement_date
        if not PeriodLock.objects.filter(year=d.year, month=d.month).exists():
            PeriodLock.objects.create(year=d.year, month=d.month, locked_by=request.user,
                note=f"Auto-locked: bank reconciliation {rec.statement_date} balanced.")
            messages.info(request,
                f"{d:%B %Y} has been automatically locked because this reconciliation "
                "now balances (Settings → auto-lock on reconciliation).")
    except Exception:  # noqa: BLE001 — must never block the reconciliation itself
        from core.utils import log_exception as _lx; _lx("auto-lock on reconciliation")

from django.shortcuts import render, get_object_or_404
from django.views import View
from core.permissions import TreasurerRequiredMixin
from .models import ReconciliationMatch
from .services import reconcile as recon


class AutoReconcileRunView(TreasurerRequiredMixin, View):
    def post(self, request):
        summary = recon.run_auto_reconcile(request.user)
        if summary["auto"] or summary["review"]:
            messages.success(
                request, f"Auto-reconciliation: {summary['auto']} matched automatically, "
                         f"{summary['review']} need review.")
        elif not summary["locked"] and not summary["stale"]:
            messages.info(request, "No new matches found — everything is up to date.")
        if summary["stale"]:
            messages.warning(request, f"{summary['stale']} matches changed during processing. "
                                      "Review them before trying again.")
        if summary["locked"]:
            messages.warning(request, f"{summary['locked']} skipped because the debit or "
                                      "expense belongs to a locked month.")
        return redirect("auto_reconcile")


class AutoReconcileView(ReadAccessMixin, View):
    template_name = "statements/auto_reconcile.html"

    def get(self, request):
        from giving.models import Transaction
        from cashbook.models import Expense
        open_matches = ReconciliationMatch.objects.filter(
            status__in=[ReconciliationMatch.Status.AUTO, ReconciliationMatch.Status.REVIEW]
        ).select_related("transaction", "expense", "expense__department")
        recent = ReconciliationMatch.objects.filter(
            status=ReconciliationMatch.Status.CONFIRMED).select_related(
            "transaction", "expense")[:15]
        # how many debits remain unmatched (no link, no open suggestion)
        linked = set(Expense.objects.filter(bank_transaction__isnull=False)
                     .values_list("bank_transaction_id", flat=True))
        suggested = set(ReconciliationMatch.objects.filter(
            status__in=[ReconciliationMatch.Status.AUTO, ReconciliationMatch.Status.REVIEW,
                        ReconciliationMatch.Status.CONFIRMED]).values_list("transaction_id", flat=True))
        unmatched = (Transaction.objects.active().filter(direction=Transaction.Direction.DEBIT)
                     .exclude(id__in=linked | suggested).count())
        return render(request, self.template_name, {
            "matches": open_matches, "recent": recent, "unmatched": unmatched,
        })


class AutoReconcileConfirmView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        m = get_object_or_404(ReconciliationMatch, pk=pk)
        try:
            recon.confirm(m, request.user)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            messages.success(request, "Match confirmed and linked.")
        return redirect("auto_reconcile")


class AutoReconcileRejectView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        m = get_object_or_404(ReconciliationMatch, pk=pk)
        try:
            recon.reject(m)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            messages.success(request, "Match rejected.")
        return redirect("auto_reconcile")


# ---- Review & confirm auto-allocated imports (held when import confirmation is on) ----
class AutoAllocationReviewView(DataEntryRequiredMixin, View):
    """Confirm gifts the rules allocated confidently but the hold kept back.

    Without ``pk`` this is the live feed's queue: M-Pesa and bank webhook gifts
    belong to no import batch, and holding them here was a trap. The hold is
    written by `ingest`, the only release was scoped to a statement import the
    gift never had, and so a confidently allocated gift could sit off the
    ledger, out of every balance, and invisible to pledge matching, with no
    screen in the system able to let it through. It even wore the reassuring
    green "Auto-allocated" pill in the register while doing so.
    """
    template_name = "statements/auto_review.html"

    def _held(self, imp):
        qs = Transaction.objects.active().filter(confirmed=False)
        return (qs.filter(statement_import=imp) if imp is not None
                else qs.filter(statement_import__isnull=True))

    def get(self, request, pk=None):
        imp = get_object_or_404(StatementImport, pk=pk) if pk else None
        rows = (self._held(imp)
                .select_related("department", "dev_group", "loan_receipt__loan")
                .order_by("date", "id"))
        from departments.models import Department, split_component_dept_ids
        from django.db.models import Q
        comp_ids = set(split_component_dept_ids())
        used = [t.department_id for t in rows if t.department_id]
        funds = (Department.objects.filter(active=True)
                 .filter(Q(selectable=True) | Q(pk__in=used))
                 .order_by("name"))
        return render(request, self.template_name, {
            "imp": imp, "rows": rows, "funds": funds,
            "comp_ids": comp_ids, "count": rows.count()})

    @db_tx.atomic
    def post(self, request, pk=None):
        imp = get_object_or_404(StatementImport, pk=pk) if pk else None
        from departments.models import Department, split_component_dept_ids
        from loans.models import LoanTransaction
        comp_ids = set(split_component_dept_ids())
        rows = list(self._held(imp).select_for_update().order_by("pk"))
        # Lock the source before checking its linked event. A simultaneous
        # bank reversal must not let a stale confirmation revive the credit.
        events = {event.receipt_transaction_id: event for event in
                  LoanTransaction.objects.select_for_update().select_related("loan").filter(
                      receipt_transaction__in=self._held(imp)).order_by("loan_id", "pk")}
        loans = {}
        conflicts = 0
        only = set(request.POST.getlist("confirm"))     # ids ticked, if any
        confirm_all = request.POST.get("confirm_all")
        locked_dates = blocked_reasons((t.date for t in rows), check_sabbath=False)
        funds = {str(d.pk): d for d in Department.objects.filter(
            pk__in={v for k, v in request.POST.items()
                    if k.startswith("dept_") and str(v).isdigit()})}
        changed = locked = 0
        touched, fields = [], {"confirmed", "department", "allocation_status"}
        for t in rows:
            if t.date in locked_dates:
                if confirm_all or str(t.id) in only or request.POST.get(f"dept_{t.id}"):
                    locked += 1
                continue
            dirty = False
            new_dept = request.POST.get(f"dept_{t.id}")
            event = events.get(t.pk)
            if event:
                if not (confirm_all or str(t.id) in only):
                    continue
                if (event.loan.fund_id != t.department_id or event.amount != t.amount
                        or event.date != t.date or not t.excluded_from_income
                        or t.direction != Transaction.Direction.CREDIT
                        or (new_dept and str(t.department_id) != new_dept)):
                    conflicts += 1
                    continue
                loans[event.loan_id] = event.loan
            # A split component or linked loan must remain on its original fund.
            elif (new_dept and str(t.department_id) != new_dept
                    and t.department_id not in comp_ids):
                d = funds.get(new_dept)
                if d:
                    t.department = d
                    t.allocation_status = Transaction.Status.MANUAL
                    dirty = True
            if confirm_all or str(t.id) in only:
                t.confirmed = True
                changed += 1
                dirty = True
            if dirty:
                touched.append(t)
        # One bulk write, then the same side effects a save() fires (history,
        # general-ledger posting, pledge matching) — the rows now affect balances.
        try:
            with db_tx.atomic():
                Transaction.bulk_save_changed(
                    touched, fields, user=request.user,
                    reason="Confirmed from held-gifts review")
                # Bulk updates skip the post_save loan-status receiver. An
                # earlier draw could have been paid off during this hold.
                for loan in loans.values():
                    loan.refresh_status()
        except Exception:
            from core.utils import log_exception as _lx; _lx('statements/views.py')
            messages.error(request, "The entries could not be confirmed — nothing was changed.")
            return redirect("held_gifts_review" if imp is None
                            else "statement_detail", **({} if imp is None else {"pk": pk}))
        messages.success(request, f"Confirmed {changed} auto-allocated entr"
                                  f"{'y' if changed == 1 else 'ies'}. They now affect balances.")
        if conflicts:
            messages.warning(request, f"{conflicts} loan receipt(s) left on hold. "
                             "Check the linked loan, date, fund and amount before confirming.")
        if locked:
            messages.warning(request, f"{locked} entr{'y was' if locked == 1 else 'ies were'} "
                                      "left held because their period is locked.")
        if imp is None:
            return redirect("held_gifts_review")
        return redirect("statement_detail", pk=pk)


class AutoAllocationExcelView(DataEntryRequiredMixin, View):
    def get(self, request, pk):
        import io
        import openpyxl
        from django.http import HttpResponse
        imp = get_object_or_404(StatementImport, pk=pk)
        rows = (Transaction.objects.active().filter(statement_import=imp, confirmed=False)
                .select_related("department").order_by("date", "id"))
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Auto-allocated"
        ws.append(["Date", "Payer", "Phone", "Reference", "Allocated fund",
                   "Amount", "Status", "Bank receipt"])
        for t in rows:
            ws.append([t.date.strftime("%Y-%m-%d"), t.payer_name, t.payer_phone,
                       t.reference, t.department.name if t.department else "—",
                       float(t.amount), t.get_allocation_status_display(),
                       t.bank_receipt or t.core_ref or ""])
        for i, w in enumerate([12, 24, 14, 22, 24, 12, 12, 18], start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        resp = HttpResponse(buf.read(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="auto-allocated-import-{pk}.xlsx"'
        return resp


class BankAccountListView(DataEntryRequiredMixin, View):
    template_name = "statements/bank_accounts.html"

    def get(self, request):
        from statements.models import BankAccount
        return render(request, self.template_name, {
            "accounts": BankAccount.objects.all(),
            "kinds": BankAccount.Kind.choices})

    def post(self, request):
        from statements.models import BankAccount
        name = (request.POST.get("name") or "").strip()
        if not name:
            messages.error(request, "Account name is required.")
            return redirect("bank_accounts")
        BankAccount.objects.create(
            name=name, bank_name=(request.POST.get("bank_name") or "").strip(),
            account_number=(request.POST.get("account_number") or "").strip(),
            kind=request.POST.get("kind") or BankAccount.Kind.CURRENT,
            is_default=bool(request.POST.get("is_default")))
        messages.success(request, f"Added bank account “{name}”.")
        return redirect("bank_accounts")


class BankFeedLogView(ReadAccessMixin, ListView):
    """Read-only log of real-time CBS events received from the bank, newest first
    — for monitoring and troubleshooting the live feed."""
    template_name = "statements/bank_feed_log.html"
    context_object_name = "events"
    paginate_by = 50

    def get_queryset(self):
        from statements.models import BankEvent
        return BankEvent.objects.select_related("transaction").all()

    def get_context_data(self, **kwargs):
        import json
        from statements.models import BankEvent
        ctx = super().get_context_data(**kwargs)
        ctx["counts"] = {s.label: BankEvent.objects.filter(status=s.value).count()
                         for s in BankEvent.Status}

        def _find(obj, key):
            """Case-insensitive search for a key anywhere in nested JSON."""
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k.lower() == key.lower() and v not in (None, "", []):
                        return v
                    found = _find(v, key)
                    if found not in (None, ""):
                        return found
            elif isinstance(obj, list):
                for it in obj:
                    found = _find(it, key)
                    if found not in (None, ""):
                        return found
            return None

        # most recent cleared bank balance reported by the feed
        cleared = None
        for e in BankEvent.objects.order_by("-received_at")[:100]:
            if not e.payload:
                continue
            try:
                data = json.loads(e.payload)
            except (ValueError, TypeError):
                continue
            cb = _find(data, "ClearedBalance")
            if cb not in (None, ""):
                cleared = {"balance": cb, "at": e.received_at,
                           "account": e.acct_no or _find(data, "AccountNo") or "",
                           "currency": e.currency or _find(data, "Currency") or ""}
                break
        ctx["cleared"] = cleared

        # pretty-print each event's raw payload for the on-row JSON view
        for e in ctx.get("events", []):
            try:
                e.pretty = json.dumps(json.loads(e.payload), indent=2) if e.payload else ""
            except (ValueError, TypeError):
                e.pretty = e.payload or ""
        return ctx


class StatementPurgeView(TreasurerRequiredMixin, View):
    """Undo a recent import, including split rows and bank receipts.

    A treasurer may request unlinking matched expenses. Validate the entire
    operation before the first write, including records outside the upload.
    """

    @db_tx.atomic
    def post(self, request, pk):
        from django.utils import timezone
        from envelopes.models import Envelope, EnvelopeLine
        from cashbook.models import Expense, ExpenseRefund, PaymentInstrument, PettyCashBankDeposit
        from members.models import Member
        imp = get_object_or_404(StatementImport.objects.select_for_update(), pk=pk)
        if imp.status == StatementImport.Status.PURGED:
            messages.info(request, "This import has already been purged.")
            return redirect("statement_list")
        if not imp.can_purge:
            messages.error(request, "A purge is only allowed within a week of upload "
                                    "— after that, counts and reports may already rely "
                                    "on its entries.")
            return redirect("statement_list")

        txns = Transaction.objects.filter(statement_import=imp)
        dates = list(txns.select_for_update().values_list("date", flat=True))
        n_txn = len(dates)

        # safety rails -------------------------------------------------------
        linked_qs = Expense.objects.filter(bank_transaction__in=txns)
        vouchers = list(linked_qs.select_for_update().values_list("date", "paid_date"))
        linked = len(vouchers)
        if linked and not request.POST.get("unlink_expenses"):
            # offer to auto-unlink rather than just refusing. Unlinking only
            # clears the reconciliation link (bank_transaction → NULL); the
            # expenses themselves are kept — they remain recorded expenses, just
            # no longer matched to a (soon-to-be-removed) bank debit.
            messages.error(request,
                f"Cannot purge yet: {linked} expense(s) are linked to this "
                f"statement's debits. Re-submit with 'unlink and purge' to clear "
                f"those reconciliation links and proceed (the expenses are kept).")
            return redirect("statement_list")
        # bank envelopes receipted from these gifts come out with them --------
        env_ids = set(Envelope.objects.filter(bank_transaction__in=txns)
                      .values_list("id", flat=True))
        env_ids |= set(EnvelopeLine.objects.filter(transaction__in=txns)
                       .values_list("envelope_id", flat=True))
        envelopes = Envelope.objects.filter(id__in=env_ids)
        dates.extend(envelopes.select_for_update().values_list("date", flat=True))
        blocked = blocked_reasons(dates)

        # Deleting a bank line also nulls references to it in the cash book.
        # The voucher and its payment may be in different accounting periods.
        linked_dates = [day for pair in vouchers for day in pair]
        for model, field in ((ExpenseRefund, "date"), (PettyCashBankDeposit, "date"),
                             (PaymentInstrument, "date_cleared")):
            linked_dates.extend(model.objects.select_for_update().filter(
                bank_transaction__in=txns).values_list(field, flat=True))
        if imp.stmt_closing_balance is not None:
            linked_dates.append(imp.stmt_last_date)
        blocked.update(blocked_reasons(linked_dates, check_sabbath=False))
        if blocked:
            messages.error(request, f"Cannot purge: {blocked[min(blocked)]}")
            return redirect("statement_list")

        n_unlinked = linked_qs.update(bank_transaction=None) if linked else 0
        n_env = len(env_ids)
        envelopes.delete()   # lines cascade

        member_ids = set(txns.exclude(member__isnull=True)
                         .values_list("member_id", flat=True))
        txns.delete()   # envelope lines / recon matches / reversal records cascade

        # auto-created members left with no giving at all
        n_mem = 0
        for m in Member.objects.filter(id__in=member_ids, source="AUTO_BANK",
                                       created_at__gte=imp.uploaded_at):
            if not Transaction.objects.filter(member=m).exists():
                m.delete()
                n_mem += 1

        imp.status = StatementImport.Status.PURGED
        imp.error_detail = ((imp.error_detail or "") +
                            f"\nPurged by {request.user.username} at "
                            f"{timezone.now():%Y-%m-%d %H:%M}: removed {n_txn} "
                            f"transaction(s), {n_env} envelope(s), {n_mem} "
                            f"auto-created member(s).")[:4000]
        imp.save(update_fields=["status", "error_detail"])
        messages.success(request, f"Import purged — removed {n_txn} transaction(s), "
                                  f"{n_env} bank envelope(s)"
                                  + (f" and {n_mem} auto-created member(s)" if n_mem else "")
                                  + (f"; unlinked {n_unlinked} expense(s)" if n_unlinked else "")
                                  + ". The file can be re-uploaded cleanly.")
        return redirect("statement_list")
