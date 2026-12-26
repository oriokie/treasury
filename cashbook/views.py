import datetime as dt

from django.contrib import messages
from django.db import transaction as db_tx
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.views.generic import ListView, CreateView, UpdateView, View

from django.views import View
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin

from core.utils import block_if_locked as _block_if_locked, PrefPaginationMixin
from core.permissions import DataEntryRequiredMixin, ReadAccessMixin, TreasurerRequiredMixin, AdvanceAccessMixin, PaymentViewMixin, PaymentReportMixin
from core.utils import sabbath_week_of
from decimal import Decimal, InvalidOperation
from django.db.models import Sum
from django.core.exceptions import ValidationError


#: Prefix used in settlement messages. Read from site config so the wording
#: matches the rest of the app rather than hard-coding a currency here.
def _currency():
    try:
        from core.models import SiteConfig
        return (SiteConfig.get().currency or "") + " "
    except Exception:
        return ""


def _parse_date(value):
    """A date the user typed, or None for 'today'."""
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
from departments.models import Department
from .forms import ExpenseForm, FundTransferForm, RecurringExpenseForm
from .models import Expense

# Financial totals live in the treasury-position service (see that module's
# docstring). Re-exported here under their original names — including the
# private `_petty_balance_asof` — so every existing `from cashbook.views import
# ...` keeps working unchanged: assistant, dashboards, period close, statements,
# liabilities, and this module's own views all depend on these names.
from cashbook.services.treasury_position import (
    petty_balance_asof as _petty_balance_asof,
    outstanding_advances_total, outstanding_bank_advances_total,
    outstanding_petty_advances_total, open_payables_total, open_accruals_total,
    unexpired_prepayments_total, unpresented_cheques_total, unpresented_payments_qs)

# Advance helpers shared with leaders/views.py now live in the advances service.
# Re-exported under their original private names so every call site (this
# module's advance views, leaders/views.py) keeps working unchanged.
from cashbook.services.advances import (
    advance_amounts, available_onward, refresh_advance_status,
    advance_detail_ctx as _advance_detail_ctx,
    record_advance_expense as _record_advance_expense)



def _fund_available(dept_id, as_of):
    """A fund's available balance as at a date, or None if unknown.

    Spendable, not single-fund: a sub-account that cannot be charged an
    expense on its own is collecting for this fund, so its money is part of
    what this fund can spend (reports.services.balances.spendable_balance).
    Charging the guard on the single-fund figure refused expenses against a
    parent that held plenty across its collection accounts."""
    if not dept_id:
        return None
    from reports.services.balances import spendable_balance
    return spendable_balance(dept_id, as_of)


# ---------------------------------------------------------------------------
# Payments that settle a payable or an accrual
#
# An expense linked to an obligation is a payment on a debt, and two rules
# follow from that. Both live here, once, because every screen in this module
# that can create such a payment or move its status has to obey them, and the
# last time one of them was left to "each screen remembering" a 100,000
# invoice was paid twice — 200,000 out of the fund, no warning.
# ---------------------------------------------------------------------------

def _paid_obligation(expense):
    """The payable or accrual this expense is an instalment on, or None."""
    return expense.payable or expense.accrual


def _refresh_paid_obligation(expense):
    """Re-derive the settled flags on whatever obligation `expense` pays.

    The `settled`/`settled_on` columns are a CACHE of what the *counted*
    payments say (APPROVED or PAID — a claim nobody has authorised has not
    discharged anything). So the cache goes stale the moment a payment's status
    moves, and until this was called from the approval routes it never moved:
    a bill paid in full through "Pay in detail" was recorded PENDING, refreshed
    to `settled=False`, approved — and stayed False for ever, because approval
    told nobody. `ExpenseCreate._settle_target` then offered the discharged
    bill again and took a second payment of the whole invoice.

    Called from every place in this module that changes an expense's status or
    its obligation link, rather than from a `post_save` signal: `refresh_
    settlement` is documented as the ONLY writer of those flags and a signal
    would keep that true, but it would also fire on every expense save in the
    application while silently missing the bulk `.update()` paths (the same
    trap cashbook/signals.py already warns about for asset cost) — an
    appearance of completeness that is worse than an explicit call.
    """
    obligation = _paid_obligation(expense)
    if obligation is None:
        return None
    from .services import obligations as obligation_svc
    obligation_svc.refresh_settlement(obligation)
    return obligation


def _oversettlement_refusal(obligation, amount):
    """The sentence refusing `amount` as a payment on `obligation`, or None.

    The rule `services.payables.settle` already applies — "that is more than is
    still owed", refused rather than quietly capped, because paying past a bill
    is either a typo or a credit the supplier now holds and only a human can
    say which. The expense form reaches the same obligations by a different
    door and never asked, so the rule is asked here and answered from
    `balance_asof` — the one figure that decides what is owed, flag-only
    legacy settlements included (see SettleableObligation).

    Ask this at the moment a payment starts COUNTING, not when it is keyed. In
    a church that requires approval a pending payment reduces nothing, so two
    pending instalments of the whole invoice both look affordable at entry and
    the arithmetic only goes wrong when the second one is approved. Entry is
    therefore the wrong gate; the status change is the only one that can hold.
    """
    owed = obligation.balance_asof()
    if amount <= owed:
        return None
    who = getattr(obligation, "vendor", "") or obligation.description
    return (f"{who} is owed {_currency()}{owed:,.2f}, and this payment of "
            f"{_currency()}{amount:,.2f} would take the total paid past the "
            f"amount of the bill. Detach the payment from it, or correct the "
            f"amount — paying twice for one debt cannot be undone by a report.")


def _settlement_is_flag_only(obligation):
    """A discharged obligation whose ONLY evidence is the cached flag.

    Every settlement made before instalments existed looks like this: somebody
    ticked it settled and no expense was ever linked, so `balance_asof`
    believes the flag precisely because there is nothing better to believe.
    That belief is fragile in a way the flag's other readers are not: attaching
    ANY payment row — even one nobody has approved — makes `refresh_settlement`
    re-derive the flag from the payments, find none that count, and write False.
    The evidence is then gone and the debt looks open again.

    So nothing is ever linked to such a row. The alternative (link it and rely
    on the approval gate) destroys the record on the way past.
    """
    return not obligation.paid_asof() and obligation.balance_asof() <= 0


def _refuses_as_overpayment(expense):
    """The refusal for letting `expense` start counting against its obligation.

    None when there is no obligation, when the expense already counts (marking
    an approved payment PAID adds nothing to the debt and must not be blocked),
    or when the obligation has room for it.
    """
    obligation = _paid_obligation(expense)
    if obligation is None or expense.status in obligation.COUNTED_STATUSES:
        return None
    return _oversettlement_refusal(obligation, expense.amount)


def _refunded_subquery():
    """Refunds recorded on each expense. A subquery, not a joined Sum: the
    list also joins attachments, which would multiply it."""
    from django.db.models import DecimalField, OuterRef, Subquery, Sum
    from .models import ExpenseRefund
    return Subquery(
        ExpenseRefund.objects.filter(expense=OuterRef("pk")).order_by()
        .values("expense").annotate(t=Sum("amount")).values("t"),
        output_field=DecimalField(max_digits=12, decimal_places=2))


class ExpenseListView(PrefPaginationMixin, ReadAccessMixin, ListView):
    model = Expense
    template_name = "cashbook/list.html"
    context_object_name = "expenses"
    paginate_by = 50

    def get_queryset(self):
        import datetime as dt
        qs = (Expense.objects.select_related("department", "recorded_by")
              .prefetch_related("attachments").order_by("-id"))
        from django.db.models import Count
        qs = qs.annotate(n_attachments=Count("attachments"),
                         refunded=_refunded_subquery())
        # The Expense Register is OPERATIONAL expenditure only. Liability
        # settlements (trust releases, loan repayments, and any category
        # flagged as liability) live in the Liability Register instead —
        # historical rows included. The posting engine is unaffected.
        qs = qs.filter(doc_class=Expense.DocClass.EXPENSE)
        g = self.request.GET
        if g.get("status"):
            qs = qs.filter(status=g["status"])
        if g.get("department"):
            qs = qs.filter(department_id=g["department"])
        if g.get("category"):
            qs = qs.filter(category=g["category"])
        if g.get("q"):
            from django.db.models import Q
            term = g["q"].strip()
            qs = qs.filter(Q(description__icontains=term)
                           | Q(claimant__icontains=term)
                           | Q(voucher_no__icontains=term))
        from core.utils import default_to_current_month
        start, end = default_to_current_month(self.request, from_param="start", to_param="end")
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        return qs

    def get(self, request, *args, **kwargs):
        export = request.GET.get("export")
        if export == "support-pdf":
            return self._supporting_docs_pdf(request)
        if export in ("csv", "xlsx"):
            from reports.exports import csv_response, xlsx_response
            from core.models import SiteConfig
            qs = self.get_queryset()
            header = ["ID", "Date", "Description", "Fund", "Category", "Type", "Status",
                      "Claimant", "Voucher", "Payment Method", "Amount",
                      "Refunded", "Net"]

            def _payment_method(x):
                # the actual recorded payment source — never inferred: petty
                # cash is its own recorded flag (paid_from_petty_cash), distinct
                # from the payment method (which is otherwise always CASH for
                # a petty-cash disbursement); everything else comes straight
                # from Expense.method.
                if x.paid_from_petty_cash:
                    return "Petty Cash"
                return {"CASH": "Cash", "BANK": "Bank", "CHEQUE": "Cheque",
                        "MPESA": "Mobile Money"}.get(x.method) or (x.method or "Other")

            rows = [[x.id, x.date.isoformat(), x.description,
                     x.department.name if x.department_id else "",
                     x.get_category_display(), x.get_expenditure_type_display(),
                     x.get_status_display(), x.claimant or "", x.voucher_no or "",
                     _payment_method(x), float(x.amount), float(x.refunded or 0),
                     float(x.amount - (x.refunded or 0))] for x in qs]
            if export == "xlsx":
                return xlsx_response("expenses.xlsx", header, rows, title="Expenses",
                                     church=SiteConfig.get().church_name)
            return csv_response("expenses.csv", header, rows)
        return super().get(request, *args, **kwargs)

    def _supporting_docs_pdf(self, request):
        from django.http import HttpResponse
        from core.models import SiteConfig
        from .services.supporting_pdf import (build_supporting_docs_pdf,
                                              HAVE_PDF_LIBS)
        if not HAVE_PDF_LIBS:
            messages.error(request, "PDF generation isn't available on the server yet. "
                "Ask the administrator to install the reportlab and pypdf packages.")
            return redirect("expense_list")
        # only expenses with an actual FILE attachment (a scanned receipt or
        # photo). Text (M-Pesa message) and link-only attachments are excluded —
        # the Receipts view already presents those, and a summary page with no
        # document adds nothing to a printed supporting-documents bundle.
        # NOTE: .exclude(attachments__file="") on a to-many relation excludes
        # the PARENT if it has *any* related row matching — so an expense with
        # one real file attachment AND one text-only attachment (file="") gets
        # wrongly excluded entirely (a well-known Django ORM gotcha with
        # exclude() across multi-valued relations). Both conditions must be in
        # the SAME .filter() call so they're required of the SAME related row.
        file_ids = (Expense.objects
                    .filter(attachments__file__isnull=False, attachments__file__gt="")
                    .values("id"))
        qs = (self.get_queryset().filter(id__in=file_ids)
              .distinct().prefetch_related("attachments"))
        if not qs.exists():
            messages.info(request, "None of the expenses matching the current "
                          "filters have a supporting document (file) attached.")
            params = request.GET.copy()
            params.pop("export", None)
            suffix = f"?{params.urlencode()}" if params else ""
            return redirect(f"{request.path}{suffix}")
        data, stats = build_supporting_docs_pdf(
            qs, church=SiteConfig.get().church_name or "")
        resp = HttpResponse(data, content_type="application/pdf")
        resp["Content-Disposition"] = 'attachment; filename="supporting_documents.pdf"'
        return resp

    def get_context_data(self, **kwargs):
        from django.db.models import Sum, Count
        ctx = super().get_context_data(**kwargs)
        ctx["statuses"] = Expense.Status.choices
        ctx["exp_types"] = Expense.ExpenditureType.choices
        ctx["categories"] = Expense.Category.choices
        # The fund dropdown is a FILTER, not an entry picker, so it is derived
        # from the register's own rows rather than from Department.active. A
        # fund closed or archived after its spending happened still holds every
        # expense ever charged to it ("Closed/archived accounts stay in
        # historical reports" — Department.status); listing only active funds
        # would strand those rows with no way to reach them from the toolbar.
        # Deriving from the rows also means the list never offers a fund with
        # nothing to show.
        #
        # An IN-subquery rather than a join + .distinct(): under SELECT
        # DISTINCT an ordering expression must also appear in the select list,
        # which is a portability trap (this app runs on sqlite, MySQL and
        # Postgres). Ordered so each option sits where its rendered label says
        # it does — the model default (fund_type, name) files "Youth / Choir"
        # under C. Department.objects select_relateds parent, so rendering that
        # "Parent / Child" name costs no extra query per option.
        from django.db.models import F
        from django.db.models.functions import Coalesce
        ctx["departments"] = Department.objects.filter(
            id__in=(Expense.objects
                    .filter(doc_class=Expense.DocClass.EXPENSE)
                    .values("department_id"))
        ).order_by(Coalesce("parent__name", "name"),
                   F("parent_id").asc(nulls_first=True), "name")
        # As with the ledger (giving.TransactionListView): show what's
        # ACTUALLY being filtered, including the current-month default
        # applied on a bare visit, rather than leave the date inputs blank
        # while secretly narrowing the results.
        from core.utils import default_to_current_month
        filters = self.request.GET.copy()
        start, end = default_to_current_month(self.request, from_param="start", to_param="end")
        filters["start"] = start.isoformat() if start else ""
        filters["end"] = end.isoformat() if end else ""
        ctx["filters"] = filters
        ctx["date_default_applied"] = not self.request.GET
        ctx["filtered_total"] = self.get_queryset().aggregate(t=Sum("amount"))["t"] or 0
        # status money-bar: totals within the other active filters, ignoring the
        # status filter itself, so the chips always show the whole picture
        g = self.request.GET.copy()
        g.pop("status", None)
        base = Expense.objects.all()
        if g.get("department"):
            base = base.filter(department_id=g["department"])
        if g.get("category"):
            base = base.filter(category=g["category"])
        if g.get("q"):
            from django.db.models import Q
            term = g["q"].strip()
            base = base.filter(Q(description__icontains=term)
                               | Q(claimant__icontains=term)
                               | Q(voucher_no__icontains=term))
        import datetime as _dt
        for key, lookup in (("start", "date__gte"), ("end", "date__lte")):
            if g.get(key):
                try:
                    base = base.filter(**{lookup: _dt.date.fromisoformat(g[key])})
                except ValueError:
                    pass
        agg = {r["status"]: r for r in base.values("status")
               .annotate(n=Count("id"), t=Sum("amount"))}
        ctx["status_bar"] = [
            {"code": code, "label": label,
             "n": agg.get(code, {}).get("n", 0),
             "t": agg.get(code, {}).get("t", 0) or 0,
             "active": self.request.GET.get("status") == code}
            for code, label in Expense.Status.choices]
        ctx["status_qs"] = g.urlencode()
        # split the filtered total into operating vs trust-remittance, so the
        # page can show a true operating-expense figure (remittances are a
        # liability settlement, not expenditure)
        qs = self.get_queryset()
        remit_total = (qs.filter(category=Expense.Category.REMITTANCE)
                       .aggregate(t=Sum("amount"))["t"] or 0)
        ctx["filtered_remittances"] = remit_total
        ctx["filtered_operating"] = (ctx["filtered_total"] or 0) - remit_total
        from core.models import SiteConfig
        ctx["dual_threshold"] = SiteConfig.get().dual_approval_threshold or 0
        return ctx


def _own_and_charge_ids(exp):
    """An expense and the charges linked to it: what an edit replaces."""
    if not exp.pk:
        return []
    return [exp.pk] + list(Expense.objects.filter(charge_for_id=exp.pk)
                           .values_list("pk", flat=True))


def _budget_overspend(exp, exclude_expense_id=None, charge=None):
    """The budget position when this expense would take its fund past the
    year's budget, else None. Only when Settings → Approvals → "warn before
    going over budget" is on (off by default). Counts what is already pending
    as committed, so two pending claims can't each look affordable."""
    from core.models import SiteConfig
    if not SiteConfig.get().warn_budget_overspend or not exp.department_id:
        return None
    from reports.services.budget import fund_budget_position
    pos = fund_budget_position(exp.department, exp.date.year,
                               exclude_expense_id=exclude_expense_id)
    # The charge is recorded as its own expense on the same fund and year, so
    # it is part of what this save commits against the budget.
    proposed = Decimal(str(exp.amount or 0)) + Decimal(str(charge or 0))
    if pos is None or proposed <= pos["available"]:
        return None
    pos["over_by"] = proposed - pos["available"]
    pos["proposed"] = proposed
    return pos


def _budget_warning_response(view, form, pos):
    messages.warning(
        view.request,
        f"Not saved yet: this takes {pos['fund'].name} "
        f"{pos['over_by']:,.2f} over its {pos['year']} budget "
        f"(budget {pos['budget']:,.2f}, spent {pos['spent']:,.2f}, "
        f"pending {pos['pending']:,.2f}). Tick “record it anyway” and save again "
        f"to go ahead.")
    ctx = view.get_context_data(form=form)
    ctx["budget_warning"] = pos
    # A balance override already ticked on the previous screen is carried
    # forward, so the two questions never send the user round in a loop.
    ctx["overspend_warning"] = bool(view.request.POST.get("override_balance"))
    return view.render_to_response(ctx)


class ExpenseCreate(DataEntryRequiredMixin, CreateView):
    right = "record_expenses"
    model = Expense
    form_class = ExpenseForm
    template_name = "cashbook/form.html"
    success_url = reverse_lazy("expense_list")

    def _settle_target(self):
        """Resolve a ?settle=payable:5 / accrual:3 marker to the obligation being
        paid, so settling opens this form pre-filled and editable (method,
        claimant, charges) instead of silently posting a fixed expense.

        Resolved WITHOUT `settled=False`. That filter read the cache to decide
        whether a debt could be paid again, which is the fault it was meant to
        prevent: the flag only counts approved payments, so a bill paid in full
        and awaiting approval came back as unsettled and was offered a second
        time. The row is resolved whatever the flag says, the payment is linked
        to it, and `_refuses_as_overpayment` decides — from the balance — at
        the moment the money would start counting.
        """
        from .models import Payable, Accrual
        raw = self.request.GET.get("settle") or self.request.POST.get("settle") or ""
        kind, _, sid = raw.partition(":")
        if not sid.isdigit():
            return None, None
        if kind == "payable":
            return "payable", Payable.objects.filter(pk=sid).first()
        if kind == "accrual":
            return "accrual", Accrual.objects.filter(pk=sid).first()
        return None, None

    def get_initial(self):
        initial = super().get_initial()
        # `?petty=1` — how the petty cash page now sends someone here. The old
        # separate "record a disbursement" form wrote exactly this Expense with
        # paid_from_petty_cash=True; retiring it left this form to do the job, so
        # the link that used to open that one opens this, ready.
        if self.request.GET.get("petty"):
            initial["paid_from_petty_cash"] = True
            initial["method"] = Expense.Method.CASH
        # `?fund_request=7` — paying a leader's claim (C1): open pre-filled
        # from the request; the treasurer completes method, voucher and so on.
        from .fund_requests import request_from_query
        from .services.fund_requests import prefill
        req = request_from_query(self.request, "CLAIM")
        if req:
            initial.update({k: v for k, v in prefill(req).items() if v is not None})
        kind, obj = self._settle_target()
        if obj:
            initial.update({
                "date": dt.date.today(), "department": obj.department_id,
                "description": getattr(obj, "description", "")[:200],
                # The balance, not the invoice total: a payable already part
                # paid should open at what is left, or the treasurer has to
                # work it out and retype it every instalment. Left blank on a
                # discharged obligation rather than falling back to the invoice
                # total, which offered the whole bill again on a bill already
                # paid — one Enter away from paying it twice.
                "amount": obj.balance_asof() or None,
                "category": obj.category,
                "method": Expense.Method.BANK})
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        from .fund_requests import request_from_query
        ctx["fund_request"] = request_from_query(self.request, "CLAIM")
        kind, obj = self._settle_target()
        if obj:
            ctx["settle"] = f"{kind}:{obj.pk}"
            ctx["settle_label"] = (f"Settling {kind}: {getattr(obj, 'vendor', '') or ''} "
                                   f"{obj.description}".strip())
            if obj.balance_asof() <= 0:
                # Reached by a bookmarked or hand-typed ?settle= link, and by
                # the payables row in the moment before its cache catches up.
                # Said on the way IN, because the alternative is a treasurer
                # keying a full second payment and only being told at approval.
                messages.warning(
                    self.request,
                    f"Nothing is owed on this {kind} — it is already paid in "
                    f"full. A further payment against it cannot be approved.")
        from core.models import SiteConfig
        from core.roles import is_treasurer
        from statements.models import BankAccount
        from .models import PaymentInstrument
        ctx["bank_accounts"] = BankAccount.objects.all()
        ctx["payment_methods"] = PaymentInstrument.Method.choices
        # issuing a payment at entry only makes sense once the expense is approved;
        # when approval is required, this expense will start PENDING, so offer it
        # to a treasurer only (who can approve immediately after) — otherwise hide it.
        cfg = SiteConfig.get()
        ctx["can_issue_payment_now"] = (
            ((not cfg.require_expense_approval) or is_treasurer(self.request.user))
            and _payables_writable())
        ctx["require_expense_approval"] = cfg.require_expense_approval
        return ctx

    def form_valid(self, form):
        # A petty-cash expense is checked against the float (#139) under the
        # float lock, so two entries cannot both spend the same notes.
        if form.cleaned_data.get("paid_from_petty_cash"):
            from .services.locks import petty_float_lock
            with petty_float_lock():
                return self._form_valid(form)
        return self._form_valid(form)

    def _form_valid(self, form):
        from core.models import SiteConfig
        from core.roles import is_treasurer
        exp = form.save(commit=False)
        if _block_if_locked(self.request, exp.date):
            return redirect("expense_create")
        # H4: block an expense that would overdraw the fund. Treasurers may override
        # with an explicit, logged confirmation; assistants are always blocked.
        cfg = SiteConfig.get()
        if cfg.enforce_fund_balance:
            available = _fund_available(exp.department_id, exp.date)
            if available is not None and exp.amount > available:
                override = is_treasurer(self.request.user) and \
                    self.request.POST.get("override_balance")
                if not override:
                    messages.error(self.request,
                        f"{exp.department.name} has {available:,.2f} available — not enough for "
                        f"this expense of {exp.amount:,.2f}." +
                        (" Tick \u201coverride\u201d to record it anyway." if is_treasurer(self.request.user)
                         else " A treasurer must record an over-budget expense."))
                    ctx = self.get_context_data(form=form)
                    ctx["overspend_warning"] = is_treasurer(self.request.user)
                    return self.render_to_response(ctx)
                messages.warning(self.request,
                    f"Override: {exp.department.name} taken below zero by "
                    f"{exp.recorded_by if False else self.request.user.username}.")
        # Budget warning (setting, off by default): asks, never blocks.
        if not self.request.POST.get("confirm_over_budget"):
            pos = _budget_overspend(exp, charge=form.cleaned_data.get("charge"))
            if pos:
                return _budget_warning_response(self, form, pos)
        exp.recorded_by = self.request.user
        exp.sabbath_week = sabbath_week_of(exp.date)
        # issuing a cheque/EFT at entry writes to the payment register, which
        # belongs to Payables (Settings -> Modules)
        issue_now = bool(self.request.POST.get("issue_payment")) and _payables_writable()
        auto = not SiteConfig.get().require_expense_approval
        # a treasurer issuing a payment at entry is implicitly approving it too —
        # matches the existing detail-page pattern where "Mark paid" also approves.
        if auto or (issue_now and is_treasurer(self.request.user)):
            exp.status = Expense.Status.APPROVED
            exp.approved_by = self.request.user
        # A payment that will COUNT against a payable/accrual the instant it is
        # written — no approval required, or a treasurer issuing it at entry —
        # has to be judged before anything is saved, because there is no later
        # gate to judge it at. Where approval IS required the expense starts
        # PENDING and discharges nothing, so it is recorded and judged at
        # approval instead (see `_oversettlement_refusal`).
        settle_kind, settle_obj = self._settle_target()
        if settle_obj is not None:
            refusal = None
            if _settlement_is_flag_only(settle_obj):
                who = getattr(settle_obj, "vendor", "") or settle_obj.description
                refusal = (
                    f"{who} is recorded as settled with no payment behind it. "
                    f"That flag is the only evidence the debt was discharged, "
                    f"and attaching a payment to the row would erase it. If it "
                    f"was in fact never paid, correct the record on the "
                    f"payables screen before paying it.")
            elif exp.status in settle_obj.COUNTED_STATUSES:
                refusal = _oversettlement_refusal(settle_obj, exp.amount)
            if refusal:
                messages.error(self.request, refusal)
                return self.render_to_response(self.get_context_data(form=form))
        from .services import petty_guard
        petty_refusal = petty_guard.shortfall(
            petty_guard.expense_entries(exp, form.cleaned_data.get("charge")))
        if petty_refusal:
            form.add_error("paid_from_petty_cash", petty_refusal)
            return self.render_to_response(self.get_context_data(form=form))
        from django.db import transaction
        from .fund_requests import request_to_pay
        from .services import fund_requests as fr_svc
        try:
            fund_req = request_to_pay(self.request, "CLAIM")
            # Saving the expense and linking the claim are one step: if the
            # claim can't be paid by this user (or was paid a moment ago by
            # someone else) no expense is left behind.
            with transaction.atomic():
                exp.save()
                if fund_req:
                    fr_svc.link_expense(fund_req, exp, self.request.user)
        except fr_svc.RequestError as exc:
            exp.pk = exp.id = None
            messages.error(self.request, str(exc))
            return self.render_to_response(self.get_context_data(form=form))
        if fund_req:
            messages.info(self.request, f"Linked to {fund_req.claimant}'s claim; its "
                                        f"receipts were attached. They will be told "
                                        f"when it is paid.")
        if self.request.POST.get("raise_payable"):
            bill = _raise_payable_from_expense(exp, self.request.user)
            if bill:
                messages.info(
                    self.request,
                    f"Payable to {bill.vendor} opened — settle it when you "
                    f"refund them.")
        # optional M-Pesa / bank transaction charge -> separate bank-charge expense
        charge = form.cleaned_data.get("charge")
        if charge and charge > 0:
            # One implementation of the charge row, shared with the import and
            # the batch screen — see services.expenses. The copies here had
            # already drifted on `payee` and `claimant`, which is invisible
            # until a bank reconciliation cannot match the charge.
            from .services.expenses import _record_charge
            _record_charge(exp, charge, self.request.user)
        payment_note = ""
        if issue_now and exp.status == Expense.Status.APPROVED:
            from .models import PaymentInstrument
            method = self.request.POST.get("payment_method") or "CHEQUE"
            if method not in dict(PaymentInstrument.Method.choices):
                method = "CHEQUE"
            ref = (self.request.POST.get("payment_reference") or "").strip()[:40]
            try:
                issued = (dt.date.fromisoformat(self.request.POST.get("payment_date"))
                          if self.request.POST.get("payment_date") else exp.date)
            except ValueError:
                issued = exp.date
            bank_id = self.request.POST.get("payment_bank_account") or ""
            inst = PaymentInstrument(
                method=method, instrument_number=ref,
                # the payee is who the money goes TO; the claimant is who asked
                # for it. They are often the same person, and often not.
                payee=(exp.payee or exp.claimant or exp.department.name)[:160],
                amount=exp.amount, date_issued=issued,
                status=PaymentInstrument.Status.ISSUED,
                source_kind=PaymentInstrument.SourceKind.EXPENSE,
                expense=exp, recorded_by=self.request.user)
            if bank_id.isdigit():
                from statements.models import BankAccount
                inst.bank_account = BankAccount.objects.filter(pk=bank_id).first()
            inst.save()
            payment_note = (f" {inst.get_method_display()} "
                            f"{ref or '(no reference)'} issued to settle it.")
        if exp.status == Expense.Status.PENDING:
            from core.services.notifications import notify
            from django.urls import reverse
            notify("APPROVAL",
                   f"Expense awaiting approval: {exp.description} — "
                   f"{exp.amount:,.2f} ({exp.department.name})",
                   link=reverse("expense_list"))
        # if this expense settles a payable/accrual, link and close it
        kind, obj = settle_kind, settle_obj
        if obj:
            if kind in ("payable", "accrual"):
                # A payable may be paid over several instalments, so the expense
                # is LINKED and the service decides whether that clears it. The
                # flags are never set here — services.payables.refresh_settlement
                # is the only writer, which is what keeps them agreeing with the
                # payments.
                #
                # Linked whatever the flag said when the form opened. Gating the
                # link on `not obj.settled` meant a payment keyed while an
                # earlier instalment was still awaiting approval attached itself
                # to nothing, and the debt it paid could never see it.
                field = "accrual" if kind == "accrual" else "payable"
                setattr(exp, field, obj)
                exp.save(update_fields=[field])
                _refresh_paid_obligation(exp)
                obj.refresh_from_db()
                who = getattr(obj, "vendor", "") or obj.description
                if exp.status == Expense.Status.PENDING:
                    # Said plainly, because the figure a treasurer walks away
                    # with has to be the one the books hold: an unapproved
                    # payment has discharged nothing at all yet.
                    messages.success(
                        self.request,
                        f"Payment against {who} recorded and sent for approval. "
                        f"{obj.balance:,.2f} is still owing until it is approved.")
                elif obj.settled:
                    messages.success(
                        self.request,
                        f"{kind.title()} settled in full and recorded as an expense.")
                else:
                    messages.success(
                        self.request,
                        f"Part payment recorded. {obj.balance:,.2f} still owing "
                        f"on {who}.")
            else:
                obj.settled = True
                obj.settled_on = exp.date
                obj.settled_expense = exp
                obj.save()
                messages.success(self.request,
                    f"{kind.title()} settled and recorded as an expense.")
            return redirect("accruals")
        messages.success(self.request, f"Expense recorded.{payment_note}")
        return redirect(self.success_url)


class ExpenseUpdate(DataEntryRequiredMixin, UpdateView):
    right = "record_expenses"
    model = Expense
    form_class = ExpenseForm
    template_name = "cashbook/form.html"
    success_url = reverse_lazy("expense_list")

    def get_initial(self):
        initial = super().get_initial()
        charge = self.object.charges.first() if self.object else None
        if charge:
            initial["charge"] = charge.amount
        return initial

    def form_valid(self, form):
        if form.cleaned_data.get("paid_from_petty_cash"):
            from .services.locks import petty_float_lock
            with petty_float_lock():
                return self._form_valid(form)
        return self._form_valid(form)

    def _form_valid(self, form):
        from core.roles import is_treasurer
        exp = form.save(commit=False)
        # #1 — respect period locks on edits, just like creation
        if _block_if_locked(self.request, exp.date):
            return redirect(self.success_url)
        original = Expense.objects.get(pk=exp.pk) if exp.pk else None
        from loans.services.corrections import expense_edit_refusal
        refusal = expense_edit_refusal(exp, form.changed_data)
        if refusal:
            form.add_error(None, refusal)
            return self.render_to_response(self.get_context_data(form=form))
        # Money already returned can't exceed what was spent, nor come back
        # before it was spent: correct the refund first.
        refunded = original.refunds_total if original else Decimal(0)
        if refunded:
            first = original.refunds.order_by("date").first().date
            if exp.amount < refunded:
                form.add_error("amount", f"{refunded:,.2f} of this expense has been "
                               f"refunded, so it can't be less than that. Correct "
                               f"or remove the refund first.")
            if exp.date > first:
                form.add_error("date", f"A refund on this expense is dated "
                               f"{first:%d %b %Y}, so the expense can't be later "
                               f"than that.")
            if form.errors:
                return self.render_to_response(self.get_context_data(form=form))
        if original and any(getattr(original, f) != getattr(exp, f) for f in (
                "amount", "department_id", "category", "expenditure_type")):
            from .services.refunds import locked_refund_refusal
            refusal = locked_refund_refusal(original)
            if refusal:
                messages.error(self.request, refusal)
                return redirect(self.success_url)
        # also block if the expense is being moved OUT of a locked period
        if original and _block_if_locked(self.request, original.date):
            return redirect(self.success_url)
        if original and original.status != Expense.Status.PENDING:
            # #2a — only a treasurer may edit an expense that is past PENDING
            if not is_treasurer(self.request.user):
                messages.error(self.request,
                    "This expense has been approved/paid — only a treasurer can edit "
                    "it. Ask a treasurer, or it must be reversed first.")
                return redirect(self.success_url)
            # #2b — a material change (amount or fund) voids the prior approval
            if (original.amount != exp.amount
                    or original.department_id != exp.department_id):
                exp.status = Expense.Status.PENDING
                exp.approved_by = None
                exp.second_approved_by = None
                exp.paid_date = None
                messages.warning(self.request,
                    "Amount or fund changed — the expense was returned to pending "
                    "approval and must be re-approved.")
        own_ids = _own_and_charge_ids(exp)
        new_charge = Decimal(str(form.cleaned_data.get("charge") or 0))
        old_charge = (Expense.objects.filter(charge_for_id=exp.pk)
                      .aggregate(t=Sum("amount"))["t"] or Decimal(0)) if exp.pk else Decimal(0)
        if not self.request.POST.get("confirm_over_budget") and original and (
                original.amount != exp.amount
                or original.department_id != exp.department_id
                or original.date.year != exp.date.year
                or old_charge != new_charge):
            # The edit replaces the expense and its linked charge, so both are
            # left out of the position and the new pair weighed together.
            pos = _budget_overspend(exp, exclude_expense_id=own_ids, charge=new_charge)
            if pos:
                return _budget_warning_response(self, form, pos)
        exp.sabbath_week = sabbath_week_of(exp.date)
        # #139: an approved/paid expense that now draws on the petty float (newly
        # ticked, re-dated, or a bigger charge) must fit in it. Its own current
        # draw is given back first, so an unchanged save never trips.
        if exp.paid_from_petty_cash and exp.status in (Expense.Status.APPROVED,
                                                       Expense.Status.PAID):
            from .services import petty_guard
            own = [exp.pk] + list(Expense.objects.filter(charge_for=exp)
                                  .values_list("pk", flat=True))
            petty_refusal = petty_guard.shortfall(
                petty_guard.expense_entries(exp, form.cleaned_data.get("charge")),
                exclude_ids=own)
            if petty_refusal:
                form.add_error("paid_from_petty_cash", petty_refusal)
                return self.render_to_response(self.get_context_data(form=form))
        exp.save()
        # An edited payment changes what a bill has been paid — by its amount,
        # by its date, or by being sent back to pending above, which stops it
        # counting at all. Tell the obligation; a debt whose cached flag was
        # left behind by an edit reads as settled and gets paid again.
        _refresh_paid_obligation(exp)
        from core.models import reconciled_period_warning
        warn = reconciled_period_warning(exp.date)
        if warn:
            messages.warning(self.request, warn)
        # Sync the linked transaction-charge entry (M-Pesa/bank charge). Editing an
        # expense must create the charge if newly added, update it in place if it
        # already exists (never duplicate), and remove it if the charge is cleared.
        charge = form.cleaned_data.get("charge")
        existing = exp.charges.first()
        if charge and charge > 0:
            ref = exp.voucher_no or f"exp #{exp.id}"
            desc = f"Transaction charge — {exp.description} [for {ref}]"[:200]
            if existing:
                existing.date = exp.date
                existing.sabbath_week = exp.sabbath_week
                existing.department = exp.department
                existing.description = desc
                existing.amount = charge
                existing.method = exp.method
                existing.voucher_no = exp.voucher_no
                existing.paid_from_petty_cash = exp.paid_from_petty_cash
                existing.status = exp.status
                existing.save()
                # remove any accidental extra charge rows to prevent double-counting
                exp.charges.exclude(pk=existing.pk).delete()
            else:
                from .services.expenses import _record_charge
                created_charge = _record_charge(exp, charge, self.request.user)
                # The edit screen composes its own description (it may mention
                # the change), so keep that wording rather than the default.
                if desc and created_charge.description != desc:
                    created_charge.description = desc
                    created_charge.save(update_fields=["description"])
        elif existing:
            # charge removed on edit — delete the linked charge entry
            exp.charges.all().delete()
        if self.request.POST.get("raise_payable"):
            bill = _raise_payable_from_expense(exp, self.request.user)
            if bill:
                messages.info(
                    self.request,
                    f"Payable to {bill.vendor} opened — settle it when you "
                    f"refund them.")
        messages.success(self.request, "Expense updated.")
        return redirect(self.success_url)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        exp = self.object
        ctx["can_raise_payable"] = (
            exp and not exp.payable_id and not exp.accrual_id
            and exp.doc_class == Expense.DocClass.EXPENSE
            and _payables_writable())
        return ctx


def _petty_approval_refusal(exp):
    """#139: approving (or paying) a pending petty-cash expense is when it
    starts drawing on the float, so that is when the float must cover it, with
    its pending charge."""
    if not (exp.paid_from_petty_cash and exp.status == Expense.Status.PENDING):
        return None
    from .services import petty_guard
    charges = sum(Expense.objects.filter(charge_for=exp, status=Expense.Status.PENDING)
                  .values_list("amount", flat=True))
    return petty_guard.shortfall([(exp.date, exp.amount + charges)])


class _ExpenseDecisionGate:
    """Expense decisions check the right for the action asked: approving or
    rejecting needs "Approve / reject expenses", paying "Mark expenses paid",
    the co-approval "Second approval (high value)". Treasurers pass as before;
    the rights let a profile hand one of these to someone else."""
    ACTION_RIGHTS = {"approve": "approve_expenses", "reject": "approve_expenses",
                     "pay": "mark_paid", "second_approve": "second_approve"}

    def test_func(self):
        if super().test_func():
            return True
        from core.rights import has_right
        right = self.ACTION_RIGHTS.get(self.request.POST.get("action"))
        return bool(right) and has_right(self.request.user, right)


class ExpenseApprove(_ExpenseDecisionGate, TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from .services.locks import petty_float_lock
        with petty_float_lock():
            return self._post(request, pk)

    def _post(self, request, pk):
        from core.models import SiteConfig
        exp = get_object_or_404(Expense, pk=pk)
        action = request.POST.get("action")
        from loans.services.corrections import expense_decision_refusal
        refusal = expense_decision_refusal(exp, action)
        if refusal:
            messages.error(request, refusal)
            return redirect("expense_list")
        if _block_if_locked(request, exp.date):
            return redirect("expense_list")
        # Starting or stopping to count moves the expense's refunds with it.
        if action == "reject" if exp.affects_balance else action in ("approve", "pay"):
            from .services.refunds import locked_refund_refusal
            refusal = locked_refund_refusal(exp)
            if refusal:
                messages.error(request, refusal)
                return redirect("expense_list")
        cfg = SiteConfig.get()
        threshold = cfg.dual_approval_threshold or 0
        needs_two = threshold and exp.amount >= threshold
        # Approving or paying is the moment a payment on a payable/accrual
        # starts counting against the debt, so it is the moment the debt has to
        # be asked whether it has room. Nothing before this point can ask on its
        # behalf: at entry the payment is PENDING and discharges nothing, which
        # is exactly how one invoice came to be paid twice in full.
        if action in ("approve", "pay"):
            refusal = _refuses_as_overpayment(exp) or _petty_approval_refusal(exp)
            if refusal:
                messages.error(request, refusal)
                return redirect("expense_list")
        if action == "approve":
            if (cfg.require_different_approver
                    and exp.recorded_by_id == request.user.id):
                messages.error(request,
                    "You recorded this expense yourself — a different treasurer "
                    "must approve it (Settings → require a different approver).")
                return redirect("expense_list")
            exp.status = Expense.Status.APPROVED
            exp.approved_by = request.user
        elif action == "second_approve":
            if exp.status != Expense.Status.APPROVED or not exp.approved_by_id:
                messages.error(request, "This expense must receive its first approval "
                                        "before a second treasurer can co-approve it.")
                return redirect("expense_list")
            if exp.approved_by_id == request.user.id:
                messages.error(request, "A second, different treasurer must co-approve this "
                                        "high-value expense.")
                return redirect("expense_list")
            exp.second_approved_by = request.user
            messages.success(request, "Second approval recorded.")
            exp.save()
            return redirect("expense_list")
        elif action == "reject":
            exp.status = Expense.Status.REJECTED
            exp.rejected_by = request.user
            # do NOT set approved_by on a rejection — it corrupts the audit trail
            # (an auditor would otherwise read "approved by X" on a rejected claim).
            exp.save()
            # A rejection takes a counted payment back OUT of a debt, so the
            # obligation it paid has to be told as surely as an approval does.
            _refresh_paid_obligation(exp)
            from core.services.notifications import notify
            reason = (request.POST.get("note") or "").strip()
            if exp.recorded_by_id and exp.recorded_by_id != request.user.id:
                notify("REJECTION",
                       f"Your expense “{exp.description}” ({exp.amount:,.2f}) was rejected"
                       + (f": {reason}" if reason else "."),
                       link="/expenses/", recipients=[exp.recorded_by])
            messages.success(request, "Expense rejected and the submitter notified.")
            return redirect("expense_list")
        elif action == "pay":
            # Someone who may only mark expenses paid pays what has already been
            # approved: they cannot approve it on the way (which would also
            # record them as its approver and step round "a different
            # approver"). Treasurers and approvers keep the one-step pay.
            from core.roles import is_treasurer
            from core.rights import has_right
            if (exp.status != Expense.Status.APPROVED
                    and not is_treasurer(request.user)
                    and not has_right(request.user, "approve_expenses")):
                messages.error(request, "Only an approved expense can be marked "
                                        "paid. Ask an approver to approve it first.")
                return redirect("expense_list")
            # M1: a high-value expense needs two distinct treasurer approvals before pay
            if needs_two and (not exp.approved_by_id or not exp.second_approved_by_id):
                messages.error(request,
                    f"Expenses of {threshold:,.2f} or more need two treasurers' approval "
                    f"before payment. Have a second treasurer co-approve first.")
                return redirect("expense_list")
            exp.status = Expense.Status.PAID
            exp.paid_date = dt.date.today()
            if not exp.approved_by:
                exp.approved_by = request.user
        exp.save()
        _refresh_paid_obligation(exp)
        messages.success(request, f"Expense marked {exp.get_status_display()}.")
        return redirect("expense_list")


class ExpenseDeleteView(TreasurerRequiredMixin, View):
    """Delete an expense (treasurer only; kept in the audit log).

    Only a PENDING expense may be hard-deleted — it has no ledger effect yet
    (post_expense() only posts APPROVED/PAID), so removing it is a genuine
    correction with nothing to reverse. Once an expense is APPROVED or PAID it
    is a posted transaction: deleting it would silently erase it from the
    general ledger and every report that has already been generated from it,
    with no trace of what happened (a hard delete rewrites history, unlike a
    reversal which preserves it). Use the Refund/reversal workflow instead,
    which posts an offsetting entry and keeps both sides of the story."""
    def post(self, request, pk):
        exp = get_object_or_404(Expense, pk=pk)
        from loans.services.corrections import expense_decision_refusal
        refusal = expense_decision_refusal(exp, "delete")
        if refusal:
            messages.error(request, refusal)
            return redirect("expense_list")
        if _block_if_locked(request, exp.date):
            return redirect("expense_list")
        if exp.status != Expense.Status.PENDING:
            messages.error(request,
                f"This expense is {exp.get_status_display().lower()} — it has "
                "already been posted to the ledger. Record a refund/reversal "
                "instead of deleting it, so the audit trail shows what "
                "happened rather than making it disappear.")
            return redirect(request.META.get("HTTP_REFERER") or "expense_list")
        obligation = _paid_obligation(exp)
        exp.delete()
        if obligation is not None:
            # Only PENDING expenses reach here, so nothing counted has gone —
            # but the flags are refreshed anyway rather than reasoned about, so
            # that the one thing keeping this cache honest is "every change
            # tells it", with no exceptions to remember.
            from .services import obligations as obligation_svc
            obligation_svc.refresh_settlement(obligation)
        messages.success(request, "Expense deleted.")
        return redirect(request.META.get("HTTP_REFERER") or "expense_list")


# ===================== Inter-fund transfers =====================
class TransferListView(ReadAccessMixin, ListView):
    template_name = "cashbook/transfer_list.html"
    context_object_name = "transfers"
    paginate_by = 50

    def get_queryset(self):
        from django.db.models import Q
        from core.utils import default_to_current_month
        from .models import FundTransfer

        qs = (FundTransfer.objects.select_related(
            "source", "destination", "recorded_by")
            .prefetch_related("payments").order_by("-date", "-id"))

        # This page had no filters at all, and no date bound — it loaded every
        # transfer the church had ever made, on every visit, with no way to
        # narrow it. Same treatment as the ledger and expense lists: default to
        # the current month on a bare visit, and honour anything explicitly
        # asked for (including a deliberate "everything").
        start, end = default_to_current_month(self.request, from_param="start",
                                              to_param="end")
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)

        fund = self.request.GET.get("fund")
        if fund:
            # either side of the transfer — a treasurer asking "what moved in or
            # out of the Building Fund" does not care which direction it was
            qs = qs.filter(Q(source_id=fund) | Q(destination_id=fund))
        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(Q(reason__icontains=q)
                          | Q(source__name__icontains=q)
                          | Q(destination__name__icontains=q))
        return qs

    def get_context_data(self, **kwargs):
        from django.db.models import Sum
        from core.utils import default_to_current_month
        from departments.models import Department

        ctx = super().get_context_data(**kwargs)
        start, end = default_to_current_month(self.request, from_param="start",
                                              to_param="end")
        filters = self.request.GET.copy()
        filters["start"] = start.isoformat() if start else ""
        filters["end"] = end.isoformat() if end else ""
        ctx["filters"] = filters
        ctx["date_default_applied"] = not self.request.GET
        ctx["funds"] = Department.objects.filter(active=True).order_by("name")
        ctx["filtered_total"] = (
            self.get_queryset().aggregate(t=Sum("amount"))["t"] or 0)
        return ctx


class TransferCreate(DataEntryRequiredMixin, CreateView):
    right = "manage_transfers"
    from .models import FundTransfer
    model = FundTransfer
    form_class = FundTransferForm
    template_name = "cashbook/transfer_form.html"
    success_url = reverse_lazy("transfer_list")

    def form_valid(self, form):
        if _block_if_locked(self.request, form.cleaned_data.get("date")):
            return redirect("transfer_create")
        form.instance.recorded_by = self.request.user
        messages.success(self.request,
                         "Transfer recorded — the balance has moved between the funds.")
        return super().form_valid(form)


class TransferEdit(DataEntryRequiredMixin, UpdateView):
    right = "manage_transfers"
    from .models import FundTransfer
    model = FundTransfer
    form_class = FundTransferForm
    template_name = "cashbook/transfer_form.html"
    success_url = reverse_lazy("transfer_list")

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.is_locked:
            messages.error(request, "This transfer can't be edited — it has been "
                "reversed, is a reversal entry, or falls in a locked period.")
            return redirect("transfer_list")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        # block if either the original date or the new date is locked
        if _block_if_locked(self.request, self.object.date) or \
           _block_if_locked(self.request, form.cleaned_data.get("date")):
            return redirect("transfer_edit", pk=self.object.pk)
        messages.success(self.request, "Transfer updated — balances, the journal and "
            "the audit trail were adjusted to match.")
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["editing"] = True
        return ctx


class TransferReverseView(TreasurerRequiredMixin, View):
    right = "reverse_transactions"
    def post(self, request, pk):
        from .models import FundTransfer
        tr = get_object_or_404(FundTransfer, pk=pk)
        if _block_if_locked(request, tr.date):
            return redirect("transfer_list")
        try:
            tr.reverse(request.user)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("transfer_list")
        messages.success(request, "Transfer reversed — a mirror entry was posted and "
                                  "both remain on record.")
        return redirect("transfer_list")


# ===================== Recurring (scheduled) expenses =====================
def _recurring_status(s, unsettled, today):
    """Active / Paused / Ended — a schedule past its end date with nothing left
    to pay is finished, not merely active with no next date."""
    if s.end_date and s.end_date < today and not unsettled:
        return "ended"
    return "active" if s.active else "paused"


def _bank_accounts():
    from statements.models import BankAccount
    return list(BankAccount.objects.filter(active=True).order_by("-is_default", "name"))


def _post_date(raw, default):
    try:
        return dt.date.fromisoformat(raw) if raw else default
    except ValueError:
        return None


def _post_bank(raw):
    if (raw or "").isdigit():
        from statements.models import BankAccount
        return BankAccount.objects.filter(pk=raw, active=True).first()
    return None


def _back(request, default="recurring_list"):
    """Return to the page the action was taken from: the list or a schedule."""
    from django.utils.http import url_has_allowed_host_and_scheme
    nxt = request.POST.get("next") or ""
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect(default)


# A monthly-equivalent of each cadence, so the page can answer "what do these
# schedules cost us a month" (a Sabbath payment recurs ~52 times a year, a
# quarter is a third of a month's worth, and so on).
_PER_MONTH = {
    "SABBATH": Decimal(52) / Decimal(12),
    "MONTHLY": Decimal(1),
    "QUARTERLY": Decimal(1) / Decimal(3),
    "YEARLY": Decimal(1) / Decimal(12),
}


class RecurringListView(ReadAccessMixin, ListView):
    template_name = "cashbook/recurring_list.html"
    context_object_name = "schedules"

    def get_queryset(self):
        from django.db.models import Count, Q
        from .models import RecurringExpense
        year_start = dt.date.today().replace(month=1, day=1)
        paid = Q(generated__status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
        return (RecurringExpense.objects
                .select_related("department", "vendor")
                .annotate(paid_ytd=Sum("generated__amount",
                                       filter=paid & Q(generated__date__gte=year_start)),
                          paid_count=Count("generated", filter=paid))
                .all())

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") in ("csv", "xlsx"):
            return self._export(request)
        return super().get(request, *args, **kwargs)

    def _export(self, request):
        from reports.exports import csv_response, xlsx_response
        from core.models import SiteConfig
        ctx = self.get_context_data(object_list=self.get_queryset())
        header = ["Description", "Fund", "Category", "Frequency", "Day", "Amount",
                  "Monthly equivalent", "Claimant", "Paid to", "Method", "Start",
                  "End", "Next due", "Overdue instalments", "Paid this year", "Status"]
        rows = []
        for r in ctx["rows"]:
            s = r["s"]
            rows.append([s.description, s.department.name, s.get_category_display(),
                         s.get_frequency_display(),
                         "" if s.frequency == "SABBATH" else s.day_of_month,
                         s.amount, round(r["per_month"], 2), s.claimant,
                         r["paid_to"], s.get_method_display(),
                         s.start_date.isoformat(),
                         s.end_date.isoformat() if s.end_date else "",
                         r["next"].isoformat() if r["next"] else "",
                         len(r["overdue"]), s.paid_ytd or 0, r["status"].title()])
        fn = f"recurring_expenses_{dt.date.today()}"
        if request.GET.get("export") == "xlsx":
            return xlsx_response(fn + ".xlsx", header, rows,
                                 title="Recurring expenses",
                                 church=SiteConfig.get().church_name)
        return csv_response(fn + ".csv", header, rows)

    def get_context_data(self, **kwargs):
        from .services.recurring import plan, possible_duplicates
        ctx = super().get_context_data(**kwargs)
        today = dt.date.today()
        rows = []
        for s in ctx["schedules"]:
            # Unsettled instalments, soonest first — overdue ones included, and
            # any already paid (early, by hand and linked, or generated) left
            # out, so the same period is never offered for payment twice.
            unsettled = plan(s, 8) if s.active else []
            overdue = [p for p in unsettled if p["date"] <= today]
            status = _recurring_status(s, unsettled, today)
            # Held back by "Generate due": looks as if it was paid by hand.
            held = []
            for p in overdue[:3]:
                m = possible_duplicates(s, p["key"]).first()
                if m:
                    held.append({"date": p["date"], "match": m})
            rows.append({
                "s": s, "status": status,
                "next": unsettled[0]["date"] if unsettled else None,
                "next_plan": unsettled[0] if unsettled else None,
                "upcoming": unsettled[:6],
                "overdue": overdue,
                "due_now": bool(overdue),
                "held": held,
                "per_month": s.amount * _PER_MONTH.get(s.frequency, Decimal(1)),
                "paid_to": (s.vendor.name if s.vendor else "") or s.payee or s.claimant,
            })
        # Due first, then the rest by next date; paused and ended at the bottom.
        order = {"active": 0, "paused": 1, "ended": 2}
        rows.sort(key=lambda r: (order[r["status"]], not r["due_now"],
                                 r["next"] or dt.date.max, r["s"].description.lower()))
        ctx["rows"] = rows
        active = [r for r in rows if r["status"] == "active"]
        ctx["active_count"] = len(active)
        ctx["paused_count"] = sum(1 for r in rows if r["status"] == "paused")
        ctx["ended_count"] = sum(1 for r in rows if r["status"] == "ended")
        ctx["due_now_count"] = sum(1 for r in active if r["due_now"])
        ctx["due_now_amount"] = sum((r["s"].amount * len(r["overdue"]) for r in active),
                                    Decimal(0))
        ctx["held_count"] = sum(len(r["held"]) for r in rows)
        ctx["monthly_commitment"] = sum((r["per_month"] for r in active), Decimal(0))
        ctx["paid_ytd"] = sum((r["s"].paid_ytd or Decimal(0) for r in rows), Decimal(0))
        ctx["year"] = today.year
        ctx["today"] = today
        ctx["funds"] = sorted({r["s"].department.name for r in rows})
        ctx["methods"] = Expense.Method.choices
        ctx["bank_accounts"] = _bank_accounts()
        return ctx


class RecurringDetailView(ReadAccessMixin, View):
    """One schedule: what is due, what was paid and how, what is still waiting
    for the money to go out, and any instalment that looks already paid."""
    template_name = "cashbook/recurring_detail.html"

    def get(self, request, pk):
        from .models import RecurringExpense, PaymentInstrument
        from .services.recurring import (plan, possible_duplicates,
                                         awaiting_payment, skipped_instalments)
        s = get_object_or_404(RecurringExpense.objects.select_related(
            "department", "vendor", "budget_line", "created_by"), pk=pk)
        today = dt.date.today()
        unsettled = plan(s, 8) if s.active else []
        upcoming = []
        for p in unsettled:
            upcoming.append(dict(p, overdue=p["date"] <= today,
                                 matches=list(possible_duplicates(s, p["key"])[:3])))
        history = list(Expense.objects.filter(recurring=s)
                       .select_related("approved_by")
                       .prefetch_related("payments")
                       .order_by("-recurring_due_date", "-date", "-id"))
        for e in history:
            e.live_payment = next((p for p in e.payments.all()
                                   if p.status not in PaymentInstrument.TERMINAL_STATES), None)
            e.paid_early = bool(e.recurring_due_date and e.date < e.recurring_due_date)
        year_start = today.replace(month=1, day=1)
        counted = [e for e in history
                   if e.status in (Expense.Status.APPROVED, Expense.Status.PAID)]
        ctx = {
            "s": s, "status": _recurring_status(s, unsettled, today),
            "upcoming": upcoming, "history": history,
            "skipped": skipped_instalments(s),
            "awaiting": awaiting_payment(s),
            "paid_total": sum((e.amount for e in counted), Decimal(0)),
            "paid_ytd": sum((e.amount for e in counted if e.date >= year_start), Decimal(0)),
            "paid_count": len(counted),
            "per_month": s.amount * _PER_MONTH.get(s.frequency, Decimal(1)),
            "paid_to": (s.vendor.name if s.vendor else "") or s.payee or s.claimant,
            "methods": Expense.Method.choices,
            "bank_accounts": _bank_accounts(),
            "today": today, "year": today.year,
        }
        return render(request, self.template_name, ctx)


class RecurringCreate(DataEntryRequiredMixin, CreateView):
    right = "record_expenses"
    from .models import RecurringExpense
    model = RecurringExpense
    form_class = RecurringExpenseForm
    template_name = "cashbook/recurring_form.html"
    success_url = reverse_lazy("recurring_list")

    def get_initial(self):
        """?copy=<pk> starts a new schedule from an existing one — a second
        caretaker on the same terms, or next year's rent at a new amount."""
        from .models import RecurringExpense
        initial = super().get_initial()
        src = self.request.GET.get("copy") or ""
        if src.isdigit():
            s = RecurringExpense.objects.filter(pk=src).first()
            if s:
                for f in RecurringExpenseForm.Meta.fields:
                    v = getattr(s, f + "_id", None) if f in (
                        "department", "vendor", "budget_line") else getattr(s, f)
                    initial[f] = v
                initial["description"] = f"{s.description} (copy)"[:200]
                initial["start_date"] = dt.date.today()
                initial["end_date"] = None
                initial["active"] = True
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["copying"] = bool((self.request.GET.get("copy") or "").isdigit())
        return ctx

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        messages.success(self.request, "Recurring expense saved. Use “Generate due” to "
                                       "create the entries up to today.")
        return super().form_valid(form)


class RecurringUpdate(DataEntryRequiredMixin, UpdateView):
    right = "record_expenses"
    from .models import RecurringExpense
    model = RecurringExpense
    form_class = RecurringExpenseForm
    template_name = "cashbook/recurring_form.html"

    def get_success_url(self):
        messages.success(self.request, "Schedule updated. Instalments already "
                                       "raised keep their old details.")
        return reverse_lazy("recurring_detail", args=[self.object.pk])


class RecurringToggle(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request, pk):
        from .models import RecurringExpense
        s = get_object_or_404(RecurringExpense, pk=pk)
        s.active = not s.active
        s.save(update_fields=["active"])
        messages.success(request, f"“{s.description}” is now {'active' if s.active else 'paused'}.")
        return _back(request)


class RecurringDelete(DataEntryRequiredMixin, View):
    """Delete a recurring schedule. Expenses it already generated are kept (they
    are real ledger entries); only the future schedule is removed."""
    right = "record_expenses"
    def post(self, request, pk):
        from .models import RecurringExpense
        s = get_object_or_404(RecurringExpense, pk=pk)
        desc = s.description
        s.delete()
        messages.success(request, f"Recurring schedule “{desc}” deleted. "
                                  f"Any expenses it already created remain in the ledger.")
        return redirect("recurring_list")


class RecurringPayEarly(DataEntryRequiredMixin, View):
    """Pay one instalment of a schedule now — ahead of its due date, on it, or
    after it.

    The expense is dated the day the money leaves, because fund balances are
    kept on a cash basis; it records the instalment it settles separately, so
    the schedule will not raise the same charge again when the due date comes
    round. A cheque payment must carry its number; and an instalment that looks
    as if it was already paid by hand is refused until the treasurer says it is
    a separate payment, or links the earlier one instead.
    """
    right = "record_expenses"
    def post(self, request, pk):
        from .services.recurring import record_payment, PossibleDuplicate
        from .models import RecurringExpense
        sched = get_object_or_404(RecurringExpense, pk=pk)
        raw = request.POST.get("due_date") or ""
        try:
            due = dt.date.fromisoformat(raw)
        except ValueError:
            messages.error(request, "Pick which instalment is being paid.")
            return _back(request)
        on = _post_date(request.POST.get("pay_date"), dt.date.today())
        if on is None:
            messages.error(request, "Enter a valid payment date.")
            return _back(request)
        try:
            exp, inst = record_payment(
                sched, due, on=on, user=request.user,
                method=request.POST.get("method") or None,
                reference=request.POST.get("reference") or "",
                bank_account=_post_bank(request.POST.get("bank_account")),
                allow_duplicate=bool(request.POST.get("confirm_duplicate")))
        except PossibleDuplicate as err:
            messages.warning(request, str(err))
            return redirect("recurring_detail", pk=sched.pk)
        except ValueError as err:
            messages.error(request, str(err))
            return _back(request)
        when = "early" if on < due else ("late" if on > due else "on the day")
        how = ""
        if inst:
            how = (f" {inst.get_method_display()} {inst.instrument_number or ''}".rstrip()
                   + (" issued." if inst.status == "ISSUED"
                      else " saved as a draft — issue it once the expense is approved."))
        messages.success(
            request,
            f"Paid {when}: {sched.description} for {due:%d %b %Y}, recorded "
            f"{on:%d %b %Y}. "
            + {"PENDING": "Awaiting approval.", "APPROVED": "Approved.",
               "PAID": "Marked paid."}.get(exp.status, "") + how)
        return _back(request)


class RecurringPayInstalment(DataEntryRequiredMixin, View):
    """Pay an instalment "Generate due" already raised: issue the cheque (with
    its number), the transfer or the M-Pesa payment, or mark cash handed over."""
    right = "record_expenses"
    def post(self, request, pk):
        from .services.recurring import pay_instalment
        exp = get_object_or_404(Expense, pk=pk, recurring__isnull=False)
        on = _post_date(request.POST.get("pay_date"), dt.date.today())
        if on is None:
            messages.error(request, "Enter a valid payment date.")
            return _back(request)
        try:
            inst = pay_instalment(
                exp, method=request.POST.get("method") or None,
                reference=request.POST.get("reference") or "", on=on,
                user=request.user,
                bank_account=_post_bank(request.POST.get("bank_account")))
        except ValueError as err:
            messages.error(request, str(err))
            return _back(request)
        due = exp.recurring_due_date or exp.date
        if inst:
            messages.success(request, f"{inst.get_method_display()} "
                             f"{inst.instrument_number or ''} issued for "
                             f"{exp.description}, {due:%d %b %Y}.")
        else:
            messages.success(request, f"{exp.description} for {due:%d %b %Y} marked paid.")
        return _back(request)


class RecurringLinkExisting(DataEntryRequiredMixin, View):
    """"That was this instalment": tie a payment recorded by hand to the
    schedule, so the period is not paid again."""
    right = "record_expenses"
    def post(self, request, pk):
        from .services.recurring import link_existing
        from .models import RecurringExpense
        sched = get_object_or_404(RecurringExpense, pk=pk)
        exp = get_object_or_404(Expense, pk=request.POST.get("expense") or 0)
        try:
            due = dt.date.fromisoformat(request.POST.get("due_date") or "")
            link_existing(sched, due, exp)
        except ValueError as err:
            messages.error(request, str(err) if "isoformat" not in str(err)
                           else "Pick which instalment it settles.")
            return _back(request)
        messages.success(request, f"Linked: the {exp.date:%d %b %Y} payment now settles "
                                  f"the {due:%d %b %Y} instalment of {sched.description}. "
                                  f"It will not be paid again.")
        return _back(request)


class RecurringAdjustInstalment(DataEntryRequiredMixin, View):
    """Move one instalment to another date, skip it, or undo that."""
    right = "record_expenses"
    def post(self, request, pk):
        from .services.recurring import adjust_instalment
        from .models import RecurringExpense
        sched = get_object_or_404(RecurringExpense, pk=pk)
        try:
            due = dt.date.fromisoformat(request.POST.get("due_date") or "")
        except ValueError:
            messages.error(request, "Pick which instalment to change.")
            return _back(request)
        action = request.POST.get("action") or ""
        moved_to = None
        if action == "move":
            moved_to = _post_date(request.POST.get("moved_to"), None)
            if moved_to is None:
                messages.error(request, "Enter the new date.")
                return _back(request)
        try:
            adj = adjust_instalment(sched, due, action=action, moved_to=moved_to,
                                    reason=request.POST.get("reason") or "",
                                    user=request.user)
        except ValueError as err:
            messages.error(request, str(err))
            return _back(request)
        if action == "skip":
            messages.success(request, f"Skipped the {due:%d %b %Y} instalment of "
                                      f"{sched.description}. Nothing will be raised or "
                                      f"paid for it.")
        elif adj is not None:
            messages.success(request, f"The {due:%d %b %Y} instalment of {sched.description} "
                                      f"now falls due on {adj.moved_to:%d %b %Y}.")
        else:
            messages.success(request, f"The {due:%d %b %Y} instalment of {sched.description} "
                                      f"is back on its usual date.")
        return _back(request)


class RecurringGenerate(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request):
        from .services.recurring import generate_due, generate_schedule
        from .models import RecurringExpense
        pk = request.POST.get("schedule")
        held = []
        if pk:
            s = get_object_or_404(RecurringExpense, pk=pk)
            force = ()
            raw = request.POST.get("force_date") or ""
            if raw:
                try:
                    force = (dt.date.fromisoformat(raw),)
                except ValueError:
                    pass
            n = generate_schedule(s, user=request.user, held=held, force_dates=force)
        else:
            n = generate_due(user=request.user, held=held)
        if n:
            messages.success(request, f"Generated {n} expense entr{'y' if n == 1 else 'ies'} "
                                      f"from the recurring schedule(s), up to today.")
        elif not held:
            messages.info(request, "Nothing due — all recurring expenses are already up to date.")
        if held:
            names = ", ".join(sorted({h[0].description for h in held}))[:200]
            messages.warning(
                request,
                f"Held back {len(held)} instalment{'' if len(held) == 1 else 's'} that "
                f"look{'s' if len(held) == 1 else ''} already paid by hand ({names}). "
                f"Open the schedule to link the earlier payment, or create it anyway "
                f"if it was a different payment.")
        return _back(request)


# ============================ Petty cash ============================
# Petty cash is a CASH LOCATION (a physical float), not a fund. Top-ups put cash
# into the float; disbursements are real expenses charged to the relevant ministry
# fund and flagged as paid from petty cash. The float balance is a control total
# (top-ups less petty disbursements) reconciled against the cash in the box; the
# ministry funds carry the actual cost, so fund balances stay correct.
from django.views.generic import TemplateView
from .forms import PettyCashTopUpForm, PettyCashBankDepositForm
from .models import PettyCashTopUp as PettyTopUp


# The canonical implementation now lives in the treasury-position service
# (cashbook/services/treasury_position.py) — see that module's docstring.
# `_petty_balance_asof` is now re-exported from the top of this file.


class PettyCashView(ReadAccessMixin, TemplateView):
    template_name = "cashbook/petty_cash.html"

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") in ("csv", "xlsx"):
            return self._export(request)
        return super().get(request, *args, **kwargs)

    def _export(self, request):
        from core.utils import parse_period
        from reports.exports import csv_response, xlsx_response
        from core.models import SiteConfig
        ctx = self.get_context_data()
        header = ["Date", "Description", "Fund", "In", "Out", "Balance"]
        rows = [["", "Opening balance", "", "", "", ctx["opening"]]]
        for m in ctx["movements"]:
            rows.append([m["date"].isoformat(), m["desc"], m.get("fund") or "",
                         m["in"] or "", m["out"] or "", m["balance"]])
        rows.append(["", "Closing balance", "", "", "", ctx["closing"]])
        start, end = parse_period(request)
        fn = f"petty_cash_{start}_{end}"
        if request.GET.get("export") == "xlsx":
            return xlsx_response(fn + ".xlsx", header, rows,
                title=f"Petty cash register {start} to {end}",
                church=SiteConfig.get().church_name)
        return csv_response(fn + ".csv", header, rows)

    def get_context_data(self, **kwargs):
        from decimal import Decimal
        from core.models import SiteConfig
        from core.utils import parse_period
        ctx = super().get_context_data(**kwargs)
        start, end = parse_period(self.request)
        opening = _petty_balance_asof(start - dt.timedelta(days=1))
        movements = []
        for t in PettyTopUp.objects.filter(date__gte=start, date__lte=end):
            movements.append({
                "date": t.date,
                "desc": "Top-up" + (f" — {t.note}" if t.note else ""),
                "in": t.amount, "out": None, "fund": None,
                "kind": "topup", "pk": t.pk,
                # Linked replenishment cheques are undone from the payments
                # register, not here — deleting would orphan the instrument.
                "can_delete": t.instrument_id is None})
        from .models import PettyCashBankDeposit
        for dep in PettyCashBankDeposit.objects.filter(date__gte=start, date__lte=end):
            movements.append({
                "date": dep.date,
                "desc": "Deposited to bank"
                        + (f" — {dep.note}" if dep.note else ""),
                "in": None, "out": dep.amount, "fund": None,
                "cat": "Bank deposit",
                "kind": "bank_deposit", "pk": dep.pk,
                # A deposit claimed from the allocation queue is tied to a bank
                # credit; remove the link there, not by deleting the float row.
                "can_delete": dep.bank_transaction_id is None})
        disb = (Expense.objects.filter(paid_from_petty_cash=True, date__gte=start, date__lte=end,
                status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
                .select_related("department"))
        for x in disb:
            movements.append({"date": x.date, "desc": x.description
                              + (f" · {x.claimant}" if x.claimant else ""), "in": None,
                              "out": x.amount, "fund": x.department.name,
                              "cat": x.get_category_display(),
                              "kind": "expense", "pk": x.pk, "can_delete": False})
        # Cash physically handed back into the tin when an expense is refunded.
        # `petty_balance_asof` — which the "Float on hand (today)" card reads —
        # has always counted these, but the register did not list them, so the
        # two disagreed by exactly the refunds falling inside the period. The
        # opening balance comes from the same helper, so a refund before the
        # period was counted and one during it silently vanished. It is a real
        # movement of cash: whoever counts the box has to see it.
        from .models import ExpenseRefund
        for ref in (ExpenseRefund.objects.filter(to_petty_cash=True, date__gte=start,
                    date__lte=end, expense__status__in=[
                        Expense.Status.APPROVED, Expense.Status.PAID])
                    .select_related("expense", "expense__department")):
            movements.append({"date": ref.date,
                "desc": f"Refund returned to petty cash — {ref.expense.description}"
                        + (f" · {ref.note}" if getattr(ref, "note", "") else ""),
                "in": ref.amount, "out": None,
                "fund": ref.expense.department.name, "cat": "Refund",
                "expense_id": ref.expense_id})
        # petty-cash-funded staff advances: the float drops when issued and rises
        # again only if unspent cash is returned
        from .models import StaffAdvance, AdvanceTopUp
        for adv in StaffAdvance.objects.filter(from_petty_cash=True,
                date_issued__gte=start, date_issued__lte=end).select_related("department"):
            movements.append({"date": adv.date_issued,
                "desc": f"Advance to {adv.staff_name} — {adv.purpose}",
                "in": None, "out": adv.base_amount, "fund": adv.department.name,
                "cat": "Staff advance"})
        # each top-up onto a petty-funded advance is a further outflow on its own date
        for tu in AdvanceTopUp.objects.filter(advance__from_petty_cash=True,
                date__gte=start, date__lte=end).select_related("advance", "advance__department"):
            movements.append({"date": tu.date,
                "desc": f"Advance top-up — {tu.advance.staff_name}"
                        + (f" · {tu.note}" if tu.note else ""),
                "in": None, "out": tu.amount,
                "fund": tu.advance.department.name, "cat": "Advance top-up"})
        for adv in StaffAdvance.objects.filter(from_petty_cash=True,
                returned_to_petty__gt=0, settled_on__gte=start,
                settled_on__lte=end).select_related("department"):
            movements.append({"date": adv.settled_on,
                "desc": f"Unspent advance returned — {adv.staff_name}",
                "in": adv.returned_to_petty, "out": None,
                "fund": adv.department.name, "cat": "Advance return"})
        movements.sort(key=lambda m: m["date"])
        running = opening
        for m in movements:
            running += (m["in"] or Decimal(0)) - (m["out"] or Decimal(0))
            m["balance"] = running
        cfg = SiteConfig.get()
        balance_now = _petty_balance_asof(dt.date.today())

        # The register is computed forward — a running balance has to be — and
        # then shown backward, because the row a treasurer wants is almost
        # always the one they just entered. Reversing AFTER the balances are
        # worked out means each row still carries the balance as it stood on
        # its own date; reversing before would have produced a column that
        # counted down to the opening balance, which is not what it says.
        from django.core.paginator import Paginator
        newest_first = list(reversed(movements))
        paginator = Paginator(newest_first, 50)
        page = paginator.get_page(self.request.GET.get("page"))

        ctx.update({
            "start": start, "end": end, "opening": opening,
            # `movements` stays chronological for the export and for anything
            # that needs to read the register forward.
            "movements": movements,
            "page": page, "rows": page.object_list,
            "closing": running, "balance_now": balance_now,
            "float_target": cfg.petty_cash_float,
            "to_topup": max(cfg.petty_cash_float - balance_now, Decimal(0)) if cfg.petty_cash_float else Decimal(0),
            "topup_form": PettyCashTopUpForm(),
            "bank_deposit_form": PettyCashBankDepositForm(auto_id="bank_deposit_%s"),
        })
        return ctx


class PettyCashTopUp(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request):
        form = PettyCashTopUpForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            if _block_if_locked(request, cd["date"]):
                return redirect("petty_cash")
            PettyTopUp.objects.create(date=cd["date"], amount=cd["amount"],
                                      note=cd["note"], recorded_by=request.user)
            messages.success(request, f"Petty cash float increased by {cd['amount']}.")
        else:
            messages.error(request, "Could not record the top-up: " + form.errors.as_text())
        return redirect("petty_cash")


class PettyCashBankDepositCreate(DataEntryRequiredMixin, View):
    """Record excess float cash moved to the bank (cash location only).

    No fund is charged. The tin goes down by the amount; when the matching bank
    credit later arrives on the statement, claim it on the allocation queue as
    “Petty → bank” to link the two. Recording the float side here stops the
    books disagreeing while that credit is still pending.
    """
    right = "record_expenses"

    def post(self, request):
        from decimal import Decimal
        from .models import PettyCashBankDeposit
        form = PettyCashBankDepositForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Could not record the bank deposit: "
                           + form.errors.as_text())
            return redirect("petty_cash")
        cd = form.cleaned_data
        if _block_if_locked(request, cd["date"]):
            return redirect("petty_cash")
        from cashbook.services.locks import petty_float_lock
        with petty_float_lock():
            float_bal = _petty_balance_asof(cd["date"])
            if cd["amount"] > float_bal:
                messages.error(
                    request,
                    f"The petty-cash float on {cd['date']:%d %b %Y} is only "
                    f"{float_bal:,.2f} — cannot deposit {cd['amount']:,.2f} to the bank.")
                return redirect("petty_cash")
            PettyCashBankDeposit.objects.create(
                date=cd["date"], amount=cd["amount"],
                note=cd["note"] or "Excess petty cash deposited to bank",
                recorded_by=request.user)
        messages.success(
            request,
            f"Recorded {cd['amount']:,.2f} moved from the petty-cash float to the bank. "
            f"When the bank credit appears on the statement, claim it as Petty → bank.")
        return redirect("petty_cash")


class PettyCashTopUpDelete(TreasurerRequiredMixin, View):
    """Remove an erroneous manual top-up from the float register."""

    def post(self, request, pk):
        topup = get_object_or_404(PettyTopUp, pk=pk)
        if _block_if_locked(request, topup.date):
            return redirect("petty_cash")
        if topup.instrument_id:
            messages.error(
                request,
                "This top-up came from a replenishment cheque. Reverse or un-issue "
                "it in the payments register instead.")
            return redirect("petty_cash")
        amount = topup.amount
        topup.delete()
        messages.success(request, f"Removed top-up of {amount:,.2f} from the float.")
        return redirect("petty_cash")


class PettyCashBankDepositDelete(TreasurerRequiredMixin, View):
    """Remove an erroneous float→bank transfer that is not yet linked to a credit."""

    def post(self, request, pk):
        from .models import PettyCashBankDeposit
        dep = get_object_or_404(PettyCashBankDeposit, pk=pk)
        if _block_if_locked(request, dep.date):
            return redirect("petty_cash")
        if dep.bank_transaction_id:
            messages.error(
                request,
                "This deposit is linked to a bank credit. Unclaim that credit on "
                "the allocation queue rather than deleting the float movement.")
            return redirect("petty_cash")
        amount = dep.amount
        dep.delete()
        messages.success(
            request, f"Removed bank deposit of {amount:,.2f} from the float register.")
        return redirect("petty_cash")


class PettyCashDisburse(DataEntryRequiredMixin, View):
    """RETIRED — redirects to the expense form.

    This wrote an ordinary `Expense` with `paid_from_petty_cash=True` — exactly
    what the expense form writes when that box is ticked. Two forms for one row,
    and the lesser one at that: it could not attach a receipt, could not set an
    expenditure type or a budget line, and had its own approval shortcut. A
    treasurer who used it ended up with a voucher that looked different from
    every other voucher in the book.

    Kept as a redirect rather than deleted so an old bookmark still lands
    somewhere useful. The form and its template are gone.
    """
    right = "record_expenses"

    def get(self, request):
        return redirect(f"{reverse_lazy('expense_create')}?petty=1")

    def post(self, request):
        return redirect(f"{reverse_lazy('expense_create')}?petty=1")


# ==================== Expense detail + receipt attachments ====================
from django.views.generic import DetailView
from .models import ExpenseAttachment


class ExpenseDetailView(ReadAccessMixin, DetailView):
    model = Expense
    template_name = "cashbook/expense_detail.html"
    context_object_name = "expense"

    def get_context_data(self, **kwargs):
        from core.models import SiteConfig
        ctx = super().get_context_data(**kwargs)
        # same source as the list, so the dual-approval gate behaves identically
        ctx["dual_threshold"] = SiteConfig.get().dual_approval_threshold or 0
        ctx["refunds"] = self.object.refunds.select_related(
            "recorded_by", "bank_transaction")
        ctx["refundable"] = self.object.refundable_balance
        ctx["refund_methods"] = Expense.Method.choices
        edit, raw = None, self.request.GET.get("edit_refund") or ""
        from core import roles
        if raw.isdigit() and roles.can_approve(self.request.user):
            edit = next((r for r in ctx["refunds"] if r.pk == int(raw)), None)
        ctx["edit_refund"] = edit
        ctx["refund_max"] = ctx["refundable"] + (edit.amount if edit else 0)
        # where the form starts: the refund being edited, else back to
        # wherever the money came from
        src = edit.to_petty_cash if edit else self.object.paid_from_petty_cash
        ctx["refund_to"] = "PETTY" if src else (edit or self.object).method
        # gates the "put on the asset register" action (treasurer-only, and the
        # capitalise view enforces it again server-side)
        ctx["can_approve"] = roles.can_approve(self.request.user)
        import datetime as _dt
        ctx["today_iso"] = _dt.date.today().isoformat()
        ctx["can_raise_payable"] = (
            not self.object.payable_id and not self.object.accrual_id
            and self.object.doc_class == Expense.DocClass.EXPENSE
            and _payables_writable())
        # every payment instrument behind this expense — its own, and any
        # EFT that covers it alongside other vouchers — newest first, so a
        # re-issued cheque shows beside the one it replaced
        from django.db.models import Q
        from .models import PaymentInstrument
        pays = list(PaymentInstrument.objects
                    .filter(Q(expense=self.object)
                            | Q(extra_expenses=self.object))
                    .distinct().order_by("-created_at", "-id"))
        ctx["expense_payments"] = pays
        ctx["live_payment"] = next(
            (p for p in pays if p.status not in PaymentInstrument.TERMINAL_STATES),
            None)
        ctx["can_manage_payments"] = roles.can_manage_payments(self.request.user)
        return ctx


def _payables_writable():
    """Payables (payables, accruals, the payment register) is switched on, not
    read-only or off, on Settings -> Modules."""
    from core.modules import is_writable
    return is_writable("payables")


def _raise_payable_from_expense(exp, user):
    """Open a payable mirroring an expense (leader reimbursement / credit buy).

    Returns the Payable, or None when the expense already sits on a payable /
    accrual or is not an operational expense. Does not link expense→payable —
    linking marks settlement; this tracks what the church still owes.
    """
    if not _payables_writable():
        return None
    if exp.payable_id or exp.accrual_id:
        return None
    if exp.doc_class != Expense.DocClass.EXPENSE:
        return None
    name = (exp.claimant or exp.payee or "").strip()[:120]
    if not name and exp.vendor_id:
        name = exp.vendor.name[:120]
    if not name:
        name = "Reimbursement"
    return Payable.objects.create(
        date=exp.date, vendor=name, supplier=exp.vendor,
        description=(exp.description or "Reimbursement")[:200],
        amount=exp.amount, department=exp.department,
        category=exp.category, recorded_by=user)


class ExpenseRaisePayable(DataEntryRequiredMixin, View):
    """Open a payable from an expense already on file.

    Used when a leader paid personally (or a credit purchase was keyed as an
    expense first): the payable tracks what the church still owes; settle it
    when you refund them, or Link expense if this row already is that payment.
    """
    right = "record_expenses"

    def post(self, request, pk):
        exp = get_object_or_404(Expense, pk=pk)
        if exp.payable_id or exp.accrual_id:
            messages.info(request, "This expense is already linked to a payable "
                                   "or accrual.")
            return redirect("expense_detail", pk=pk)
        if _block_if_locked(request, exp.date):
            return redirect("expense_detail", pk=pk)
        bill = _raise_payable_from_expense(exp, request.user)
        if not bill:
            messages.info(request, "A payable cannot be raised from this expense.")
            return redirect("expense_detail", pk=pk)
        messages.success(
            request,
            f"Payable to {bill.vendor} opened for {bill.amount:,.2f}. "
            f"Settle it when you refund them — or use Link expense if this "
            f"expense already is that payment.")
        return redirect("payable_edit", pk=bill.pk)


# The canonical implementations now live in cashbook/services/receipts.py.
# Re-exported here (constants and functions) so every existing call site and
# `from cashbook.views import ...` keeps working unchanged.
from cashbook.services.receipts import (                    # noqa: E402
    RECEIPT_ALLOWED_EXT, RECEIPT_MAX_BYTES, validate_receipt_upload,
    missing_receipts_queryset)


class ExpenseAttachmentUpload(LoginRequiredMixin, View):
    """Attach a supporting document to an expense. Staff may attach to any fund;
    a department leader only to funds they lead. Accepts a file (pdf/image), a
    pasted text receipt (also read from `mpesa_ref`), or a link."""
    ALLOWED_EXT = RECEIPT_ALLOWED_EXT
    MAX_BYTES = RECEIPT_MAX_BYTES

    def _may_attach(self, user, exp):
        from core import roles
        if roles.is_staff_role(user):
            return True
        if roles.is_leader(user):
            from departments.models import departments_led_by
            return exp.department_id in {d.id for d in departments_led_by(user)}
        return False

    def _back(self, request, pk):
        nxt = request.POST.get("next") or request.GET.get("next")
        return redirect(nxt) if nxt else redirect("expense_detail", pk=pk)

    def post(self, request, pk):
        exp = get_object_or_404(Expense, pk=pk)
        if not self._may_attach(request.user, exp):
            messages.error(request, "You can't attach to that expense.")
            return redirect("dashboard")
        f = request.FILES.get("file")
        text = (request.POST.get("text") or request.POST.get("mpesa_ref") or "").strip()
        link = (request.POST.get("link") or "").strip()
        err = validate_receipt_upload(f)
        if err:
            messages.error(request, err)
            return self._back(request, pk)
        if f or text or link:
            ExpenseAttachment.objects.create(expense=exp, file=f or None,
                text=text, link=link,
                label=(request.POST.get("label", "")[:120]
                       or ("M-Pesa message" if text and not f else "")),
                uploaded_by=request.user)
            messages.success(request, f"Supporting document added to expense #{exp.id}.")
        else:
            messages.error(request, "Add a file, paste a text receipt, or enter a link.")
        return self._back(request, pk)


class ExpenseAttachmentDelete(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request, pk, att):
        a = get_object_or_404(ExpenseAttachment, pk=att, expense_id=pk)
        a.file.delete(save=False)
        a.delete()
        messages.success(request, "Attachment removed.")
        return redirect("expense_detail", pk=pk)


# ============== Payables, accruals & prepayments (accrual overlay) ==============
# This app keeps spendable fund balances on a cash basis. Payables, accruals and
# prepayments are an accrual overlay: they are tracked here and shown as memoranda
# on the Statement of Financial Position so the treasurer can see obligations and
# prepaid amounts. Settling a payable/accrual records the actual payment (an
# Expense in the fund), so the cash books recognise it at payment date.
from .models import Payable, Accrual, Prepayment
from .forms import PayableForm, AccrualForm, PrepaymentForm

# (outstanding_advances_total, open_payables_total, open_accruals_total,
# unexpired_prepayments_total et al. are re-exported from the top of this file.)


class AccrualsView(ReadAccessMixin, TemplateView):
    template_name = "cashbook/accruals.html"

    def get_context_data(self, **kwargs):
        from decimal import Decimal
        ctx = super().get_context_data(**kwargs)
        today = dt.date.today()
        # `supplier` and `payments` are both read for every row — the supplier
        # to link to their account, the payments to show what is still owed —
        # so both are fetched up front rather than one query per bill.
        payables = list(Payable.objects
                        .select_related("department", "supplier")
                        .prefetch_related("payments"))
        accruals = list(Accrual.objects.select_related("department")
                        .prefetch_related("payments"))
        prepayments = list(Prepayment.objects.select_related("department"))
        for p in prepayments:
            p.unexpired_now = p.unexpired(today)
        open_payables_list = [p for p in payables if not p.settled]
        overdue_payables = sum(
            (p.balance for p in open_payables_list
             if p.due_date and p.due_date < today),
            Decimal("0"))
        overdue_count = sum(
            1 for p in open_payables_list
            if p.due_date and p.due_date < today)
        # Tag leaders / staff who are reimbursed so their account is easy to find.
        from vendors.models import VendorTag
        reimburse_tag, _ = VendorTag.objects.get_or_create(
            name="Reimbursement",
            defaults={"slug": "reimbursement", "colour": "#8a6d3b"})
        ctx.update({
            "payables": payables, "accruals": accruals, "prepayments": prepayments,
            # Bills with no supplier record cannot appear on any supplier
            # account, so the page says how many there are rather than leaving
            # the register quietly incomplete.
            "unlinked_payables": sum(1 for p in open_payables_list
                                     if not p.supplier_id),
            "open_payable_count": len(open_payables_list),
            "overdue_payables": overdue_payables,
            "overdue_count": overdue_count,
            "open_payables": open_payables_total(), "open_accruals": open_accruals_total(),
            "unexpired_prepay": unexpired_prepayments_total(),
            "payable_form": PayableForm(),
            "accrual_form": AccrualForm(auto_id="accrual_%s"),
            "prepayment_form": PrepaymentForm(auto_id="prepayment_%s"),
            "today": today,
            "reimburse_tag": reimburse_tag,
        })
        return ctx


class PayableCreate(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request):
        form = PayableForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            if _block_if_locked(request, cd["date"]):
                return redirect("accruals")
            Payable.objects.create(date=cd["date"], vendor=cd["vendor"],
                supplier=cd.get("supplier"),
                description=cd["description"], amount=cd["amount"], department=cd["department"],
                category=cd["category"], due_date=cd.get("due_date"), recorded_by=request.user)
            messages.success(request, f"Payable to {cd['vendor']} recorded.")
        else:
            messages.error(request, "Could not record payable: " + form.errors.as_text())
        return redirect("accruals")


class AccrualCreate(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request):
        form = AccrualForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            if _block_if_locked(request, cd["date"]):
                return redirect("accruals")
            Accrual.objects.create(date=cd["date"], description=cd["description"],
                amount=cd["amount"], department=cd["department"], category=cd["category"],
                recorded_by=request.user)
            messages.success(request, "Accrual recorded.")
        else:
            messages.error(request, "Could not record accrual: " + form.errors.as_text())
        return redirect("accruals")


class PrepaymentCreate(DataEntryRequiredMixin, View):
    right = "record_expenses"
    def post(self, request):
        form = PrepaymentForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            if _block_if_locked(request, cd["date"]):
                return redirect("accruals")
            # the cash leaves now: record the payment as a PAID expense in the fund
            exp = Expense.objects.create(date=cd["date"], sabbath_week=sabbath_week_of(cd["date"]),
                department=cd["department"], description=f"Prepayment: {cd['description']}",
                amount=cd["amount"], category=cd["category"], method=Expense.Method.BANK,
                status=Expense.Status.PAID, paid_date=cd["date"], recorded_by=request.user,
                approved_by=request.user)
            Prepayment.objects.create(date=cd["date"], description=cd["description"],
                amount=cd["amount"], department=cd["department"], category=cd["category"],
                months=cd["months"], start_date=cd["start_date"], source_expense=exp,
                recorded_by=request.user)
            messages.success(request, "Prepayment recorded; the unexpired portion is shown as a "
                                      "prepaid asset.")
        else:
            messages.error(request, "Could not record prepayment: " + form.errors.as_text())
        return redirect("accruals")


@db_tx.atomic
def _settle(obj, request):
    """Kept only for callers outside this module. Both payables and accruals
    now settle through services.obligations, which supports instalments; this
    delegates rather than keeping a second, all-or-nothing implementation."""
    from .services import obligations as obligation_svc
    if obj.settled:
        return
    obligation_svc.settle(obj, user=request.user)


def _payment_date(request):
    raw = request.POST.get("paid_on")
    if not raw:
        return dt.date.today()
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise ValidationError("Enter a valid payment date.")


class PayableSettle(DataEntryRequiredMixin, View):
    """Pay a payable — all of it, or an instalment.

    An `amount` on the form pays that much and leaves the rest outstanding; no
    amount pays the balance, which is what the single button used to do. The
    work itself is in `services.payables.settle`, so this view and any other
    caller settle a payable exactly one way.
    """
    right = "record_expenses"

    def post(self, request, pk):
        from .services import payables as payable_svc

        obj = get_object_or_404(Payable, pk=pk)
        raw = (request.POST.get("amount") or "").strip()
        petty = bool(request.POST.get("paid_from_petty_cash"))
        from .services import petty_guard
        from .services.expenses import PettyFloatShort
        from .services.locks import petty_float_lock
        try:
            # #139: paying a bill from the tin must fit in the float; checked
            # under the float lock and rolled back if it doesn't.
            with petty_float_lock():
                on = _payment_date(request)
                before = petty_guard.snapshot([on or dt.date.today()]) if petty else {}
                expense = payable_svc.settle(
                    obj, amount=raw or None, user=request.user, on=on,
                    method=request.POST.get("method") or Expense.Method.BANK,
                    reference=request.POST.get("reference", ""),   # -> voucher_no
                    paid_from_petty_cash=petty)
                refusal = petty_guard.overdrawn(before)
                if refusal:
                    raise PettyFloatShort(refusal)
        except PettyFloatShort as exc:
            messages.error(request, f"Nothing was paid — {exc}")
            return redirect("accruals")
        except (ValidationError, InvalidOperation) as exc:
            msg = "; ".join(exc.messages) if hasattr(exc, "messages") \
                else "That is not a valid amount."
            messages.error(request, msg)
            return redirect("accruals")

        obj.refresh_from_db()
        if obj.settled:
            messages.success(
                request,
                f"Payable to {obj.vendor} is now settled in full "
                f"({_currency()}{expense.amount:,.2f} paid, charged to "
                f"{obj.department.name}).")
        else:
            messages.success(
                request,
                f"{_currency()}{expense.amount:,.2f} paid to {obj.vendor}. "
                f"{_currency()}{obj.balance:,.2f} still owing.")
        return redirect("accruals")


class PayableUnlinkPayment(TreasurerRequiredMixin, View):
    """Detach a payment linked to the wrong payable.

    Treasurer-only, and it removes the link rather than the expense: the money
    did leave the bank, and undoing a mis-linking by deleting a real payment
    would fix the paperwork by losing the cash.
    """

    def post(self, request, pk):
        from .services import payables as payable_svc

        expense = get_object_or_404(Expense, pk=pk, payable__isnull=False)
        try:
            payable = payable_svc.unlink_payment(expense, user=request.user)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("accruals")
        if payable is None:
            messages.error(request, "That payment is not linked to a payable.")
        else:
            messages.success(
                request,
                f"Payment detached. {payable.vendor} now shows "
                f"{_currency()}{payable.balance:,.2f} outstanding.")
        return redirect("accruals")


class AccrualSettle(DataEntryRequiredMixin, View):
    """Pay an accrual — all of it, or an instalment. Same shape as
    PayableSettle, same service underneath."""
    right = "record_expenses"

    def post(self, request, pk):
        from .services import obligations as obligation_svc

        obj = get_object_or_404(Accrual, pk=pk)
        try:
            expense = obligation_svc.settle(
                obj, amount=(request.POST.get("amount") or "").strip() or None,
                user=request.user, on=_payment_date(request),
                method=request.POST.get("method") or Expense.Method.BANK,
                reference=request.POST.get("reference", ""))
        except (ValidationError, InvalidOperation) as exc:
            messages.error(request, "; ".join(exc.messages)
                           if hasattr(exc, "messages") else "That is not a valid amount.")
            return redirect("accruals")

        obj.refresh_from_db()
        if obj.settled:
            messages.success(request, "Accrual settled in full and recorded as "
                                      "an expense.")
        else:
            messages.success(
                request,
                f"{_currency()}{expense.amount:,.2f} paid. "
                f"{_currency()}{obj.balance:,.2f} still owing.")
        return redirect("accruals")


class AccrualUnlinkPayment(TreasurerRequiredMixin, View):
    """Detach a payment linked to the wrong accrual, keeping the expense."""

    def post(self, request, pk):
        from .services import obligations as obligation_svc

        expense = get_object_or_404(Expense, pk=pk, accrual__isnull=False)
        try:
            obligation = obligation_svc.unlink_payment(expense, user=request.user)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("accruals")
        if obligation is None:
            messages.error(request, "That payment is not linked to an accrual.")
        else:
            messages.success(request, f"Payment detached. "
                                      f"{_currency()}{obligation.balance:,.2f} outstanding.")
        return redirect("accruals")


# ============================ Staff advances / imprest ============================

def _petty_float_refusal(on, amount, charge=None, *, available=None):
    """The sentence refusing a petty-cash disbursement the tin cannot cover, or
    None when it can.

    The charge is part of the amount asked of the tin, not an afterthought.
    `_sync_advance_charge` and `_sync_topup_charge` book the bank/M-Pesa sending
    charge as a FURTHER petty disbursement whenever the advance came out of the
    float (`paid_from_petty_cash=adv.from_petty_cash`), so a guard that weighs
    only the cash handed over lets an advance for exactly the float leave the
    box holding minus the charge. A physical box of notes cannot hold minus
    anything — and worse, `petty_balance_asof` and the petty-cash register then
    agree with each other about the impossible figure, so the two readings that
    exist to cross-check one another both confirm it.

    One function because this rule was written twice and was right once: the
    top-up screen tested `amount + charge`, the issue screen next to it tested
    `amount`, and nothing on either form hid the charge box from the other's
    user. `available` is for the caller that has already worked out a different
    figure for what the tin can spare (an edit nets out the advance's own
    existing draw on the float).
    """
    from decimal import Decimal
    amount = amount or Decimal(0)
    charge = charge or Decimal(0)
    avail = _petty_balance_asof(on) if available is None else available
    if amount + charge <= avail:
        return None
    wanted = (f"KSh {amount:,.2f}" if not charge else
              f"KSh {amount:,.2f} plus a KSh {charge:,.2f} sending charge")
    return (f"The petty-cash float is only KSh {avail:,.2f} on {on:%d %b %Y}; "
            f"top it up before taking {wanted} out of it.")


class AdvanceListView(ReadAccessMixin, ListView):
    template_name = "cashbook/advance_list.html"
    context_object_name = "advances"
    paginate_by = 40

    def get_queryset(self):
        from .models import StaffAdvance
        return StaffAdvance.objects.select_related("department").all()

    def get_context_data(self, **kwargs):
        from decimal import Decimal
        ctx = super().get_context_data(**kwargs)
        today = dt.date.today()
        bank_out = outstanding_bank_advances_total(today)
        all_out = outstanding_advances_total(today)
        petty_out = max(all_out - bank_out, Decimal(0))
        ctx.update({
            "total_outstanding": all_out,
            "bank_outstanding": bank_out,
            "petty_outstanding": petty_out,
        })
        return ctx


class AdvanceCreate(AdvanceAccessMixin, View):
    template_name = "cashbook/advance_form.html"

    def get(self, request):
        from .fund_requests import request_from_query
        req = request_from_query(request, "ADVANCE")
        ctx = {"departments": Department.objects.filter(active=True).order_by("name"),
               "petty_balance": _petty_balance_asof(dt.date.today()),
               "today": dt.date.today().isoformat()}
        if req:
            # paying a leader's advance request (C1): open pre-filled
            ctx["fund_request"] = req
            ctx["adv"] = {"staff_name": req.claimant, "department_id": req.department_id,
                          "amount": req.amount, "purpose": req.description[:200]}
        return render(request, self.template_name, ctx)

    def post(self, request):
        from .models import StaffAdvance
        dept = Department.objects.filter(pk=request.POST.get("department")).first()
        try:
            amount, charge = advance_amounts(request.POST.get("amount"), request.POST.get("bank_charge"))
            issued = dt.date.fromisoformat(request.POST.get("date_issued") or dt.date.today().isoformat())
        except (ValidationError, ValueError):
            messages.error(request, "Check the advance amount, charge and issue date.")
            return redirect("advance_new")
        name = (request.POST.get("staff_name") or "").strip()
        if not (dept and name and amount > 0):
            messages.error(request, "Staff name, fund and a positive amount are required.")
            return redirect("advance_new")
        if _block_if_locked(request, issued):
            return redirect("advance_new")
        from_petty = request.POST.get("from_petty_cash") in ("1", "on", "true")
        method = request.POST.get("method") or "CASH"
        if from_petty:
            method = "CASH"   # petty cash is, by definition, cash
        # The float check and the write are one locked step (recommendation #3):
        # a second advance issued in the same second waits here, then checks a
        # balance that already includes this one.
        from cashbook.services.locks import petty_float_lock
        from django.db import transaction
        from .services import fund_requests as fr_svc
        try:
            adv = self._issue(request, petty_float_lock, transaction, fr_svc, name=name,
                              dept=dept, amount=amount, issued=issued, method=method,
                              from_petty=from_petty, charge=charge)
        except fr_svc.RequestError as exc:
            messages.error(request, str(exc))
            return redirect("advance_new")
        if adv is None:
            return redirect("advance_new")
        messages.success(request, "Advance recorded." + (
            " Petty-cash float reduced accordingly." if from_petty else "")
            + (f" Bank/M-Pesa charge of KSh {charge:,.2f} recorded." if charge else ""))
        return redirect("advance_detail", pk=adv.pk)

    def _issue(self, request, petty_float_lock, transaction, fr_svc, *, name, dept,
               amount, issued, method, from_petty, charge):
        """Check the float, write the advance and mark its request paid, as
        one locked step; None when the float refuses it."""
        from .models import StaffAdvance
        with petty_float_lock(), transaction.atomic():
            if from_petty:
                refusal = _petty_float_refusal(issued, amount, charge)
                if refusal:
                    messages.error(request, refusal)
                    return None
            adv = StaffAdvance.objects.create(
                staff_name=name, department=dept, amount=amount, date_issued=issued,
                purpose=(request.POST.get("purpose") or "")[:200],
                method=method, from_petty_cash=from_petty, bank_charge=charge,
                reference=(request.POST.get("reference") or "")[:40],
                issued_by=request.user)
            _sync_advance_charge(adv, request.user)
            from .fund_requests import request_to_pay
            fund_req = request_to_pay(request, "ADVANCE")
            if fund_req:
                fr_svc.link_advance(fund_req, adv, request.user)
                messages.info(request, f"{fund_req.claimant}'s request is marked paid and "
                                       f"they have been told.")
        return adv


def apply_advance_edit(adv, post, user, *, allow_petty_toggle=True):
    """Apply an edit to an advance from POST data and keep everything in step
    (petty float recomputes from the live fields; the bank-charge expense is
    re-synced). Returns (ok, error_message)."""
    from .models import StaffAdvance
    name = (post.get("staff_name") or adv.staff_name).strip()
    dept = Department.objects.filter(pk=post.get("department")).first() or adv.department
    from core.models import period_locked
    try:
        amount, charge = advance_amounts(post.get("amount") or adv.amount, post.get("bank_charge"))
        issued = dt.date.fromisoformat(post.get("date_issued") or adv.date_issued.isoformat())
    except (ValidationError, ValueError):
        return False, "Check the advance amount, charge and issue date."
    if period_locked(adv.date_issued) or period_locked(issued):
        return False, "An advance cannot be moved into or out of a locked period."
    if adv.topups.filter(date__lt=issued).exists() or adv.expenses.filter(date__lt=issued).exists():
        return False, "An advance must be issued before its first top-up or expense."
    if amount <= adv.topups_total or adv.amount - amount > available_onward(adv, adv.date_issued):
        return False, "The issue must cover the spending and returns already recorded."
    from_petty = adv.from_petty_cash
    if allow_petty_toggle:
        from_petty = post.get("from_petty_cash") in ("1", "on", "true")
    if (from_petty != adv.from_petty_cash or dept != adv.department) and (
            adv.expenses.exists() or adv.topups.exists() or adv.returned_to_petty):
        return False, "Correct the linked expenses, top-ups and returns before changing the fund or cash source."
    method = "CASH" if from_petty else (post.get("method") or adv.method)
    # validate petty float can still cover a petty advance (excluding this advance's
    # own current contribution so an unchanged edit doesn't false-trip)
    if from_petty:
        avail = _petty_balance_asof(issued) + adv.petty_cash_out_asof(issued)
        # The charge already booked for this advance is one of the petty
        # disbursements `petty_balance_asof` has taken out, and
        # `_sync_advance_charge` is about to replace it with the new one. Add it
        # back so the tin is asked about the NEW charge once rather than about
        # both — the same rule the issue and top-up screens ask, on the figures
        # an edit leaves standing.
        old_charge = adv.charge_expense
        if old_charge is not None and old_charge.paid_from_petty_cash \
                and old_charge.date <= issued:
            avail += old_charge.amount
        still_out = amount - sum((t.amount for t in adv.topups.all() if t.date > issued), Decimal(0))
        if adv.settled_on and adv.settled_on <= issued:
            still_out -= adv.returned_to_petty
        refusal = _petty_float_refusal(issued, still_out, charge, available=avail)
        if refusal:
            return False, refusal
    adv.staff_name = name[:120]
    adv.department = dept
    adv.amount = amount
    adv.date_issued = issued
    adv.method = method
    adv.from_petty_cash = from_petty
    adv.bank_charge = charge
    adv.purpose = (post.get("purpose") or adv.purpose)[:200]
    adv.reference = (post.get("reference") or adv.reference)[:40]
    adv.save()
    _sync_advance_charge(adv, user)
    refresh_advance_status(adv)
    return True, None


class AdvanceEdit(AdvanceAccessMixin, View):
    """Edit an advance. Treasurers/assistants may edit any advance; a closed
    advance can only be amended by a treasurer (enforced below)."""
    template_name = "cashbook/advance_form.html"

    def _get(self, pk):
        from .models import StaffAdvance
        return get_object_or_404(StaffAdvance, pk=pk)

    def get(self, request, pk):
        adv = self._get(pk)
        return render(request, self.template_name, {
            "adv": adv, "editing": True,
            "departments": Department.objects.filter(active=True).order_by("name"),
            "petty_balance": _petty_balance_asof(dt.date.today()),
            "today": adv.date_issued.isoformat()})

    def post(self, request, pk):
        from core import roles
        adv = self._get(pk)
        if adv.status == "CLOSED" and not roles.is_treasurer(request.user):
            messages.error(request, "A closed advance can only be amended by a treasurer.")
            return redirect("advance_detail", pk=pk)
        if _block_if_locked(request, adv.date_issued):
            return redirect("advance_detail", pk=pk)
        from cashbook.services.locks import petty_float_lock
        with petty_float_lock():
            adv.refresh_from_db(from_queryset=type(adv).objects.select_for_update())
            if adv.status == "CLOSED" and not roles.is_treasurer(request.user):
                messages.error(request, "A closed advance can only be amended by a treasurer.")
                return redirect("advance_detail", pk=pk)
            ok, err = apply_advance_edit(adv, request.POST, request.user)
        if not ok:
            messages.error(request, err)
            return redirect("advance_edit", pk=pk)
        messages.success(request, "Advance updated.")
        return redirect("advance_detail", pk=pk)


class AdvanceDelete(TreasurerRequiredMixin, View):
    """Delete an unused advance and its sending fee together."""
    @db_tx.atomic
    def post(self, request, pk):
        from .models import StaffAdvance
        adv = get_object_or_404(StaffAdvance.objects.select_for_update(), pk=pk)
        if adv.topups.exists() or adv.returned_to_petty:
            messages.error(request, "Correct the linked top-ups or returned cash before deleting this advance.")
            return redirect("advance_detail", pk=pk)
        if _block_if_locked(request, adv.date_issued):
            return redirect("advance_detail", pk=pk)
        # an advance can only be deleted if nothing has been accounted against it
        if adv.expenses.exists():
            messages.error(request, "This advance has expenses recorded against it. "
                "Remove those expenses first, then delete the advance.")
            return redirect("advance_detail", pk=pk)
        # detach and remove the church's sending-charge expense (not an accounting
        # line against the advance), then delete the advance
        if adv.charge_expense_id:
            ce = adv.charge_expense
            adv.charge_expense = None
            adv.save(update_fields=["charge_expense"])
            ce.delete()
        adv.delete()
        messages.success(request, "Advance deleted.")
        return redirect("advance_list")


class AdvanceDetail(ReadAccessMixin, View):
    template_name = "cashbook/advance_detail.html"

    def get(self, request, pk):
        from .models import StaffAdvance
        adv = get_object_or_404(StaffAdvance, pk=pk)
        return render(request, self.template_name, _advance_detail_ctx(adv, user=request.user))


def _sync_advance_charge(adv, user):
    """Create / update / remove the BANK_CHARGE expense for the charge the CHURCH
    incurs when sending an advance to the holder (adv.bank_charge). This is the
    church's cost, so it is booked against the fund but does NOT reduce the advance
    the holder must account for — it is not linked via the `advance` FK. The
    charge_expense one-to-one keeps a handle on it for edits/removal."""
    from decimal import Decimal
    from .models import Expense
    charge = adv.bank_charge or Decimal(0)
    exp = adv.charge_expense
    if charge and charge > 0:
        if exp:
            exp.date = adv.date_issued
            exp.amount = charge
            exp.department = adv.department
            exp.method = adv.method
            exp.claimant = adv.staff_name
            exp.paid_from_petty_cash = adv.from_petty_cash
            exp.description = f"Bank/M-Pesa charge — sending advance to {adv.staff_name}"
            exp.save(update_fields=["date", "amount", "department", "method",
                                    "claimant", "paid_from_petty_cash", "description"])
        else:
            exp = Expense.objects.create(
                date=adv.date_issued, sabbath_week=sabbath_week_of(adv.date_issued),
                department=adv.department,
                description=f"Bank/M-Pesa charge — sending advance to {adv.staff_name}",
                amount=charge, category=Expense.Category.BANK_CHARGE,
                claimant=adv.staff_name, method=adv.method,
                paid_from_petty_cash=adv.from_petty_cash,
                status=Expense.Status.PAID, paid_date=adv.date_issued,
                recorded_by=user, approved_by=user)
            adv.charge_expense = exp
            adv.save(update_fields=["charge_expense"])
    elif exp:
        # charge removed — delete the linked expense
        adv.charge_expense = None
        adv.save(update_fields=["charge_expense"])
        exp.delete()


def _advance_import_sample():
    """A sample .xlsx for importing expenses against a staff advance."""
    import io, openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Advance expenses"
    head = ["Date", "Description", "Category", "Amount", "Charge"]
    ws.append(head)
    for c in range(1, len(head) + 1):
        ws.cell(1, c).font = Font(bold=True, color="FFFFFF")
        ws.cell(1, c).fill = PatternFill("solid", fgColor="1F5F4F")
    ws.append(["2026-06-06", "Bus fare to venue", "Transport", 800, 0])
    ws.append(["2026-06-06", "Refreshments", "Refreshments / catering", 1500, 30])
    ws.column_dimensions["B"].width = 34
    ws.column_dimensions["C"].width = 24
    ref = wb.create_sheet("Lists")
    ref["A1"] = "Category"; ref["A1"].font = Font(bold=True)
    cats = [c.label for c in Expense.Category]
    for i, c in enumerate(cats, start=2):
        ref.cell(i, 1, c)
    dv = DataValidation(type="list", formula1=f"=Lists!$A$2:$A${len(cats)+1}",
                        allow_blank=True)
    ws.add_data_validation(dv); dv.add("C2:C500")
    info = wb.create_sheet("How to fill this in")
    for i, line in enumerate([
        "Import expenses onto a staff advance",
        "",
        "One row per expense the advance holder spent.",
        "  - Date  — YYYY-MM-DD (required).",
        "  - Description — what it was for (required).",
        "  - Category — pick from the list (optional; defaults to Other).",
        "  - Amount — the amount spent (required).",
        "  - Charge — any M-Pesa/bank fee paid on that payment (optional).",
        "",
        "The total of Amount + Charge across all rows cannot exceed the",
        "advance's remaining balance. If it does, nothing is imported.",
    ], start=1):
        info.cell(i, 1, line)
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return buf


class AdvanceExpenseImportView(View):
    """Import a spreadsheet of expenses onto one staff advance. Available to the
    treasurer/assistant and to the department leader who owns the advance. The
    combined total (amount + charge) may not exceed the advance's remaining
    balance — an over-budget file is rejected in full."""
    template_name = "cashbook/advance_import.html"

    def _get_advance(self, request, pk):
        from .models import StaffAdvance
        from core import roles
        adv = get_object_or_404(StaffAdvance, pk=pk)
        user = request.user
        if roles.can_enter_data(user):
            return adv, False
        # a leader may import onto advances in their departments
        if roles.is_leader(user):
            from leaders.permissions import assert_department_allowed
            if assert_department_allowed(user, adv.department_id):
                return adv, True
        return None, False

    def get(self, request, pk):
        from django.http import HttpResponse
        if request.GET.get("download"):
            buf = _advance_import_sample()
            resp = HttpResponse(buf.getvalue(),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            resp["Content-Disposition"] = 'attachment; filename="advance_expenses_template.xlsx"'
            return resp
        adv, is_leader = self._get_advance(request, pk)
        if not adv:
            return redirect("leader_dashboard" if request.user else "dashboard")
        return render(request, self.template_name,
                      {"adv": adv, "is_leader_view": is_leader})

    def post(self, request, pk):
        import openpyxl, datetime as _dt
        adv, is_leader = self._get_advance(request, pk)
        if not adv:
            return redirect("dashboard")
        back = ("leader_advance_detail" if is_leader else "advance_detail")
        if adv.status == adv.Status.CLOSED:
            messages.error(request, "This advance is closed.")
            return redirect(back, pk=pk)
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose a spreadsheet to upload.")
            return redirect("advance_import", pk=pk)
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:  # noqa: BLE001
            messages.error(request, "Could not read that file — please upload a .xlsx.")
            return redirect("advance_import", pk=pk)
        ws = (wb["Advance expenses"] if "Advance expenses" in wb.sheetnames
              else wb.active)
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            messages.error(request, "The sheet is empty.")
            return redirect("advance_import", pk=pk)
        header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]

        def col(*names):
            for n in names:
                if n in header:
                    return header.index(n)
            return None
        c_date, c_desc = col("date"), col("description", "details", "expense")
        c_amt, c_cat = col("amount", "value"), col("category")
        c_charge = col("charge", "m-pesa charge", "transaction charge")
        if c_date is None or c_desc is None or c_amt is None:
            messages.error(request, "Need at least Date, Description and Amount columns "
                                    "— please use the template.")
            return redirect("advance_import", pk=pk)

        cat_labels = {c.label.upper(): c.value for c in Expense.Category}
        cat_labels.update({c.value: c.value for c in Expense.Category})

        def pdate(v):
            if isinstance(v, _dt.datetime):
                return v.date()
            if isinstance(v, _dt.date):
                return v
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
                try:
                    return _dt.datetime.strptime(str(v).strip(), fmt).date()
                except (ValueError, TypeError):
                    continue
            return None

        plan, errors, total = [], [], Decimal(0)
        for i, r in enumerate(rows[1:], start=2):
            desc = (str(r[c_desc]).strip() if c_desc < len(r) and r[c_desc] else "")
            d = pdate(r[c_date]) if c_date < len(r) else None
            if not any(cell not in (None, "") for cell in r):
                continue
            try:
                amt, charge = advance_amounts(
                    r[c_amt] if c_amt < len(r) else None,
                    r[c_charge] if c_charge is not None and c_charge < len(r) else None)
            except ValidationError:
                errors.append(f"Row {i}: check the amount and charge.")
                continue
            if not (desc and d and amt > 0):
                errors.append(f"Row {i}: needs a date, description and positive amount.")
                continue
            cat_raw = (str(r[c_cat]).strip().upper() if c_cat is not None
                       and c_cat < len(r) and r[c_cat] else "")
            if cat_raw and cat_raw not in cat_labels:
                errors.append(f"Row {i}: unknown expense category.")
                continue
            category = cat_labels.get(cat_raw, Expense.Category.OTHER)
            plan.append({"row": i, "date": d, "desc": desc, "amount": amt,
                         "charge": charge, "category": category})
            total += amt + charge

        if errors or not plan:
            messages.error(request, "Nothing was imported. " + " ".join(errors[:3]))
            return redirect("advance_import", pk=pk)

        # the whole-batch balance cap: reject the import entirely if it exceeds
        if total > adv.balance:
            messages.error(request,
                f"This file accounts for KSh {total:,.2f}, but only "
                f"KSh {adv.balance:,.2f} is left on the advance. Nothing was "
                "imported — reduce the entries and try again.")
            return redirect("advance_import", pk=pk)

        claimant = adv.staff_name
        if is_leader:
            claimant = request.user.get_full_name() or request.user.username
        with db_tx.atomic():
            for p in plan:
                _, err = _record_advance_expense(
                    adv, date=p["date"], desc=p["desc"], amount=p["amount"],
                    category=p["category"], user=request.user, claimant=claimant,
                    charge=p["charge"])
                if err:
                    db_tx.set_rollback(True)
                    messages.error(request, f"Nothing was imported. Row {p['row']}: {err}")
                    return redirect("advance_import", pk=pk)
        messages.success(request, f"{len(plan)} expense(s) imported onto the advance.")
        return redirect(back, pk=pk)


class AdvanceAddExpense(AdvanceAccessMixin, View):
    """Record a receipt/expense that settles part of an advance."""
    def post(self, request, pk):
        from .models import StaffAdvance
        adv = get_object_or_404(StaffAdvance, pk=pk)
        try:
            amount, charge = advance_amounts(request.POST.get("amount"), request.POST.get("charge"))
            d = dt.date.fromisoformat(request.POST.get("date") or dt.date.today().isoformat())
        except (ValueError, ValidationError):
            messages.error(request, "Check the amount, charge and date.")
            return redirect("advance_detail", pk=pk)
        desc = (request.POST.get("description") or "").strip()
        _exp, err = _record_advance_expense(adv, date=d, desc=desc, amount=amount,
            category=request.POST.get("category"), user=request.user, charge=charge)
        if err:
            messages.error(request, err)
        else:
            messages.success(request, "Expense recorded against the advance."
                + (f" Transaction charge of KSh {charge:,.2f} added." if charge else ""))
        return redirect("advance_detail", pk=pk)


class AdvanceTopUpView(AdvanceAccessMixin, View):
    """Issue more cash onto an open advance (carry a small leftover forward into a
    larger working advance instead of retiring and re-issuing). An optional
    bank/M-Pesa charge for sending the top-up is the church's own cost — booked
    as an expense against the fund but not added to what the holder must
    account for (mirrors how the charge on the original issue is handled)."""
    def post(self, request, pk):
        from .models import StaffAdvance, AdvanceTopUp
        adv = get_object_or_404(StaffAdvance, pk=pk)
        if adv.status == StaffAdvance.Status.CLOSED:
            messages.error(request, "This advance is closed; issue a new one instead.")
            return redirect("advance_detail", pk=pk)
        try:
            amount, charge = advance_amounts(request.POST.get("amount"), request.POST.get("charge"))
            d = dt.date.fromisoformat(request.POST.get("date") or dt.date.today().isoformat())
        except (ValueError, ValidationError):
            messages.error(request, "Check the amount, charge and date.")
            return redirect("advance_detail", pk=pk)
        if _block_if_locked(request, d):
            return redirect("advance_detail", pk=pk)
        from cashbook.services.locks import petty_float_lock
        with petty_float_lock():
            adv.refresh_from_db(from_queryset=StaffAdvance.objects.select_for_update())
            if adv.status == StaffAdvance.Status.CLOSED or d < adv.date_issued:
                messages.error(request, "Choose an open advance and a date on or after issue.")
                return redirect("advance_detail", pk=pk)
            try:
                StaffAdvance._meta.get_field("amount").clean(adv.amount + amount, adv)
            except ValidationError:
                messages.error(request, "The new advance total would exceed the supported amount.")
                return redirect("advance_detail", pk=pk)
            if adv.from_petty_cash:
                refusal = _petty_float_refusal(d, amount, charge)
                if refusal:
                    messages.error(request, refusal)
                    return redirect("advance_detail", pk=pk)
            tu = AdvanceTopUp.objects.create(advance=adv, date=d, amount=amount,
                charge=charge, note=(request.POST.get("note") or "")[:200],
                issued_by=request.user)
            adv.amount = (adv.amount or Decimal(0)) + amount
            if adv.status == StaffAdvance.Status.SETTLED:
                adv.status = StaffAdvance.Status.PARTLY   # reopened by fresh cash
            adv.save(update_fields=["amount", "status"])
            if charge > 0:
                _sync_topup_charge(tu, adv, request.user)
        msg = f"Topped up by KSh {amount:,.2f}. New advance total KSh {adv.amount:,.2f}."
        if charge > 0:
            msg += f" A KSh {charge:,.2f} sending charge was booked against the fund."
        messages.success(request, msg)
        return redirect("advance_detail", pk=pk)


def _sync_topup_charge(tu, adv, user):
    """Create the BANK_CHARGE expense for the charge incurred sending a top-up —
    the church's cost, booked against the fund but not linked via `advance` (so
    it never reduces what the holder must account for)."""
    from .models import Expense
    exp = Expense.objects.create(
        date=tu.date, sabbath_week=sabbath_week_of(tu.date), department=adv.department,
        description=f"Bank/M-Pesa charge — topping up advance for {adv.staff_name}",
        amount=tu.charge, category=Expense.Category.BANK_CHARGE,
        claimant=adv.staff_name, method=adv.method,
        paid_from_petty_cash=adv.from_petty_cash,
        status=Expense.Status.PAID, paid_date=tu.date,
        recorded_by=user, approved_by=user)
    tu.charge_expense = exp
    tu.save(update_fields=["charge_expense"])


class AdvanceTopUpReverseView(TreasurerRequiredMixin, View):
    """Reverse a top-up on an advance: remove the top-up, decrement the advance
    total, and restore the source (the petty-cash float recovers automatically
    once the top-up no longer counts as outstanding)."""
    @db_tx.atomic
    def post(self, request, pk, topup_id):
        from .models import StaffAdvance, AdvanceTopUp
        adv = get_object_or_404(StaffAdvance.objects.select_for_update(), pk=pk)
        tu = get_object_or_404(AdvanceTopUp, pk=topup_id, advance=adv)
        if adv.status == StaffAdvance.Status.CLOSED or tu.amount > available_onward(adv, tu.date):
            messages.error(request, "This top-up is already accounted for or the advance is closed.")
            return redirect("advance_detail", pk=pk)
        if tu.charge_expense_id and _block_if_locked(request, tu.charge_expense.date):
            return redirect("advance_detail", pk=pk)
        if _block_if_locked(request, tu.date):
            return redirect("advance_detail", pk=pk)
        amount = tu.amount
        adv.amount = max((adv.amount or Decimal(0)) - amount, Decimal(0))
        adv.save(update_fields=["amount"])
        charge_note = ""
        if tu.charge_expense_id:
            tu.charge_expense.delete()
            charge_note = " Its sending charge was removed too."
        tu.delete()
        refresh_advance_status(adv)
        messages.success(request, f"Top-up of KSh {amount:,.2f} reversed. "
            f"New advance total KSh {adv.amount:,.2f}"
            + (" — the petty-cash float has been restored." if adv.from_petty_cash
               else ".") + charge_note)
        return redirect("advance_detail", pk=pk)


class AdvanceClose(TreasurerRequiredMixin, View):
    @db_tx.atomic
    def post(self, request, pk):
        from .models import StaffAdvance
        adv = get_object_or_404(StaffAdvance.objects.select_for_update(), pk=pk)
        # Replaying a close must never move its settlement to a later period.
        if adv.status == StaffAdvance.Status.CLOSED:
            messages.info(request, "This advance has already been closed.")
            return redirect("advance_detail", pk=pk)
        day = dt.date.today()
        if _block_if_locked(request, day):
            return redirect("advance_detail", pk=pk)
        if (day < adv.date_issued or adv.topups.filter(date__gt=day).exists()
                or adv.expenses.filter(date__gt=day).exists()):
            messages.error(request, "An advance cannot close before its last movement.")
            return redirect("advance_detail", pk=pk)
        if adv.from_petty_cash:
            try:
                ret = StaffAdvance._meta.get_field("returned_to_petty").clean(
                    request.POST.get("returned_to_petty") or "0", adv)
            except ValidationError:
                messages.error(request, "Enter a valid cash return.")
                return redirect("advance_detail", pk=pk)
            if ret < 0 or ret > max(adv.balance, Decimal(0)):
                messages.error(request, "The returned amount must be between zero and the remaining balance.")
                return redirect("advance_detail", pk=pk)
            if ret > 0:
                adv.returned_to_petty = ret
        adv.status = StaffAdvance.Status.CLOSED
        adv.settled_on = day
        adv.note = (request.POST.get("note") or adv.note)[:1000]
        adv.save(update_fields=["status", "settled_on", "note", "returned_to_petty"])
        messages.success(request, "Advance closed." + (
            " Returned cash credited back to petty cash." if adv.from_petty_cash
            and adv.returned_to_petty else ""))
        return redirect("advance_detail", pk=pk)


class ExpenseCategoryList(TreasurerRequiredMixin, View):
    template_name = "cashbook/categories.html"

    def get(self, request):
        from .models import ExpenseCategory, Expense
        return render(request, self.template_name, {
            "builtin": Expense.Category.choices,
            "custom": ExpenseCategory.objects.all()})

    def post(self, request):
        from .models import ExpenseCategory
        action = request.POST.get("action")
        if action == "add":
            label = (request.POST.get("label") or "").strip()
            code = (request.POST.get("code") or "").strip().upper().replace(" ", "_")[:20]
            is_liab = bool(request.POST.get("is_liability"))
            if label and code:
                ExpenseCategory.objects.get_or_create(
                    code=code, defaults={"label": label, "is_liability": is_liab})
                messages.success(request, f"Added category “{label}”.")
            else:
                messages.error(request, "Both a code and a label are required.")
        elif action == "toggle":
            ec = ExpenseCategory.objects.filter(pk=request.POST.get("id")).first()
            if ec:
                ec.active = not ec.active
                ec.save(update_fields=["active"])
                messages.success(request, f"“{ec.label}” is now {'active' if ec.active else 'inactive'}.")
        elif action == "toggle_liability":
            ec = ExpenseCategory.objects.filter(pk=request.POST.get("id")).first()
            if ec:
                ec.is_liability = not ec.is_liability
                ec.save(update_fields=["is_liability"])
                # refile existing vouchers in this category (classification
                # only — accounting entries and audit history untouched)
                from .models import Expense as _E
                new_class = (_E.DocClass.LIABILITY if ec.is_liability
                             else _E.DocClass.EXPENSE)
                n = _E.objects.filter(category=ec.code).update(doc_class=new_class)
                messages.success(request,
                    f"“{ec.label}” is now a {'liability' if ec.is_liability else 'normal expense'} "
                    f"category ({n} existing voucher{'s' if n != 1 else ''} refiled).")
        return redirect("expense_categories")


class ExpenseRecategorizeView(TreasurerRequiredMixin, View):
    """Download all expenses as a spreadsheet for offline editing, then re-import
    to update the category and/or the expenditure type (capital vs recurrent).
    The round-trip is keyed on the expense ID; amounts, dates, descriptions and
    other fields in the file are ignored, so a treasurer can fix many
    mis-categorised expenses quickly without risking the rest of the ledger."""
    template_name = "cashbook/recategorize.html"

    def get(self, request):
        if request.GET.get("download"):
            return self._download(request)
        # show the upload form + the valid category list
        return render(request, self.template_name, {
            "categories": Expense.Category.choices})

    def _download(self, request):
        import io
        import openpyxl
        from openpyxl.styles import Font, PatternFill
        from django.http import HttpResponse
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Expenses"
        head = ["ID", "Date", "Description", "Fund", "Amount",
                "Current category", "New category (edit this)",
                "Current type", "New type (capital/recurrent)"]
        ws.append(head)
        for c in range(1, len(head) + 1):
            ws.cell(1, c).font = Font(bold=True, color="FFFFFF")
            ws.cell(1, c).fill = PatternFill("solid", fgColor="1F5F4F")
        # a reference sheet of valid category codes
        ref = wb.create_sheet("Valid categories")
        ref.append(["Code", "Label"])
        ref.cell(1, 1).font = Font(bold=True); ref.cell(1, 2).font = Font(bold=True)
        for code, label in Expense.Category.choices:
            ref.append([code, label])
        ref.append([])
        ref.append(["Expenditure type", ""])
        for code, label in Expense.ExpenditureType.choices:
            ref.append([code, label])
        for x in (Expense.objects.select_related("department")
                  .order_by("-date", "-id")):
            ws.append([x.id, x.date.isoformat(), x.description,
                       x.department.name if x.department_id else "",
                       float(x.amount), x.get_category_display(),
                       x.get_category_display(),
                       x.get_expenditure_type_display() if x.expenditure_type else "",
                       x.get_expenditure_type_display() if x.expenditure_type else ""])
        ws.column_dimensions["C"].width = 34
        ws.column_dimensions["F"].width = 20
        ws.column_dimensions["G"].width = 22
        ws.column_dimensions["I"].width = 24
        buf = io.BytesIO(); wb.save(buf)
        resp = HttpResponse(buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="expenses_to_recategorize.xlsx"'
        return resp

    @db_tx.atomic
    def post(self, request):
        import openpyxl
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose the edited spreadsheet to upload.")
            return redirect("expense_recategorize")
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:
            from core.utils import log_exception as _lx; _lx('cashbook/views.py')
            messages.error(request, "Could not read that file — is it the .xlsx you downloaded?")
            return redirect("expense_recategorize")
        ws = wb["Expenses"] if "Expenses" in wb.sheetnames else wb.active

        # build label -> code and code -> code lookups so the file can carry
        # either the human label ("Transport") or the raw code ("TRANSPORT")
        by_label = {lbl.lower(): code for code, lbl in Expense.Category.choices}
        by_code = {code.upper(): code for code, _ in Expense.Category.choices}
        type_by_label = {lbl.lower(): code for code, lbl in Expense.ExpenditureType.choices}
        type_by_code = {code.upper(): code for code, _ in Expense.ExpenditureType.choices}

        header = [str(c.value).strip().lower() if c.value else "" for c in ws[1]]
        try:
            id_col = header.index("id")
            new_col = header.index("new category (edit this)")
        except ValueError:
            messages.error(request, "That doesn't look like the recategorise template "
                                    "(missing the ID or New category column).")
            return redirect("expense_recategorize")
        # optional type column (older templates won't have it)
        type_col = next((i for i, h in enumerate(header)
                         if h.startswith("new type")), None)

        from core.models import PeriodLocks
        from .services.refunds import locked_refund_refusal
        locks = PeriodLocks()
        updated = unchanged = bad = missing = typed = locked = 0
        bad_rows = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            if id_col >= len(row) or row[id_col] in (None, ""):
                continue
            try:
                eid = int(row[id_col])
            except (TypeError, ValueError):
                continue
            exp = Expense.objects.filter(pk=eid).first()
            if not exp:
                missing += 1
                continue
            if locks.covers(exp.date) or (locks.months and locked_refund_refusal(exp)):
                locked += 1
                continue
            dirty = []
            # category
            raw = row[new_col] if new_col < len(row) else None
            if raw not in (None, ""):
                key = str(raw).strip()
                code = by_code.get(key.upper()) or by_label.get(key.lower())
                if not code:
                    bad += 1
                    if len(bad_rows) < 10:
                        bad_rows.append(f"#{eid}: “{key}”")
                elif exp.category != code:
                    exp.category = code
                    dirty.append("category")
            # expenditure type (capital / recurrent)
            if type_col is not None and type_col < len(row):
                traw = row[type_col]
                if traw not in (None, ""):
                    tkey = str(traw).strip()
                    tcode = type_by_code.get(tkey.upper()) or type_by_label.get(tkey.lower())
                    if not tcode:
                        bad += 1
                        if len(bad_rows) < 10:
                            bad_rows.append(f"#{eid}: type “{tkey}”")
                    elif exp.expenditure_type != tcode:
                        exp.expenditure_type = tcode
                        dirty.append("expenditure_type")
            if dirty:
                exp.save(update_fields=dirty)
                updated += 1 if "category" in dirty else 0
                typed += 1 if "expenditure_type" in dirty else 0
            else:
                unchanged += 1

        parts = []
        if updated:
            parts.append(f"{updated} re-categorised")
        if typed:
            parts.append(f"{typed} type changed")
        if not parts:
            parts.append("0 changed")
        if unchanged:
            parts.append(f"{unchanged} unchanged")
        if missing:
            parts.append(f"{missing} not found")
        if locked:
            parts.append(f"{locked} skipped (period locked)")
        if bad:
            parts.append(f"{bad} with an unrecognised value")
        msg = ", ".join(parts) + "."
        if bad_rows:
            msg += " Unrecognised: " + "; ".join(bad_rows)
        (messages.success if (updated or typed) else messages.warning)(request, msg)
        return redirect("expense_list")


# ===========================================================================
# Bulk expense import (item 5)
# ===========================================================================
class ExpenseImportView(DataEntryRequiredMixin, View):
    """Bulk-load expenses from a spreadsheet: date, fund, description, amount,
    category, method, claimant, voucher. Honours the approval setting (auto-approve
    when approval isn't required, otherwise lands as pending)."""
    right = "record_expenses"
    template_name = "cashbook/import.html"

    def _scoped_departments(self, user):
        from departments.models import Department
        return Department.objects.all()

    CATEGORY_LABELS = {c.label.upper(): c.value for c in Expense.Category}
    CATEGORY_LABELS.update({c.value: c.value for c in Expense.Category})
    # friendly aliases
    CATEGORY_LABELS.update({
        "ALLOWANCE": "ALLOWANCE", "HONORARIA": "ALLOWANCE", "TRANSPORT": "TRANSPORT",
        "FARE": "TRANSPORT", "REFRESHMENTS": "REFRESHMENTS", "CATERING": "REFRESHMENTS",
        "FOOD": "REFRESHMENTS", "MATERIALS": "MATERIALS", "SUPPLIES": "MATERIALS",
        "STATIONERY": "STATIONERY", "PRINTING": "STATIONERY", "UTILITIES": "UTILITIES",
        "POWER": "UTILITIES", "WATER": "UTILITIES", "MAINTENANCE": "MAINTENANCE",
        "REPAIRS": "MAINTENANCE", "CONSTRUCTION": "CONSTRUCTION", "EVANGELISM": "EVANGELISM",
        "MISSION": "EVANGELISM", "BENEVOLENCE": "BENEVOLENCE", "WELFARE": "BENEVOLENCE",
        "BANK CHARGE": "BANK_CHARGE", "BANK CHARGES": "BANK_CHARGE", "CHARGES": "BANK_CHARGE",
        "REMITTANCE": "REMITTANCE", "OTHER": "OTHER",
    })
    METHOD_LABELS = {"CASH": "CASH", "BANK": "BANK", "CHEQUE": "CHEQUE", "CHECK": "CHEQUE",
                     "MPESA": "MPESA", "M-PESA": "MPESA", "MOBILE": "MPESA"}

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
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Expenses"
        # Every field the expense form offers, so the two entry paths produce
        # the same record. Before v3.18.0 the upload was missing Supplier,
        # Payee, Expenditure type and Budget item, which meant a spreadsheet
        # silently produced the incomplete rows the form no longer allows.
        head = ["Date", "Fund", "Description", "Amount", "Category", "Method",
                "Claimant", "Supplier", "Payee", "Voucher no", "Expenditure type",
                "Budget item", "M-Pesa charge", "Paid from petty cash"]
        ws.append(head)
        for c in range(1, len(head) + 1):
            ws.cell(1, c).font = Font(bold=True, color="FFFFFF")
            ws.cell(1, c).fill = PatternFill("solid", fgColor="1F5F4F")
        ws.append(["2026-06-06", "LCB", "Pulpit microphone", 4500, "Materials",
                   "Cash", "J. Mwangi", "", "", "V-001", "Recurrent", "", "", ""])
        ws.append(["2026-06-07", "YOUTH", "Bus fare for rally", 2000, "Transport",
                   "M-Pesa", "S. Achieng", "", "", "V-002", "Recurrent", "", 30, "Yes"])
        ref = wb.create_sheet("Lists")
        ref["A1"] = "Funds"; ref["A1"].font = Font(bold=True)
        funds = list(Department.objects.filter(active=True, selectable=True).order_by("name"))
        for i, d in enumerate(funds, start=2):
            ref.cell(i, 1, d.name)
        ref["B1"] = "Category"; ref["B1"].font = Font(bold=True)
        cats = [c.label for c in Expense.Category]
        for i, c in enumerate(cats, start=2):
            ref.cell(i, 2, c)
        ref["C1"] = "Method"; ref["C1"].font = Font(bold=True)
        for i, m in enumerate([mm.label for mm in Expense.Method], start=2):
            ref.cell(i, 3, m)
        # The supplier register, so whoever fills this in picks a name that
        # already exists instead of typing a fourth spelling of it.
        from vendors.models import Vendor
        ref["D1"] = "Supplier"; ref["D1"].font = Font(bold=True)
        suppliers = list(Vendor.objects.exclude(status=Vendor.Status.ARCHIVED)
                         .order_by("name").values_list("name", flat=True))
        for i, name in enumerate(suppliers, start=2):
            ref.cell(i, 4, name)
        ref["E1"] = "Expenditure type"; ref["E1"].font = Font(bold=True)
        etypes = [t.label for t in Expense.ExpenditureType]
        for i, t in enumerate(etypes, start=2):
            ref.cell(i, 5, t)
        nrows = 500
        if funds:
            dv = DataValidation(type="list", formula1=f"=Lists!$A$2:$A${len(funds)+1}", allow_blank=True)
            ws.add_data_validation(dv); dv.add(f"B2:B{nrows}")
        dvc = DataValidation(type="list", formula1=f"=Lists!$B$2:$B${len(cats)+1}", allow_blank=True)
        ws.add_data_validation(dvc); dvc.add(f"E2:E{nrows}")
        dvm = DataValidation(type="list", formula1="=Lists!$C$2:$C$5", allow_blank=True)
        ws.add_data_validation(dvm); dvm.add(f"F2:F{nrows}")
        if suppliers:
            dvs = DataValidation(type="list",
                                 formula1=f"=Lists!$D$2:$D${len(suppliers)+1}",
                                 allow_blank=True)
            ws.add_data_validation(dvs); dvs.add(f"H2:H{nrows}")
        dvt = DataValidation(type="list",
                             formula1=f"=Lists!$E$2:$E${len(etypes)+1}",
                             allow_blank=True)
        ws.add_data_validation(dvt); dvt.add(f"K2:K{nrows}")
        ws.column_dimensions["C"].width = 30
        ws.column_dimensions["B"].width = 18
        ws.column_dimensions["H"].width = 24
        ws.column_dimensions["I"].width = 20
        ws.column_dimensions["L"].width = 20
        info = wb.create_sheet("How to fill this in")
        for i, line in enumerate([
            "Expense import",
            "",
            "One row per expense.",
            "  - Date — YYYY-MM-DD (required).",
            "  - Fund — the fund charged (pick from the list, required).",
            "  - Description — what it was for (required).",
            "  - Amount — required, > 0.",
            "  - Category — Allowance / Transport / Materials / ... (defaults to Other).",
            "  - Method — Cash / Bank / Cheque / M-Pesa (defaults to Cash).",
            "  - Claimant — who incurred or requested it (optional).",
            "  - Supplier — pick from the register on the Lists sheet. Optional, but",
            "    choosing one puts the payment on that supplier's account.",
            "  - Payee — who the money actually goes to, if not the claimant.",
            "  - Voucher no — optional reference.",
            "  - Expenditure type — Recurrent (running cost) or Capital (creates or",
            "    improves an asset). Defaults to Recurrent.",
            "  - Budget item — optional. Matched by name within the fund on the same",
            "    row, so the same item name may be used in different funds.",
            "  - M-Pesa charge — optional. The transaction/withdrawal charge for this",
            "    payment; it's recorded as a separate bank-charge expense on the same",
            "    fund and linked back to this expense.",
            "  - Paid from petty cash — optional Yes/No. If Yes, the expense (and any",
            "    charge) is paid from the petty cash float and reduces it.",
            "",
            "If approval is required, imported expenses arrive as Pending for you to",
            "approve. If it isn't, they are approved automatically.",
        ], start=1):
            info.cell(i, 1, line)
        info.column_dimensions["A"].width = 74
        buf = io.BytesIO(); wb.save(buf)
        resp = HttpResponse(buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="expense_import_template.xlsx"'
        return resp

    def _parse(self, request):
        import openpyxl, datetime as _dt
        from departments.models import Department
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose a spreadsheet to upload.")
            return redirect("expense_import")
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:
            from core.utils import log_exception as _lx; _lx('cashbook/views.py')
            messages.error(request, "Could not read that file — please upload a .xlsx.")
            return redirect("expense_import")
        ws = wb["Expenses"] if "Expenses" in wb.sheetnames else wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            messages.error(request, "The sheet is empty.")
            return redirect("expense_import")
        header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]

        def col(*names):
            for n in names:
                if n in header:
                    return header.index(n)
            return None
        c_date = col("date")
        c_fund = col("fund", "department")
        c_desc = col("description", "details", "expense")
        c_amt = col("amount", "value")
        c_cat = col("category")
        c_method = col("method", "paid by", "payment")
        c_claim = col("claimant", "paid to")
        c_supplier = col("supplier", "vendor")
        c_payee = col("payee")
        c_etype = col("expenditure type", "type")
        c_budget = col("budget item", "budget line", "budget")
        c_vouch = col("voucher no", "voucher", "ref")
        c_charge = col("m-pesa charge", "mpesa charge", "charge", "transaction charge")
        c_petty = col("paid from petty cash", "petty cash", "petty")
        if c_date is None or c_amt is None or c_desc is None:
            messages.error(request, "Need at least Date, Description and Amount columns "
                                    "— please use the template.")
            return redirect("expense_import")

        funds = {d.name.strip().lower(): d for d in Department.objects.all()}
        from vendors.models import Vendor, name_key as _vkey
        # Matched on the register's own normalised key, so "Mwangi Hardware Ltd"
        # in the sheet finds "MWANGI HARDWARE" in the register rather than
        # creating a fourth spelling. Never creates a supplier: a typo in a
        # spreadsheet must not silently add to the register.
        suppliers = {}
        for v in Vendor.objects.exclude(status=Vendor.Status.ARCHIVED):
            suppliers.setdefault(v.name_key, v)
            suppliers.setdefault(v.name.strip().lower(), v)
        etypes = {t.label.upper(): t.value for t in Expense.ExpenditureType}
        etypes.update({t.value: t.value for t in Expense.ExpenditureType})

        def cell(r, idx):
            if idx is None or idx >= len(r) or r[idx] in (None, ""):
                return ""
            return str(r[idx]).strip()

        def pdate(v):
            if isinstance(v, _dt.datetime):
                return v.date().isoformat()
            if isinstance(v, _dt.date):
                return v.isoformat()
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%m/%d/%Y"):
                try:
                    return _dt.datetime.strptime(str(v).strip(), fmt).date().isoformat()
                except (ValueError, TypeError):
                    continue
            return None

        plan = []
        for r in rows[1:]:
            desc = cell(r, c_desc)
            d = pdate(r[c_date]) if c_date < len(r) else None
            try:
                amt = float(r[c_amt]) if c_amt < len(r) and r[c_amt] not in (None, "") else 0.0
            except (TypeError, ValueError):
                amt = 0.0
            if not desc and not d and amt <= 0:
                continue
            fund_raw = cell(r, c_fund)
            fund = funds.get(fund_raw.lower()) if fund_raw else None
            cat = self.CATEGORY_LABELS.get(cell(r, c_cat).upper(), "OTHER")
            method = self.METHOD_LABELS.get(cell(r, c_method).upper(), "CASH")
            try:
                charge = (float(r[c_charge]) if c_charge is not None and c_charge < len(r)
                          and r[c_charge] not in (None, "") else 0.0)
            except (TypeError, ValueError):
                charge = 0.0
            petty_raw = cell(r, c_petty) if c_petty is not None else ""
            petty = str(petty_raw).strip().lower() in ("yes", "y", "true", "1", "x")
            supplier_raw = cell(r, c_supplier) if c_supplier is not None else ""
            supplier = None
            if supplier_raw:
                supplier = (suppliers.get(_vkey(supplier_raw))
                            or suppliers.get(supplier_raw.strip().lower()))
            etype_raw = cell(r, c_etype) if c_etype is not None else ""
            etype = etypes.get(etype_raw.upper(), Expense.ExpenditureType.RECURRENT)
            budget_raw = cell(r, c_budget) if c_budget is not None else ""
            budget = None
            if budget_raw and fund:
                # Scoped to the row's own fund: the same item name may exist in
                # several budgets, and charging spend to another fund's line
                # would corrupt both.
                from .models import BudgetLine
                budget = BudgetLine.objects.filter(
                    name__iexact=budget_raw, budget__department=fund).first()
            plan.append({
                "date": d, "fund_raw": fund_raw,
                "fund_id": fund.id if fund else None,
                "fund_name": fund.name if fund else None,
                "description": desc[:200], "amount": amt,
                "category": cat, "method": method, "charge": round(charge, 2),
                "petty": petty,
                "claimant": cell(r, c_claim)[:120], "voucher": cell(r, c_vouch)[:30],
                "supplier_raw": supplier_raw,
                "supplier_id": supplier.id if supplier else None,
                "supplier_name": supplier.name if supplier else None,
                "payee": (cell(r, c_payee)[:160] if c_payee is not None else ""),
                "expenditure_type": etype,
                "budget_line_id": budget.id if budget else None,
                # An unrecognised supplier is a warning, not a rejection: the
                # expense is still real and the register can be tidied later.
                "warn": ("Supplier not on the register — will be recorded "
                         "without one." if supplier_raw and not supplier else ""),
                "ok": bool(d and desc and amt > 0 and fund),
            })
        if not plan:
            messages.error(request, "No expense rows were found.")
            return redirect("expense_import")
        from core.models import blocked_reasons
        locked = blocked_reasons(
            (_dt.date.fromisoformat(p["date"]) for p in plan if p["date"]),
            check_sabbath=False)
        for p in plan:
            if p["date"] and _dt.date.fromisoformat(p["date"]) in locked:
                p["ok"] = False
                p["warn"] = "Period is locked — unlock it in Controls to import this row."
        request.session["expense_import_plan"] = plan
        from core.models import SiteConfig
        return render(request, self.template_name, {
            "stage": "review", "plan": plan,
            "ready": sum(1 for p in plan if p["ok"]),
            "problems": sum(1 for p in plan if not p["ok"]),
            "total": sum(p["amount"] for p in plan if p["ok"]),
            "auto_approve": not SiteConfig.get().require_expense_approval,
        })

    @db_tx.atomic
    def _apply(self, request):
        # #139: imported petty-cash rows must fit in the float; the whole
        # import is one transaction under the float lock and is rolled back
        # if they don't.
        from .services.expenses import PettyFloatShort
        from .services.locks import petty_float_lock
        try:
            with petty_float_lock():
                return self._apply_locked(request)
        except PettyFloatShort as exc:
            messages.error(request, f"Nothing was imported — {exc}")
            return redirect("expense_import")

    def _apply_locked(self, request):
        from departments.models import Department
        from core.models import SiteConfig
        plan = request.session.get("expense_import_plan")
        if not plan:
            messages.error(request, "Your import session expired — please upload again.")
            return redirect("expense_import")
        auto = not SiteConfig.get().require_expense_approval
        created = skipped = 0
        from .services import petty_guard
        import datetime as _dtp
        before = petty_guard.snapshot(
            _dtp.date.fromisoformat(p["date"]) for p in plan
            if p.get("ok") and p.get("petty") and p.get("date"))
        from core.models import blocked_reasons
        import datetime as _dt0
        locked = blocked_reasons(
            (_dt0.date.fromisoformat(p["date"]) for p in plan if p.get("ok") and p.get("date")),
            check_sabbath=False)
        for p in plan:
            if not p["ok"] or (p.get("date")
                               and _dt0.date.fromisoformat(p["date"]) in locked):
                skipped += 1
                continue
            fund = Department.objects.filter(pk=p["fund_id"]).first()
            if not fund:
                skipped += 1
                continue
            import datetime as _dt
            from .models import BudgetLine
            from .services import expenses as expense_svc
            from vendors.models import Vendor

            d = _dt.date.fromisoformat(p["date"])
            # Through the same function the form and the batch screen use, so
            # an imported expense is indistinguishable from a typed one — and
            # so the status and transaction-charge rules cannot drift between
            # the three entry paths again.
            expense, charge_expense = expense_svc.record(
                date=d, department=fund, description=p["description"],
                amount=p["amount"], user=request.user,
                category=p["category"], method=p["method"],
                claimant=p["claimant"], payee=p.get("payee", ""),
                voucher_no=p["voucher"],
                vendor=(Vendor.objects.filter(pk=p["supplier_id"]).first()
                        if p.get("supplier_id") else None),
                expenditure_type=p.get("expenditure_type") or None,
                budget_line=(BudgetLine.objects.filter(pk=p["budget_line_id"]).first()
                             if p.get("budget_line_id") else None),
                paid_from_petty_cash=bool(p.get("petty")),
                auto_approve=auto, charge=p.get("charge"))
            created += 1
            if charge_expense is not None:
                created += 1
        refusal = petty_guard.overdrawn(before)
        if refusal:
            from .services.expenses import PettyFloatShort
            raise PettyFloatShort(refusal)
        request.session.pop("expense_import_plan", None)
        state = "approved" if auto else "pending approval"
        parts = [f"{created} expense(s) imported ({state})"]
        if skipped:
            parts.append(f"{skipped} row(s) skipped (missing date, fund, description or "
                         "amount, or dated in a locked period)")
        messages.success(request, ", ".join(parts) + ".")
        return redirect("expense_list")


class ExpenseBulkActionView(_ExpenseDecisionGate, TreasurerRequiredMixin, View):
    """Apply one action (approve / reject / pay / delete) to several selected
    expenses at once. Each item is checked against the same guards as the single
    action, and ones that don't qualify are skipped (and counted) rather than
    erroring the whole batch."""
    def post(self, request):
        from .services.locks import petty_float_lock
        with petty_float_lock():
            return self._post(request)

    def _post(self, request):
        import datetime as dt
        from django.shortcuts import redirect
        from core.models import SiteConfig
        ids = request.POST.getlist("ids")
        action = request.POST.get("action")
        if not ids:
            messages.info(request, "No expenses were selected.")
            return redirect("expense_list")
        threshold = SiteConfig.get().dual_approval_threshold or 0
        require_diff = SiteConfig.get().require_different_approver
        from core.models import period_locked
        done = skipped = 0
        S = Expense.Status
        from .services.refunds import locked_refund_refusal
        from loans.services.corrections import expense_decision_refusal
        for exp in Expense.objects.filter(pk__in=ids):
            if expense_decision_refusal(exp, action):
                skipped += 1
                continue
            # paying an approved expense leaves its refunds as they are
            if period_locked(exp.date) or (
                    not (action == "pay" and exp.status == S.APPROVED)
                    and locked_refund_refusal(exp)):
                skipped += 1
                continue
            # "the same guards as the single action" has to include the
            # over-settlement guard, or a batch approval becomes the way round
            # it: tick fifty claims and a second full payment on an already
            # discharged bill sails through with them.
            if action in ("approve", "pay") and (_refuses_as_overpayment(exp)
                                                 or _petty_approval_refusal(exp)):
                skipped += 1
                continue
            if action == "approve" and exp.status == S.PENDING:
                if require_diff and exp.recorded_by_id == request.user.id:
                    skipped += 1
                    continue
                exp.status = S.APPROVED
                exp.approved_by = request.user
                exp.save()
                _refresh_paid_obligation(exp)
                done += 1
            elif action == "reject" and exp.status in (S.PENDING, S.APPROVED):
                exp.status = S.REJECTED
                exp.rejected_by = request.user
                exp.save()
                _refresh_paid_obligation(exp)
                done += 1
            elif action == "pay" and exp.status == S.APPROVED:
                needs_two = threshold and exp.amount >= threshold
                if needs_two and not (exp.approved_by_id and exp.second_approved_by_id):
                    skipped += 1
                    continue
                exp.status = S.PAID
                exp.paid_date = dt.date.today()
                exp.save()
                _refresh_paid_obligation(exp)
                done += 1
            elif action == "delete" and exp.status == S.PENDING:
                obligation = _paid_obligation(exp)
                exp.delete()
                if obligation is not None:
                    # The debt outlives the payment row. Deleting the instalment
                    # puts the money back on the bill, and the cache has to say
                    # so or the bill reads as settled by a payment that no
                    # longer exists.
                    from .services import obligations as obligation_svc
                    obligation_svc.refresh_settlement(obligation)
                done += 1
            else:
                skipped += 1
        verb = {"approve": "approved", "reject": "rejected", "pay": "marked paid",
                "delete": "deleted"}.get(action, "updated")
        msg = f"{done} expense(s) {verb}."
        if skipped:
            msg += f" {skipped} skipped (locked period or not eligible)."
        (messages.success if done else messages.info)(request, msg)
        return redirect("expense_list")


def _post_decimal(request, name):
    """A POST field as a Decimal, or None if blank/invalid. Shared by both of
    FundBudgetView's independent goal-editing forms."""
    from decimal import Decimal, InvalidOperation
    try:
        v = request.POST.get(name, "").strip()
        return Decimal(v) if v else None
    except InvalidOperation:
        return None


class FundBudgetView(LoginRequiredMixin, View):
    """Budget & goals for a fund (e.g. Camp Meeting): per-category budget vs actual
    spend for a year, plus the contribution goal (Department.target) and the
    yearly goal (Department.annual_budget) tracked against what's been collected.

    Viewing (GET) is available to treasurers/assistants for any fund, and to a
    leader for a fund they lead once granted the view_fund_budget right — see
    core.roles.can_view_fund_budget. Editing (POST) always stays
    treasurer/assistant only, regardless of that right."""
    template_name = "cashbook/fund_budget.html"

    def _ctx(self, request, dept):
        import datetime as dt
        from decimal import Decimal
        from django.db.models import Sum
        from giving.models import Transaction
        from .models import BudgetLine, Expense
        year = int(request.GET.get("year") or dt.date.today().year)

        # budget-vs-actual per item comes from the one shared definition, so
        # the figures here and the ones the expense form's Budget item picker
        # shows are the same arithmetic on the same rows
        from .services.budget_items import budget_item_rows, untagged_spend
        untagged = untagged_spend(dept, year)
        rows, tot_budget, tot_actual = [], Decimal(0), Decimal(0)
        for r in budget_item_rows(dept, year):
            b = r["line"]
            tot_budget += r["budget"]; tot_actual += r["spent"]
            rows.append({"id": b.id, "name": b.name,
                         "category": b.get_category_display() if b.category else "",
                         "budget": r["budget"], "actual": r["spent"],
                         "variance": r["remaining"],
                         "pct": r["pct"],
                         "note": b.note})

        # --- collections aggregated across this fund AND its sub-accounts ---
        def _fund_ids(d):
            ids = [d.id]
            for sub in d.subgroups.all():
                ids.extend(_fund_ids(sub))
            return ids

        def _collected(fund, year_):
            if fund is None:
                return Decimal(0)
            return (Transaction.objects.filter(
                department_id__in=_fund_ids(fund),
                direction=Transaction.Direction.CREDIT, confirmed=True,
                is_reversal=False, is_reversed=False, excluded_from_income=False,
                date__year=year_).aggregate(t=Sum("amount"))["t"] or Decimal(0))

        # Camp Meeting EXPENSE goal: collected across the expense fund + subgroups
        expense_collected = _collected(dept, year)

        def _goal(g, collected):
            g = g or Decimal(0)
            return {"goal": g, "collected": collected,
                    "pct": int(min(collected / g * 100, 100)) if g else 0,
                    "short": max(g - collected, Decimal(0)),
                    "variance": collected - g}

        # Group Contribution goal: one goal set on the parent, progress from each
        # sub-account's own collection (shown per group, plus the aggregate)
        group_rows = []
        for sub in dept.subgroups.all():
            c = _collected(sub, year)
            g = sub.contribution_goal or Decimal(0)
            group_rows.append({"name": sub.name, "id": sub.id, "collected": c,
                "goal": g, "pct": int(min(c / g * 100, 100)) if g else 0,
                "short": max(g - c, Decimal(0))})
        group_rows.sort(key=lambda r: r["collected"], reverse=True)
        contribution_collected = sum((r["collected"] for r in group_rows), Decimal(0))
        contribution_target = sum((r["goal"] for r in group_rows), Decimal(0))

        # Camp Meeting OFFERING goal: a church-wide Trust-fund target, now
        # configured in Settings → Goals rather than on this fund — shown here
        # read-only for context, never editable/saved from this page.
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        offering = cfg.camp_offering_fund if dept.goal_type == "CAMP_EXPENSE" else None
        offering_collected = _collected(offering, year)

        # loan financing block (only shown when the fund has loans): loans
        # raise the fund's available cash but never its income, so they are
        # presented as their own line alongside contributions and expenses
        from loans.services.loans import fund_loan_summary
        loan_summary = fund_loan_summary(dept)

        return {
            "dept": dept, "year": year,
            "loan_summary": loan_summary,
            "years": range(dt.date.today().year + 1, dt.date.today().year - 4, -1),
            "rows": rows, "tot_budget": tot_budget, "tot_actual": tot_actual,
            "tot_variance": tot_budget - tot_actual, "untagged": untagged,
            "expense_goal": _goal(dept.year_goal, expense_collected),
            "contribution_goal": _goal(contribution_target, contribution_collected),
            "group_rows": group_rows,
            "offering": offering,
            "offering_goal": _goal(cfg.camp_offering_goal if dept.goal_type == "CAMP_EXPENSE"
                                   else None, offering_collected),
            "categories": Expense.Category.choices,
            "is_camp_expense": dept.goal_type == "CAMP_EXPENSE",
            "goal_type": dept.goal_type,
            "all_funds": Department.objects.filter(active=True, is_trust=True)
                         .exclude(pk=dept.pk).order_by("name"),
        }

    def get(self, request, pk):
        from departments.models import Department
        from core import roles
        dept = get_object_or_404(Department, pk=pk)
        if not roles.can_view_fund_budget(request.user, dept):
            if roles.is_leader(request.user):
                messages.error(request, "You don't lead that fund, or don't "
                               "have the budget-viewing right for it.")
                return redirect("leader_dashboard")
            messages.error(request, "This page is restricted to Treasurers.")
            return redirect("dashboard")
        return render(request, self.template_name, self._ctx(request, dept))

    def post(self, request, pk):
        import datetime as dt
        from decimal import Decimal, InvalidOperation
        from departments.models import Department
        from core import roles
        from .models import BudgetLine
        dept = get_object_or_404(Department, pk=pk)
        # editing/saving is always treasurer/assistant only, regardless of the
        # view_fund_budget right a leader might hold for this fund
        if not (roles.is_treasurer(request.user) or roles.is_assistant(request.user)):
            messages.error(request, "This page is restricted to Treasurers.")
            if roles.is_leader(request.user):
                return redirect("leader_dashboard")
            return redirect("dashboard")
        year = int(request.POST.get("year") or dt.date.today().year)
        # update the fund's goals — two independent forms/buttons on the page
        # (expense goal, and per-group contribution goals) must not clobber
        # each other: submitting one used to blank the other's fields because
        # both posted to the same "save_goals" flag and the shared handler
        # unconditionally rewrote every field regardless of which form was
        # actually submitted.
        if "save_expense_goal" in request.POST:
            dept.year_goal = _post_decimal(request, "expense_goal")          # Camp Meeting Expense goal
            gt = request.POST.get("goal_type") or "NONE"
            dept.goal_type = gt if gt in ("NONE", "CAMP_EXPENSE") else "NONE"
            # The Camp Meeting OFFERING goal (a church-wide Trust-fund target) is
            # configured in Settings → Goals, not here — this page only tracks
            # this fund's own expense goal and its subgroups' contribution goals.
            dept.offering_goal = None
            dept.offering_fund = None
            dept.save(update_fields=["year_goal", "offering_goal",
                                     "offering_fund", "goal_type"])
            messages.success(request, "Goals updated.")
            return redirect(f"{request.path}?year={year}")
        if "save_group_goals" in request.POST:
            # each development group has its own contribution goal — this form
            # only ever touches subgroup rows, never the fund's own year_goal
            for sub in dept.subgroups.all():
                val = _post_decimal(request, f"group_goal_{sub.id}")
                if sub.contribution_goal != val:
                    sub.contribution_goal = val
                    sub.save(update_fields=["contribution_goal"])
            messages.success(request, "Group goals updated.")
            return redirect(f"{request.path}?year={year}")
        # add / update a named budget item
        name = (request.POST.get("name") or "").strip()
        try:
            amount = Decimal(request.POST.get("amount") or "0")
        except InvalidOperation:
            amount = Decimal(0)
        if name:
            BudgetLine.objects.update_or_create(
                department=dept, year=year, name=name,
                defaults={"amount": amount, "category": request.POST.get("category", ""),
                          "note": request.POST.get("note", "")[:120]})
            messages.success(request, "Budget item saved.")
        return redirect(f"{request.path}?year={year}")


class GroupGoalsPngView(LoginRequiredMixin, View):
    """Server-rendered PNG of a fund's Group Contribution Goals — a proper
    per-group progress bar chart, generated with Pillow so it looks identical
    everywhere and needs no client-side rendering (canvas/screenshot). PNG
    rather than JPEG: this is a table of sharp text and flat fills, and PNG's
    lossless compression keeps it crisp instead of JPEG-blurred.

    Permission (v2.44 fix): must match FundBudgetView's own
    can_view_fund_budget check exactly, not a narrower Treasurer-only check —
    this page is embedded/linked FROM the budget page, so anyone who can see
    that page (assistants, and leaders granted view_fund_budget for their own
    fund) must also be able to load the image on it, or the img tag simply
    shows broken/blank for them with no obvious reason why."""
    def get(self, request, pk):
        from departments.models import Department
        from core.models import SiteConfig
        from core import roles
        from django.http import HttpResponse
        from .services.goal_chart import build_group_goals_png
        dept = get_object_or_404(Department, pk=pk)
        if not roles.can_view_fund_budget(request.user, dept):
            return HttpResponse(status=403)
        ctx = FundBudgetView()._ctx(request, dept)
        data = build_group_goals_png(
            dept_name=dept.name, year=ctx["year"], group_rows=ctx["group_rows"],
            contribution_goal=ctx["contribution_goal"],
            church_name=SiteConfig.get().church_name or "")
        resp = HttpResponse(data, content_type="image/png")
        fname = f"group-contribution-goals-{dept.slug or dept.id}-{ctx['year']}.png"
        resp["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp


class BudgetItemsPngView(LoginRequiredMixin, View):
    """Server-rendered PNG of a fund's 'Budget vs actual by item' table,
    generated with Pillow — same approach as GroupGoalsPngView, so it looks
    identical wherever it's downloaded, matching the on-screen table exactly
    (Budget item / Budget / Actual / Variance / Used), including the totals
    row.

    Permission: see GroupGoalsPngView's docstring — same fix, same reason."""
    def get(self, request, pk):
        from departments.models import Department
        from core.models import SiteConfig
        from core import roles
        from django.http import HttpResponse
        from .services.goal_chart import build_budget_items_png
        dept = get_object_or_404(Department, pk=pk)
        if not roles.can_view_fund_budget(request.user, dept):
            return HttpResponse(status=403)
        ctx = FundBudgetView()._ctx(request, dept)
        data = build_budget_items_png(
            dept_name=dept.name, year=ctx["year"], rows=ctx["rows"],
            tot_budget=ctx["tot_budget"], tot_actual=ctx["tot_actual"],
            tot_variance=ctx["tot_variance"],
            church_name=SiteConfig.get().church_name or "")
        resp = HttpResponse(data, content_type="image/png")
        fname = f"budget-vs-actual-{dept.slug or dept.id}-{ctx['year']}.png"
        resp["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp


class BudgetItemsJSONView(DataEntryRequiredMixin, View):
    """Budget items for a fund + year, for the expense form's 'Budget item'
    picker. Returns [] for funds that have no budget set.

    Carries `spent` and `remaining` as well as the budgeted amount: the point
    of choosing an item at entry is to charge spend against it, and the figure
    that governs whether there is room for this expense is what is LEFT, not
    what was budgeted at the start of the year. Same definition the fund's
    Budget & goals page reports (cashbook.services.budget_items)."""
    right = "record_expenses"
    def get(self, request):
        import datetime as dt
        from django.http import JsonResponse
        from .services.budget_items import budget_item_rows
        try:
            dept_id = int(request.GET.get("dept") or 0)
        except ValueError:
            dept_id = 0
        year = request.GET.get("year")
        try:
            year = int(year) if year else dt.date.today().year
        except ValueError:
            year = dt.date.today().year
        return JsonResponse({"year": year, "items": [
            {"id": r["line"].id, "name": r["line"].name,
             "category": r["line"].category,
             "amount": float(r["budget"]), "spent": float(r["spent"]),
             "remaining": float(r["remaining"])}
            for r in budget_item_rows(dept_id, year)]})


# --- Payables / accruals / prepayments: edit, delete, settle-against-expense ---

class _ObligationEditView(DataEntryRequiredMixin, View):
    """Edit a payable/accrual/prepayment. Settled items are read-only (safe)."""
    right = "record_expenses"
    model = None
    form_class = None
    title = ""
    template_name = "cashbook/obligation_edit.html"

    def _get(self, pk):
        return get_object_or_404(self.model, pk=pk)

    def get(self, request, pk):
        obj = self._get(pk)
        if getattr(obj, "settled", False):
            messages.error(request, "This item is settled and can no longer be edited.")
            return redirect("accruals")
        fields = self.form_class().fields
        initial = {f: getattr(obj, f) for f in fields if hasattr(obj, f)}
        return render(request, self.template_name,
                      {"form": self.form_class(initial=initial), "title": self.title, "obj": obj})

    def post(self, request, pk):
        obj = self._get(pk)
        if getattr(obj, "settled", False):
            messages.error(request, "This item is settled and can no longer be edited.")
            return redirect("accruals")
        form = self.form_class(request.POST)
        if form.is_valid():
            if _block_if_locked(request, form.cleaned_data.get("date", dt.date.today())):
                return redirect("accruals")
            for f, v in form.cleaned_data.items():
                if hasattr(obj, f):
                    setattr(obj, f, v)
            obj.save()
            messages.success(request, "Saved.")
            return redirect("accruals")
        return render(request, self.template_name,
                      {"form": form, "title": self.title, "obj": obj})


class PayableEdit(_ObligationEditView):
    model = Payable; form_class = PayableForm; title = "Edit payable"

class AccrualEdit(_ObligationEditView):
    model = Accrual; form_class = AccrualForm; title = "Edit accrual"

class PrepaymentEdit(_ObligationEditView):
    model = Prepayment; form_class = PrepaymentForm; title = "Edit prepayment"


class _ObligationDeleteView(DataEntryRequiredMixin, View):
    right = "record_expenses"
    model = None
    label = "item"
    def post(self, request, pk):
        obj = get_object_or_404(self.model, pk=pk)
        if getattr(obj, "settled", False):
            messages.error(request, f"A settled {self.label} can't be deleted. "
                                    f"Reverse the settlement first if it was a mistake.")
        else:
            obj.delete()
            messages.success(request, f"{self.label.capitalize()} deleted.")
        return redirect("accruals")


class PayableDelete(_ObligationDeleteView):
    model = Payable; label = "payable"

class AccrualDelete(_ObligationDeleteView):
    model = Accrual; label = "accrual"

class PrepaymentDelete(_ObligationDeleteView):
    model = Prepayment; label = "prepayment"


class SettleAgainstExpenseView(DataEntryRequiredMixin, View):
    """Settle a payable/accrual by linking an expense that was already entered
    (e.g. the treasurer keyed the payment as an expense by mistake), instead of
    creating a second one. Lists unlinked expenses on the same fund to choose from."""
    right = "record_expenses"
    template_name = "cashbook/settle_existing.html"

    def _obj(self, kind, pk):
        model = {"payable": Payable, "accrual": Accrual}.get(kind)
        return model.objects.filter(pk=pk).first() if model else None

    def get(self, request, kind, pk):
        obj = self._obj(kind, pk)
        # `is_settled` — owes nothing — rather than the cached flag. The flag
        # answers a slightly different question (has an approved payment
        # cleared it) and the two disagreeing about the same row is what let a
        # discharged bill be paid a second time.
        if not obj or obj.is_settled:
            messages.error(request, "That item can't be settled.")
            return redirect("accruals")
        cands = (Expense.objects.filter(department=obj.department,
                    payable__isnull=True, accrual__isnull=True)
                 .exclude(category=Expense.Category.BANK_CHARGE)
                 .order_by("-date")[:100])
        return render(request, self.template_name,
                      {"obj": obj, "kind": kind, "candidates": cands})

    def post(self, request, kind, pk):
        obj = self._obj(kind, pk)
        if not obj or obj.is_settled:
            messages.error(request, "That item can't be settled.")
            return redirect("accruals")
        exp = get_object_or_404(Expense, pk=request.POST.get("expense"))
        if kind in ("payable", "accrual"):
            # An expense picked off this list is usually already approved or
            # paid, so linking it makes it count at once — the same moment an
            # approval does, and judged by the same rule.
            if exp.status in obj.COUNTED_STATUSES:
                refusal = _oversettlement_refusal(obj, exp.amount)
                if refusal:
                    messages.error(request, refusal)
                    return redirect("accruals")
            from .services import obligations as obligation_svc
            field = "accrual" if kind == "accrual" else "payable"
            setattr(exp, field, obj)
            exp.save(update_fields=[field])
            obligation_svc.refresh_settlement(obj)
            obj.refresh_from_db()
            if obj.settled:
                messages.success(
                    request, f"{kind.title()} settled against the existing expense "
                             f"“{exp.description}”.")
            else:
                messages.success(
                    request, f"“{exp.description}” linked as a part payment. "
                             f"{obj.balance:,.2f} still owing.")
            return redirect("accruals")
        obj.settled = True
        obj.settled_on = exp.date
        obj.settled_expense = exp
        obj.save()
        messages.success(request, f"{kind.title()} settled against the existing expense "
                                  f"“{exp.description}”.")
        return redirect("accruals")


# (unpresented_cheques_total, unpresented_payments_qs are re-exported from the
# top of this file.)


def payable_expenses_for_register(limit=300, only_id=None):
    """Approved (or already-paid) expenses a payment instrument can still be
    raised for: not yet tied to a bank debit, not a bank charge, and not
    already covered by a live payment. Feeds the register's expense picker,
    which replaced typing raw database ids."""
    from django.db.models import Exists, OuterRef
    from .models import PaymentInstrument
    live = PaymentInstrument.objects.exclude(
        status__in=PaymentInstrument.TERMINAL_STATES)
    covering = PaymentInstrument.extra_expenses.through.objects.filter(
        expense_id=OuterRef("pk"),
        paymentinstrument__in=live)
    qs = Expense.objects.all()
    if only_id is not None:
        qs = qs.filter(pk=only_id)
    qs = (qs
            .filter(status__in=[Expense.Status.APPROVED, Expense.Status.PAID],
                    bank_transaction__isnull=True)
            .exclude(category=Expense.Category.BANK_CHARGE)
            .exclude(Exists(live.filter(expense_id=OuterRef("pk"))))
            .exclude(Exists(covering))
            .select_related("department")
            .order_by("-date", "-id"))
    return qs[:limit] if limit else qs


def _register_redirect(request):
    """Back to the register as the person left it — same filters, same page.
    Only a query string is ever taken from the form, re-encoded through a
    QueryDict, so it cannot carry a host or path elsewhere."""
    from django.http import QueryDict
    from django.urls import reverse
    raw = (request.POST.get("return_qs") or "")[:1000]
    qd = QueryDict(raw, mutable=True)
    for key in ("export", "for_kind", "for_id"):
        qd.pop(key, None)
    url = reverse("payment_register")
    return redirect(f"{url}?{qd.urlencode()}" if qd else url)


from .models import default_bank_account  # noqa: E402


class ChequeRegisterView(PaymentViewMixin, View):
    """Payment register — cheques today, extensible to EFT/RTGS/M-Pesa. Lists
    payment instruments, filterable by method and status, and drives the full
    lifecycle (draft -> approved -> issued -> cleared, plus void/stop)."""
    template_name = "cashbook/payment_register.html"

    # Cheques in Kenya go stale six months after their date; an older
    # outstanding cheque will be refused by the bank and should be expired
    # (or re-issued) rather than left inflating unpresented cheques.
    STALE_DAYS = 180

    TABS = (("_awaiting", "Awaiting approval"), ("_ready", "Ready to issue"),
            ("_outstanding", "Outstanding"), ("_cleared_month", "Cleared this month"))

    @staticmethod
    def _status_filter(qs, status, today):
        from .models import PaymentInstrument
        if status == "_outstanding":
            return qs.filter(status__in=PaymentInstrument.OUTSTANDING_STATES)
        if status == "_awaiting":
            return qs.filter(status=PaymentInstrument.Status.DRAFT)
        if status == "_ready":
            return qs.filter(status__in=[PaymentInstrument.Status.APPROVED,
                                         PaymentInstrument.Status.PREPARED])
        if status == "_cleared_month":
            return qs.filter(status=PaymentInstrument.Status.CLEARED,
                             date_cleared__gte=today.replace(day=1),
                             date_cleared__lte=today)
        if status == "_stale":
            import datetime as _d
            return qs.filter(status__in=PaymentInstrument.OUTSTANDING_STATES,
                             date_issued__lt=today - _d.timedelta(
                                 days=ChequeRegisterView.STALE_DAYS))
        if status:
            return qs.filter(status=status)
        return qs

    def _scoped(self, request, qs):
        """Department leaders only see instruments on funds they lead."""
        from core import roles
        from .models import PaymentInstrument
        if roles.can_view_payments(request.user):
            return qs
        from leaders.permissions import allowed_departments
        ids = list(allowed_departments(request.user).values_list("id", flat=True))
        from django.db.models import Q
        return qs.filter(Q(expense__department_id__in=ids)
                         | Q(extra_expenses__department_id__in=ids)).distinct()

    def get(self, request):
        import datetime as dtt
        from decimal import Decimal
        from django.core.paginator import Paginator
        from django.db.models import Count, Q, Sum
        from core import roles
        from .models import PaymentInstrument
        g = request.GET
        status = g.get("status", "")
        method = g.get("method", "")
        q = (g.get("q") or "").strip()
        qs = (PaymentInstrument.objects.select_related(
            "expense__department", "remittance_batch", "refund", "transfer",
            "bank_account", "recorded_by", "approved_by", "bank_transaction")
            # each row shows its history, the vouchers it covers and their
            # funds — fetched once for the page, not once per row
            .prefetch_related("events__user", "extra_expenses__department"))
        qs = self._scoped(request, qs)
        today = dtt.date.today()
        qs = self._status_filter(qs, status, today)
        if method:
            qs = qs.filter(method=method)
        if g.get("source_kind"):
            qs = qs.filter(source_kind=g["source_kind"])
        if (g.get("bank") or "").isdigit():
            qs = qs.filter(bank_account_id=g["bank"])
        # deep links from the expense and remittance pages land on just the
        # payments behind that record, not the whole register
        if (g.get("expense") or "").isdigit():
            qs = qs.filter(Q(expense_id=g["expense"])
                           | Q(extra_expenses__id=g["expense"])).distinct()
        if (g.get("remittance") or "").isdigit():
            qs = qs.filter(remittance_batch_id=g["remittance"])
        if (g.get("fund") or "").isdigit():
            qs = qs.filter(Q(expense__department_id=g["fund"])
                           | Q(extra_expenses__department_id=g["fund"])).distinct()
        for key, lookup in (("start", "date_issued__gte"),
                            ("end", "date_issued__lte")):
            if g.get(key):
                try:
                    qs = qs.filter(**{lookup: dtt.date.fromisoformat(g[key])})
                except ValueError:
                    pass
        if q:
            amount_q = Q()
            try:
                from decimal import Decimal as _D
                amount_q = Q(amount=_D(q.replace(",", "")))
            except Exception:  # noqa: BLE001
                pass
            qs = qs.filter(
                Q(instrument_number__icontains=q) | Q(payee__icontains=q)
                | Q(note__icontains=q) | Q(expense__voucher_no__icontains=q)
                | Q(expense__description__icontains=q)
                | Q(bank_transaction__core_ref__icontains=q) | amount_q).distinct()
        sort = g.get("sort") or "-date_issued"
        allowed_sorts = {"date_issued", "-date_issued", "amount", "-amount",
                         "date_cleared", "-date_cleared", "payee", "-payee",
                         "status", "-status", "instrument_number"}
        if sort in allowed_sorts:
            qs = qs.order_by(sort, "-id")

        export = g.get("export")
        if export in ("csv", "xlsx"):
            return self._export_register(request, qs)

        # ---- dashboard metrics (Part 10) ----
        today = dtt.date.today()
        base = PaymentInstrument.objects.all()
        base = self._scoped(request, base)
        outq = base.filter(status__in=PaymentInstrument.OUTSTANDING_STATES)
        by_method = {r["method"]: r for r in outq.values("method").annotate(
            n=Count("id"), t=Sum("amount"))}
        cleared_pairs = list(base.filter(
            status=PaymentInstrument.Status.CLEARED,
            date_issued__isnull=False, date_cleared__isnull=False)
            .values_list("date_issued", "date_cleared")[:2000])
        avg_days = (sum((c - i).days for i, c in cleared_pairs)
                    / len(cleared_pairs)) if cleared_pairs else None
        oldest = outq.filter(date_issued__isnull=False)                      .order_by("date_issued").first()
        stats = {
            "out_cheques": by_method.get("CHEQUE", {}),
            "out_eft": by_method.get("EFT", {}),
            "out_rtgs": by_method.get("RTGS", {}),
            "awaiting_n": outq.count(),
            "awaiting_t": outq.aggregate(t=Sum("amount"))["t"] or Decimal(0),
            "cleared_today": base.filter(date_cleared=today).count(),
            "cancelled_n": base.filter(
                status__in=PaymentInstrument.TERMINAL_STATES).count(),
            "avg_days": round(avg_days, 1) if avg_days is not None else None,
            "oldest": oldest,
        }

        # what the filters on screen add up to — the stats cards above are
        # register-wide, this is the answer to "how much is in this list?"
        flt = qs.order_by().values("pk").distinct()
        list_totals = PaymentInstrument.objects.filter(pk__in=flt).aggregate(
            n=Count("id"), t=Sum("amount"))
        # the work waiting at each step, as tabs over the list
        tabs = []
        for key, label in self.TABS:
            tabs.append({"key": key, "label": label,
                         "n": self._status_filter(base, key, today).count()})
        page = Paginator(qs, 40).get_page(g.get("page"))
        for c in page.object_list:
            c.days_out = ((today - c.date_issued).days
                          if c.is_outstanding and c.date_issued else None)
        from departments.models import Department
        from statements.models import BankAccount
        ctx = {
            "cheques": page.object_list, "page_obj": page,
            "list_totals": list_totals, "tabs": tabs,
            "stale_days": self.STALE_DAYS,
            "is_paginated": page.has_other_pages(),
            "status": status, "method": method, "q": q, "f": g,
            "sort": sort, "stats": stats,
            "sort_options": [("-date_issued", "Newest issued first"),
                             ("date_issued", "Oldest issued first"),
                             ("-amount", "Largest amount"), ("amount", "Smallest amount"),
                             ("-date_cleared", "Recently cleared"),
                             ("payee", "Payee A–Z"), ("status", "Status"),
                             ("instrument_number", "Instrument no.")],
            "statuses": PaymentInstrument.Status.choices,
            "methods": PaymentInstrument.Method.choices,
            "source_kinds": PaymentInstrument.SourceKind.choices,
            "funds": Department.objects.filter(active=True).order_by("name"),
            "banks": BankAccount.objects.filter(active=True),
            "default_bank": default_bank_account(),
            "can_enter_data": roles.can_manage_payments(request.user),
            # carried on every action form so the page comes back as it was
            "return_qs": g.urlencode(),
            "filtered_expense": (Expense.objects.filter(pk=g["expense"]).first()
                                 if (g.get("expense") or "").isdigit() else None),
            "can_approve": roles.can_approve_payments(request.user),
            "can_clear": roles.can_clear_payments(request.user),
            "can_void": roles.can_void_payments(request.user),
            "is_treasurer": roles.is_treasurer(request.user)
                            or getattr(request.user, "is_superuser", False),
        }
        # deep-link prefill: e.g. from an expense's "Issue a payment" link
        for_kind = request.GET.get("for_kind", "")
        for_id = request.GET.get("for_id", "")
        if for_kind == "EXPENSE" and for_id.isdigit():
            exp = Expense.objects.filter(pk=for_id).first()
            if exp:
                ctx["prefill_kind"] = "EXPENSE"
                ctx["prefill_id"] = exp.id
                ctx["prefill_amount"] = exp.amount
                ctx["prefill_payee"] = (exp.payee or exp.claimant
                                        or exp.department.name)
        elif for_kind == "PETTY_CASH":
            ctx["prefill_kind"] = "PETTY_CASH"
            ctx["prefill_payee"] = "Petty cash"
        elif for_kind in ("TRANSFER", "REFUND", "REMITTANCE") and for_id.isdigit():
            from .models import FundTransfer, ExpenseRefund, RemittanceBatch
            model = {"TRANSFER": FundTransfer, "REFUND": ExpenseRefund,
                     "REMITTANCE": RemittanceBatch}[for_kind]
            src = model.objects.filter(pk=for_id).first()
            if src:
                ctx["prefill_kind"] = for_kind
                ctx["prefill_id"] = src.pk
                ctx["prefill_amount"] = getattr(src, "amount", None) or getattr(
                    src, "total_amount", None)
                ctx["prefill_payee"] = ("Conference remittance" if for_kind == "REMITTANCE"
                                        else str(src)[:160])
        elif for_kind == "SUPPLIER":
            ctx["prefill_kind"] = "SUPPLIER"
            ctx["prefill_payee"] = (request.GET.get("payee") or "")[:160]
        if ctx["can_enter_data"] and g.get("import"):
            ctx["import_rows"] = self.import_candidates()
            ctx["show_import"] = True
        if ctx["can_enter_data"]:
            payable = list(payable_expenses_for_register())
            # a deep-linked expense older than the picker's window is still
            # offered, ticked, rather than silently dropped
            pid = ctx.get("prefill_id")
            if pid and not any(e.id == pid for e in payable):
                extra = payable_expenses_for_register(limit=None, only_id=pid)
                payable = list(extra) + payable
            ctx["payable_expenses"] = payable
        return render(request, self.template_name, ctx)

    def _export_register(self, request, qs):
        from reports.exports import csv_response, xlsx_response
        from core.models import SiteConfig
        header = ["Instrument no", "Type", "Source type", "Source ref", "Payee",
                  "Fund(s)", "Bank account", "Amount", "Issue date",
                  "Cleared date", "Status", "Outstanding?", "Days to clear",
                  "Created by", "Approved by", "Bank ref"]
        rows = []
        for p in qs[:5000]:
            src = p.source
            rows.append([
                p.instrument_number or f"#{p.pk}", p.get_method_display(),
                p.get_source_kind_display(),
                (p.expense.voucher_no or f"EXP-{p.expense_id}") if p.expense_id
                else (str(src) if src else ""),
                p.payee, p.fund_names,
                str(p.bank_account) if p.bank_account_id else "",
                float(p.amount),
                p.date_issued.isoformat() if p.date_issued else "",
                p.date_cleared.isoformat() if p.date_cleared else "",
                p.get_status_display(),
                "Yes" if p.is_outstanding else "",
                p.clearance_days if p.clearance_days is not None else "",
                getattr(p.recorded_by, "username", ""),
                getattr(p.approved_by, "username", ""),
                p.bank_transaction.core_ref if p.bank_transaction_id else ""])
        fn = "payment_register"
        if request.GET.get("export") == "xlsx":
            return xlsx_response(fn + ".xlsx", header, rows,
                                 title="Payment Register",
                                 church=SiteConfig.get().church_name)
        return csv_response(fn + ".csv", header, rows)

    def post(self, request):
        from decimal import Decimal, InvalidOperation
        import datetime as dt
        from django.core.exceptions import ValidationError
        from core import roles
        from core.models import SiteConfig
        from .models import (PaymentInstrument, Expense, RemittanceBatch,
                             ExpenseRefund, FundTransfer)
        from .services.payments import (apply_event, reissue,
                                        register_move_refusal)
        action = request.POST.get("action")
        back = lambda: _register_redirect(request)  # noqa: E731
        treas = roles.is_treasurer(request.user) or getattr(request.user, "is_superuser", False)
        # granular gates per action (Part 13); everything else needs manage
        _need = {"add": roles.can_manage_payments,
                 "prepare": roles.can_manage_payments,
                 "issue": roles.can_manage_payments,
                 "present": roles.can_manage_payments,
                 "approve": roles.can_approve_payments,
                 "clear": roles.can_clear_payments,
                 "void": roles.can_void_payments,
                 "cancel": roles.can_void_payments,
                 "reject": roles.can_void_payments,
                 "reverse": roles.can_void_payments,
                 "expire": roles.can_void_payments,
                 "stop": roles.can_void_payments,
                 "reissue": roles.can_void_payments,
                 "delete": roles.can_void_payments,
                 "edit": roles.can_manage_payments,
                 "bulk_approve": roles.can_approve_payments,
                 "bulk_clear": roles.can_clear_payments,
                 "sync": roles.can_manage_payments}
        gate = _need.get(action, roles.can_manage_payments)
        if not gate(request.user):
            messages.error(request, "You do not have the right for that payment action.")
            return back()

        if action == "add":
            try:
                amount = Decimal(request.POST.get("amount") or "0")
            except InvalidOperation:
                amount = Decimal(0)
            try:
                issued = dt.date.fromisoformat(request.POST.get("date_issued"))
            except (TypeError, ValueError):
                issued = None
            kind = request.POST.get("source_kind") or "EXPENSE"
            src_id = (request.POST.get("source_id") or "").strip()
            bank = None
            if (request.POST.get("bank_account") or "").isdigit():
                from statements.models import BankAccount
                bank = BankAccount.objects.filter(pk=request.POST["bank_account"]).first()
            try:
                value_date = dt.date.fromisoformat(request.POST.get("date_payment") or "")
            except ValueError:
                value_date = None
            inst = PaymentInstrument(
                date_payment=value_date,
                method=request.POST.get("method") or "CHEQUE",
                instrument_number=(request.POST.get("instrument_number") or "").strip()[:40],
                payee=(request.POST.get("payee") or "")[:160],
                amount=amount, date_issued=issued, source_kind=kind,
                bank_account=bank,
                signatory_1=(request.POST.get("signatory_1") or "")[:120],
                signatory_2=(request.POST.get("signatory_2") or "")[:120],
                note=(request.POST.get("note") or "")[:200],
                recorded_by=request.user, status="DRAFT")
            # attach the referenced source. For EXPENSE, a comma-separated
            # id list makes one instrument settle several vouchers (one EFT
            # covering multiple expenses); the total must match exactly.
            extra_expenses = []
            if kind == "EXPENSE" and src_id:
                ids = [i.strip() for i in src_id.split(",") if i.strip().isdigit()]
                # preserve the order the ids were given in — the first is the
                # primary expense, the rest become extra_expenses
                by_id = Expense.objects.in_bulk([int(i) for i in ids])
                exps = [by_id[int(i)] for i in dict.fromkeys(ids) if int(i) in by_id]
                refusal = self._expense_refusal(exps)
                if refusal:
                    messages.error(request, refusal)
                    return back()
                if exps:
                    inst.expense = exps[0]
                    extra_expenses = exps[1:]
                if len(exps) > 1:
                    total = sum((e.amount for e in exps), Decimal(0))
                    if abs(total - amount) > Decimal("0.01"):
                        messages.error(request,
                            f"The {len(exps)} expenses total {total:,.2f} but the "
                            f"payment is {amount:,.2f} — they must match.")
                        return back()
                    # tell clean() this payment legitimately covers several
                    # vouchers, so the single-expense ceiling guard is skipped
                    inst._covers_multiple = True
            elif kind == "REMITTANCE" and src_id.isdigit():
                inst.remittance_batch = RemittanceBatch.objects.filter(pk=src_id).first()
            elif kind == "REFUND" and src_id.isdigit():
                inst.refund = ExpenseRefund.objects.filter(pk=src_id).first()
            elif kind == "TRANSFER" and src_id.isdigit():
                inst.transfer = FundTransfer.objects.filter(pk=src_id).first()
            # manual / supplier payments need the standalone permission
            if kind in ("MANUAL", "SUPPLIER") and not treas:
                messages.error(request, "Standalone payments require treasurer rights.")
                return back()
            dup = self._duplicate_number(inst)
            if dup:
                messages.error(request,
                    f"{inst.get_method_display()} number {inst.instrument_number} is "
                    f"already on the register ({dup.payee or 'no payee'}, "
                    f"{dup.amount:,.2f}, {dup.get_status_display().lower()}). "
                    f"Cancel that one first if this replaces it.")
                return back()
            try:
                inst.full_clean(exclude=["amount"] if amount <= 0 else None)
            except ValidationError as exc:
                msg = "; ".join(m for v in getattr(exc, "message_dict", {}).values()
                                for m in v) or "; ".join(exc.messages)
                messages.error(request, msg)
                return back()
            inst.save()
            if extra_expenses:
                inst.extra_expenses.set(extra_expenses)
            from .models import PaymentEvent
            PaymentEvent.objects.create(
                payment=inst, event=PaymentEvent.Event.CREATE,
                from_status="", to_status=inst.status,
                on=inst.date_issued or dt.date.today(), user=request.user,
                comment=(inst.note or "")[:200])
            messages.success(request, f"Payment {inst.instrument_number or '(draft)'} recorded"
                + (f" covering {1 + len(extra_expenses)} expenses." if extra_expenses else ".")
                + " It needs approval before it is issued.")

        elif action in ("approve", "prepare", "issue", "present", "clear",
                        "void", "cancel", "reject", "reverse", "expire", "stop"):
            inst = get_object_or_404(PaymentInstrument, pk=request.POST.get("pk"))
            verb = {"stop": "CANCEL"}.get(action, action.upper())
            refusal = register_move_refusal(inst, verb)
            if refusal:
                messages.error(request, refusal)
                return back()
            if (verb == "APPROVE" and SiteConfig.get().require_different_approver
                    and inst.recorded_by_id == request.user.id):
                messages.error(request,
                    "You recorded this payment yourself — a different treasurer "
                    "must approve it (Settings → require a different approver).")
                return back()
            on = None
            if request.POST.get("on"):
                try:
                    on = dt.date.fromisoformat(request.POST["on"])
                except ValueError:
                    # a mistyped date used to fall back to today silently —
                    # and a wrong cleared date moves the payment between
                    # reconciliations. Refuse it instead.
                    messages.error(request,
                        f"“{request.POST['on'][:20]}” is not a date. Nothing was changed.")
                    return back()
                if on > dt.date.today():
                    messages.error(request, "That date is in the future. Nothing was changed.")
                    return back()
            try:
                apply_event(inst, verb, request.user, on=on,
                            comment=(request.POST.get("comment") or "")[:200])
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
                return back()
            when = f" ({on:%d %b %Y})" if on else ""
            extra = ""
            if verb == "CLEAR":
                extra = self._settle_cleared_expenses(inst, on or dt.date.today())
            messages.success(request,
                f"Payment marked {inst.get_status_display()}{when}.{extra}")

        elif action == "reissue":
            inst = get_object_or_404(PaymentInstrument, pk=request.POST.get("pk"))
            try:
                copy = reissue(inst, request.user,
                               number=(request.POST.get("new_number") or "")[:40],
                               comment=(request.POST.get("comment") or "")[:200])
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
                return back()
            messages.success(request,
                f"{inst.get_method_display()} {inst.instrument_number or inst.pk} "
                f"cancelled; replacement draft #{copy.pk} created — set its "
                f"number and issue it when ready.")

        elif action == "delete":
            inst = get_object_or_404(PaymentInstrument, pk=request.POST.get("pk"))
            if inst.status != PaymentInstrument.Status.DRAFT:
                # anything past draft may already be a signed cheque in
                # someone's hand: it is cancelled or voided (and keeps its
                # history), never deleted
                messages.error(request, "Only a draft can be deleted — cancel or void "
                                        "this payment instead, so its history is kept.")
            else:
                inst.delete()
                messages.success(request, "Draft payment deleted.")

        elif action == "edit":
            inst = get_object_or_404(PaymentInstrument, pk=request.POST.get("pk"))
            refusal = self._edit_draft(request, inst)
            if refusal:
                messages.error(request, refusal)
            else:
                messages.success(request, f"Draft payment {inst.instrument_number or '#' + str(inst.pk)} updated.")

        elif action in ("bulk_approve", "bulk_clear"):
            verb = "APPROVE" if action == "bulk_approve" else "CLEAR"
            on = None
            if verb == "CLEAR":
                try:
                    on = dt.date.fromisoformat(request.POST.get("on") or "")
                except ValueError:
                    messages.error(request, "Pick the date these payments cleared at the bank.")
                    return back()
                if on > dt.date.today():
                    messages.error(request, "That date is in the future. Nothing was changed.")
                    return back()
            pks = [p for p in request.POST.getlist("pks") if p.isdigit()]
            insts = PaymentInstrument.objects.filter(pk__in=pks)
            insts = self._scoped(request, insts)
            done, skipped, paid = 0, [], 0
            require_other = SiteConfig.get().require_different_approver
            for inst in insts:
                label = inst.instrument_number or f"#{inst.pk}"
                refusal = register_move_refusal(inst, verb)
                if not refusal and verb == "APPROVE" and require_other \
                        and inst.recorded_by_id == request.user.id:
                    refusal = "you recorded it"
                if not refusal and verb == "CLEAR" and inst.date_issued \
                        and on < inst.date_issued:
                    refusal = "cleared date is before its issue date"
                if refusal:
                    skipped.append(label)
                    continue
                try:
                    apply_event(inst, verb, request.user, on=on,
                                comment="Bulk action from the register")
                except ValidationError:
                    skipped.append(label)
                    continue
                if verb == "CLEAR":
                    if self._settle_cleared_expenses(inst, on).strip():
                        paid += 1
                done += 1
            word = "approved" if verb == "APPROVE" else f"cleared on {on:%d %b %Y}"
            msg = f"{done} payment{'s' if done != 1 else ''} {word}."
            if skipped:
                msg += f" Skipped {len(skipped)}: {', '.join(skipped[:8])}" + (
                    "…" if len(skipped) > 8 else "") + "."
            (messages.success if done else messages.error)(request, msg)

        elif action == "sync":
            if not request.POST.getlist("pick"):
                messages.info(request, "Tick the older cheques to import first.")
                from django.urls import reverse
                return redirect(reverse("payment_register") + "?import=1#import")
            created = self._sync_from_records(request)
            messages.success(request, f"Imported {created} older cheque payment(s). "
                                      f"Each one's history notes that it came from the import.")
        return back()

    def _edit_draft(self, request, inst):
        """Correct a draft's details in place — a wrong amount, payee or
        number no longer means voiding and re-entering. Only drafts: once a
        payment is approved, what was approved is what gets paid. Returns a
        refusal message, or "" when saved."""
        from decimal import Decimal, InvalidOperation
        import datetime as dt
        from django.core.exceptions import ValidationError
        from .models import PaymentInstrument
        if inst.status != PaymentInstrument.Status.DRAFT:
            return "Only a draft can be edited. Cancel or re-issue this payment instead."
        P = request.POST
        try:
            amount = Decimal((P.get("amount") or "").replace(",", ""))
        except InvalidOperation:
            return "That amount is not a number."
        inst.amount = amount
        inst.payee = (P.get("payee") or "")[:160]
        inst.instrument_number = (P.get("instrument_number") or "").strip()[:40]
        if P.get("method") in dict(PaymentInstrument.Method.choices):
            inst.method = P["method"]
        for field in ("date_issued", "date_payment"):
            raw = P.get(field) or ""
            try:
                setattr(inst, field, dt.date.fromisoformat(raw) if raw else None)
            except ValueError:
                return f"“{raw[:20]}” is not a date."
        if (P.get("bank_account") or "").isdigit():
            from statements.models import BankAccount
            inst.bank_account = BankAccount.objects.filter(pk=P["bank_account"]).first()
        inst.note = (P.get("note") or "")[:200]
        inst.signatory_1 = (P.get("signatory_1") or "")[:120]
        inst.signatory_2 = (P.get("signatory_2") or "")[:120]
        if inst.extra_expenses.exists():
            total = sum((e.amount for e in inst.all_expenses), Decimal(0))
            if abs(total - amount) > Decimal("0.01"):
                return (f"This payment covers {len(inst.all_expenses)} expenses totalling "
                        f"{total:,.2f}; the amount must stay {total:,.2f}.")
        dup = self._duplicate_number(inst)
        if dup:
            return (f"{inst.get_method_display()} number {inst.instrument_number} is "
                    f"already on the register.")
        try:
            inst.full_clean()
        except ValidationError as exc:
            return "; ".join(m for v in getattr(exc, "message_dict", {}).values()
                             for m in v) or "; ".join(exc.messages)
        inst.save()
        from .models import PaymentEvent
        PaymentEvent.objects.create(
            payment=inst, event=PaymentEvent.Event.EDIT, from_status="DRAFT",
            to_status="DRAFT", on=dt.date.today(), user=request.user,
            comment=f"Draft edited: {inst.payee or 'no payee'}, {inst.amount:,.2f}"[:200])
        return ""

    @staticmethod
    def _expense_refusal(exps):
        """Why these expenses can't be paid by a new instrument, or ""."""
        from .models import PaymentInstrument
        for e in exps:
            label = e.voucher_no or f"#{e.pk}"
            if e.status not in (Expense.Status.APPROVED, Expense.Status.PAID):
                return (f"Expense {label} ({e.description[:40]}) is "
                        f"{e.get_status_display().lower()} — approve it before "
                        f"issuing a payment.")
            live = PaymentInstrument.live_for_expense(e).first()
            if live:
                return (f"Expense {label} ({e.description[:40]}) is already being "
                        f"paid by {live.get_method_display()} "
                        f"{live.instrument_number or '#' + str(live.pk)} "
                        f"({live.get_status_display().lower()}). Cancel or re-issue "
                        f"that payment instead of adding a second one.")
        return ""

    @staticmethod
    def _duplicate_number(inst):
        """A live instrument of the same method, on the same bank account,
        already carrying this number (leading zeros ignored) — or None."""
        from .models import PaymentInstrument
        num = (inst.instrument_number or "").strip()
        if not num or inst.method == PaymentInstrument.Method.CASH:
            return None
        bare = num.lstrip("0") or "0"
        # compare on the account the instrument WILL be saved with
        bank = inst.bank_account or default_bank_account()
        cands = (PaymentInstrument.objects
                 .filter(method=inst.method, bank_account=bank,
                         instrument_number__iendswith=bare)
                 .exclude(status__in=PaymentInstrument.TERMINAL_STATES))
        if inst.pk:
            cands = cands.exclude(pk=inst.pk)
        for c in cands:
            if (c.instrument_number.strip().lstrip("0") or "0").upper() == bare.upper():
                return c
        return None

    @staticmethod
    def _settle_cleared_expenses(inst, on):
        """A payment that has cleared the bank has paid its vouchers. Mark them
        paid, as the debit queue already does, so the expense page stops
        saying "Approved" for money that left weeks ago. The bank debit itself
        is still matched in the debit queue (the expense stays listed there
        until it is tied to a debit).

        Only when the voucher is paid IN FULL: a multi-voucher payment was
        checked to equal its vouchers' total when it was recorded, but a
        single-voucher payment may be a part payment, and a 100 cheque
        against a 500 voucher must not mark the whole voucher paid."""
        from decimal import Decimal
        from django.db.models import Sum
        from .models import PaymentInstrument
        multi = inst.extra_expenses.exists()
        n, part = 0, 0
        for exp in inst.all_expenses:
            if exp.status == Expense.Status.PAID:
                continue
            if not multi:
                cleared = (PaymentInstrument.objects
                           .filter(expense=exp, status=PaymentInstrument.Status.CLEARED,
                                   extra_expenses__isnull=True)
                           .aggregate(t=Sum("amount"))["t"] or Decimal(0))
                if cleared < exp.amount:
                    part += 1
                    continue
            exp.status = Expense.Status.PAID
            exp.paid_date = on
            exp.save()
            n += 1
        out = ""
        if n:
            out += f" {n} expense{'s' if n != 1 else ''} marked paid."
        if part:
            out += (" The expense is only partly paid by this payment, so it "
                    "stays approved until the rest clears.")
        return out

    @staticmethod
    def import_candidates():
        """Older cheque records with no payment instrument yet: cheque-method
        expenses carrying a voucher number, and cheque remittance batches.
        Skipped: expenses already tied to a bank debit (already reconciled —
        an instrument would only add a second "outstanding" for money the
        bank has shown leaving), anything already covered by a live payment,
        unapproved expenses, and numbers already live on the register.

        Each row carries the status it would be imported with: a paid
        expense defaults to cleared on its paid date (it was paid long ago,
        and importing it as outstanding is what inflated the unpresented
        figure on the reconciliation); an approved-but-unpaid one to
        outstanding. The preview lets the treasurer change either."""
        from .models import PaymentInstrument, RemittanceBatch
        live_nums = {(n or "").strip().lstrip("0").upper() for n in
                     PaymentInstrument.objects.exclude(
                         status__in=PaymentInstrument.TERMINAL_STATES)
                     .exclude(instrument_number="")
                     .values_list("instrument_number", flat=True)}
        rows = []
        exps = (Expense.objects.filter(method=Expense.Method.CHEQUE,
                                       bank_transaction__isnull=True,
                                       status__in=[Expense.Status.APPROVED,
                                                   Expense.Status.PAID])
                .exclude(voucher_no="")
                .exclude(category=Expense.Category.BANK_CHARGE)
                .select_related("department").order_by("date", "id"))
        for e in exps:
            if (e.voucher_no.strip().lstrip("0").upper() in live_nums
                    or PaymentInstrument.live_for_expense(e).exists()):
                continue
            paid = e.status == Expense.Status.PAID
            rows.append({"key": f"e{e.pk}", "kind": "Expense", "obj": e,
                         "number": e.voucher_no[:40], "amount": e.amount,
                         "payee": (e.payee or e.claimant or e.description)[:160],
                         "label": f"{e.description} · {e.department.name}",
                         "issued": e.paid_date or e.date,
                         "cleared": (e.paid_date or e.date) if paid else None})
        for bt in (RemittanceBatch.objects.filter(payment__isnull=True)
                   .exclude(cheque_no="").order_by("date", "id")):
            if bt.cheque_no.strip().lstrip("0").upper() in live_nums:
                continue
            rows.append({"key": f"r{bt.pk}", "kind": "Remittance", "obj": bt,
                         "number": bt.cheque_no[:40], "amount": bt.total_amount,
                         "payee": "Conference remittance", "label": str(bt),
                         "issued": bt.cheque_date or bt.date, "cleared": None})
        return rows

    def _sync_from_records(self, request):
        """Import the rows the treasurer ticked on the preview, each as an
        issued cheque — or cleared, where they said it has cleared — with a
        history entry saying it came from the import."""
        import datetime as dt
        from .models import PaymentInstrument, PaymentEvent
        from .services.payments import apply_event
        P = request.POST
        picked = set(P.getlist("pick"))
        from core.models import blocked_reasons
        created = 0
        for row in self.import_candidates():
            k = row["key"]
            if k not in picked:
                continue
            on = None
            if P.get(f"st_{k}") == "CLEARED":
                try:
                    on = dt.date.fromisoformat(P.get(f"on_{k}") or "")
                except ValueError:
                    on = row["cleared"] or row["issued"]
                on = max(on, row["issued"]) if row["issued"] else on
            if blocked_reasons([row["issued"], on], check_sabbath=False):
                messages.warning(request, f"Skipped cheque {row['number']} in a locked period.")
                continue
            number = (P.get(f"num_{k}") or row["number"]).strip()[:40]
            inst = PaymentInstrument(
                method="CHEQUE", instrument_number=number, payee=row["payee"],
                amount=row["amount"], date_issued=row["issued"],
                status=PaymentInstrument.Status.ISSUED, recorded_by=request.user)
            if row["kind"] == "Expense":
                inst.source_kind, inst.expense = "EXPENSE", row["obj"]
            else:
                inst.source_kind, inst.remittance_batch = "REMITTANCE", row["obj"]
            if self._duplicate_number(inst):
                continue
            inst.save()
            if row["kind"] == "Remittance":
                row["obj"].payment = inst
                row["obj"].save(update_fields=["payment"])
            PaymentEvent.objects.create(
                payment=inst, event=PaymentEvent.Event.CREATE, from_status="",
                to_status=inst.status, on=inst.date_issued or dt.date.today(),
                user=request.user,
                comment="Imported from records (an older cheque entered before "
                        "the payment register)")
            if on:
                apply_event(inst, "CLEAR", request.user, on=on,
                            comment="Marked cleared during import from records")
            created += 1
        return created


class ReceiptArchiveView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """Print-friendly archive of expense receipts for a period, grouped by month,
    plus a one-click ZIP download — so a year's supporting documents can be
    printed or filed together for audit. Staff see every department; a department
    leader sees only the funds they lead (the data is scoped per user)."""
    template_name = "cashbook/receipt_archive.html"

    def test_func(self):
        from core import roles
        u = self.request.user
        return roles.is_staff_role(u) or roles.is_leader(u)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            messages.error(self.request, "You don't have permission to view that.")
            return redirect("dashboard")
        return super().handle_no_permission()

    def get(self, request, *args, **kwargs):
        if request.GET.get("download") == "zip":
            return self._zip(request)
        if request.GET.get("export") == "pdf":
            return self._pdf(request)
        return super().get(request, *args, **kwargs)

    def _pdf(self, request):
        from decimal import Decimal
        from django.http import HttpResponse
        from core.models import SiteConfig
        from .services.supporting_pdf import build_receipt_grid_pdf, HAVE_PDF_LIBS
        if not HAVE_PDF_LIBS:
            messages.error(request, "PDF generation isn't available on the server yet. "
                "Ask the administrator to install the reportlab and pypdf packages.")
            return redirect("receipt_archive")
        start, end, qs = self._attachments(request)
        from collections import OrderedDict
        groups = OrderedDict()
        for a in qs:
            groups.setdefault(a.expense.date.strftime("%B %Y"), []).append(a)
        if not groups:
            messages.info(request, "No receipts to print in that period.")
            return redirect("receipt_archive")
        cfg = SiteConfig.get()
        # one expense can carry several attachments — sum each expense once,
        # or the header total silently overstates the bundle
        total = sum({a.expense_id: a.expense.amount for a in qs}.values(), Decimal(0))
        data, stats = build_receipt_grid_pdf(
            groups, church=cfg.church_name or "",
            currency=cfg.currency_symbol or "KES",
            period_label=f"{start:%d %b %Y} – {end:%d %b %Y}",
            filters_label=self._filters_label(request),
            total=total)
        resp = HttpResponse(data, content_type="application/pdf")
        resp["Content-Disposition"] = (
            f'attachment; filename="receipts_{start}_{end}.pdf"')
        return resp

    def _attachments(self, request):
        from core.utils import parse_period
        from .models import ExpenseAttachment
        import datetime as dt
        # this page's own default: "this month" (parse_period's normal
        # fallback) is often empty, which made the page — and the PDF/ZIP
        # downloads that depend on the same range — look broken on a fresh
        # visit. Default to "this year so far" instead, whenever the request
        # has no period/date params of its own; an explicit choice (preset
        # or custom dates) always takes precedence.
        has_explicit_period = any(request.GET.get(k) for k in
                                  ("period", "start", "end", "year", "month"))
        if not has_explicit_period:
            today = dt.date.today()
            start, end = dt.date(today.year, 1, 1), today
        else:
            start, end = parse_period(request)
        qs = (ExpenseAttachment.objects.filter(
                  expense__date__gte=start, expense__date__lte=end)
              .select_related("expense", "expense__department", "expense__vendor")
              .order_by("expense__date"))
        depts = self._scoped_department_ids(request)
        if depts is not None:
            qs = qs.filter(expense__department_id__in=depts)
        qs = self._apply_filters(request, qs)
        return start, end, qs

    # Applied AFTER the leader scoping above, never instead of it: a leader
    # picking a department they don't lead must still see nothing, so this
    # can only ever narrow what the scope already allowed.
    FILTERS = {
        "department": "expense__department_id",
        "category": "expense__category",
        "status": "expense__status",
        "method": "expense__method",
    }

    def _apply_filters(self, request, qs):
        for param, field in self.FILTERS.items():
            raw = (request.GET.get(param) or "").strip()
            if not raw:
                continue
            if field.endswith("_id"):
                # a hand-edited ?department=abc would otherwise raise
                # ValueError when the queryset is evaluated — a 500 on a
                # URL a user can type. Ignore it instead.
                try:
                    raw = int(raw)
                except ValueError:
                    continue
            qs = qs.filter(**{field: raw})
        q = (request.GET.get("q") or "").strip()
        if q:
            from django.db.models import Q
            qs = qs.filter(Q(expense__description__icontains=q)
                           | Q(expense__payee__icontains=q)
                           | Q(expense__voucher_no__icontains=q))
        return qs

    def _filters_label(self, request):
        """Human-readable summary of the filters, printed in the PDF header —
        without it a filtered bundle is indistinguishable from a complete one,
        which is exactly the wrong thing to hand an auditor."""
        from departments.models import Department
        from .models import Expense
        bits = []
        dept = (request.GET.get("department") or "").strip()
        if dept.isdigit():
            d = Department.objects.filter(pk=dept).first()
            if d:
                bits.append(f"Department: {d.name}")
        for param, choices, label in (
                ("category", Expense.Category.choices, "Category"),
                ("status", Expense.Status.choices, "Status"),
                ("method", Expense.Method.choices, "Method")):
            raw = (request.GET.get(param) or "").strip()
            if raw:
                bits.append(f"{label}: {dict(choices).get(raw, raw)}")
        q = (request.GET.get("q") or "").strip()
        if q:
            bits.append(f'Search: "{q}"')
        return "  ·  ".join(bits)

    def _active_filters(self, request):
        """The filters in force, as {param: value} — used to keep them on the
        period-preset links and the PDF/ZIP download links, which would
        otherwise silently drop them and export a different set of receipts
        than the one on screen."""
        keep = {}
        for param in list(self.FILTERS) + ["q"]:
            raw = (request.GET.get(param) or "").strip()
            if raw:
                keep[param] = raw
        return keep

    def _scoped_department_ids(self, request):
        """None for treasurers/auditors (all departments); a list for leaders."""
        from core import roles
        u = request.user
        if roles.is_treasurer(u) or roles.can_enter_data(u) or roles.is_auditor(u):
            return None
        if roles.is_leader(u):
            from departments.models import departments_led_by
            return [d.id for d in departments_led_by(u)]
        return []

    def get_context_data(self, **kwargs):
        from collections import OrderedDict
        ctx = super().get_context_data(**kwargs)
        start, end, qs = self._attachments(self.request)
        groups = OrderedDict()
        n_files = 0
        for a in qs:
            key = a.expense.date.strftime("%B %Y")
            groups.setdefault(key, []).append(a)
            if a.file:
                n_files += 1
        from urllib.parse import urlencode
        from decimal import Decimal
        from .models import Expense
        req = self.request

        # Departments offered in the picker are the ones this user may
        # actually see — a leader is never shown funds they don't lead.
        from departments.models import Department
        dept_qs = Department.objects.order_by("name")
        scoped = self._scoped_department_ids(req)
        if scoped is not None:
            dept_qs = dept_qs.filter(id__in=scoped)

        active = self._active_filters(req)
        # the period is carried on the filter links, and the filters on the
        # period-preset links, so neither ever silently drops the other
        period_qs = urlencode({"start": start.isoformat(), "end": end.isoformat()})
        ctx.update({
            "start": start, "end": end, "groups": groups,
            "count": qs.count(), "file_count": n_files,
            "total_amount": sum({a.expense_id: a.expense.amount
                                 for a in qs}.values(), Decimal(0)),
            "departments": dept_qs,
            "categories": Expense.Category.choices,
            "statuses": Expense.Status.choices,
            "methods": Expense.Method.choices,
            "f": {k: req.GET.get(k, "") for k in list(self.FILTERS) + ["q"]},
            "has_filters": bool(active),
            "filter_qs": urlencode(active),
            "period_qs": period_qs,
            "export_qs": urlencode({**active, "start": start.isoformat(),
                                    "end": end.isoformat()}),
        })
        return ctx

    def _zip(self, request):
        import io
        import zipfile
        from django.http import HttpResponse
        start, end, qs = self._attachments(request)
        buf = io.BytesIO()
        added = 0
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for a in qs:
                if not a.file:
                    continue
                try:
                    d = a.expense.date
                    base = a.file.name.split("/")[-1]
                    arc = f"{d:%Y}/{d:%m}/exp{a.expense_id}_{base}"
                    a.file.open("rb")
                    zf.writestr(arc, a.file.read())
                    a.file.close()
                    added += 1
                except Exception:  # noqa: BLE001
                    from core.utils import log_exception as _lx; _lx("receipt zip")
            # an index of text/links too
            lines = ["Expense receipts index", f"Period: {start} to {end}", ""]
            for a in qs:
                lines.append(f"{a.expense.date}  {a.expense.description}  "
                             f"{a.expense.amount}  "
                             + (a.file.name if a.file else (a.link or a.text or "")))
            zf.writestr("index.txt", "\n".join(lines))
        if not added:
            messages.info(request, "No uploaded receipt files in that period to download.")
            return redirect("receipt_archive")
        resp = HttpResponse(buf.getvalue(), content_type="application/zip")
        resp["Content-Disposition"] = (
            f'attachment; filename="receipts_{start}_{end}.zip"')
        return resp


# Canonical implementation now in cashbook/services/receipts.py; re-exported
# above alongside validate_receipt_upload. (core.views, leaders.views and this
# module's MissingReceiptsView all call it via that name.)


class MissingReceiptsView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    """Queue of expenses still awaiting a receipt / supporting document. Staff see
    all funds; a leader sees only funds they lead. An expense drops off the queue
    as soon as any document is attached to it."""
    template_name = "cashbook/missing_receipts.html"

    def test_func(self):
        from core import roles
        u = self.request.user
        return roles.is_staff_role(u) or roles.is_leader(u)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            messages.error(self.request, "You don't have permission to view that.")
            return redirect("dashboard")
        return super().handle_no_permission()

    def _dept_ids(self):
        from core import roles
        u = self.request.user
        if roles.is_staff_role(u):
            return None
        from departments.models import departments_led_by
        return [d.id for d in departments_led_by(u)]

    def get_context_data(self, **kwargs):
        from core.utils import parse_period
        from django.db.models import Sum
        ctx = super().get_context_data(**kwargs)
        start, end = parse_period(self.request)
        qs = missing_receipts_queryset(start, end, self._dept_ids())
        ctx.update({
            "start": start, "end": end, "expenses": qs,
            "count": qs.count(),
            "total": qs.aggregate(s=Sum("amount"))["s"] or 0,
            "is_leader_view": self._dept_ids() is not None,
        })
        return ctx


# Canonical implementation now in cashbook/services/cheque_words.py — a
# number-to-words renderer is not a view. Re-exported under its original name so
# the cheque-print views (and the payment-instrument test) keep calling it.
from cashbook.services.cheque_words import amount_in_words as _amount_in_words  # noqa: E402


class ChequePrintView(PaymentReportMixin, View):
    """Two quite different things, and it matters which you want.

    **The advice/voucher** (default): a facsimile on plain paper. A record of the
    payment, for the file and for the payee. Prints a whole document.

    **The leaf** (`?mode=leaf`): ink ONLY where the values go, positioned in
    millimetres, to be fed through the printer on a real, pre-printed bank cheque.
    No borders, no labels, no headings — the leaf already has all of that, and
    printing our own on top of it would ruin it.

    Cheque leaves differ between banks by a few millimetres, and a numbered leaf
    spoiled by a bad guess is not free. So the layout is not guessed: it is
    configured, and `?mode=calibrate` prints a measuring sheet onto one spoiled
    leaf so a treasurer can read off where the marks actually land and correct it.
    Once.
    """

    def get(self, request, pk):
        from core.models import SiteConfig
        from .models import PaymentInstrument
        inst = get_object_or_404(PaymentInstrument, pk=pk)
        mode = request.GET.get("mode") or "advice"
        cfg = SiteConfig.get()

        if mode in ("leaf", "calibrate"):
            words = _amount_in_words(inst.amount)
            # the words often need two lines on a narrow leaf; split on a word
            # boundary near the middle rather than letting it run off the edge
            w1, w2 = words, ""
            if len(words) > 46:
                cut = words.rfind(" ", 0, 46)
                if cut > 0:
                    w1, w2 = words[:cut], words[cut + 1:]
            return render(request, "cashbook/cheque_leaf.html", {
                "c": inst, "cfg": cfg, "calibrate": (mode == "calibrate"),
                "words1": w1, "words2": w2,
                "date_str": (inst.date_issued or dt.date.today()).strftime("%d %m %Y"),
            })

        return render(request, "cashbook/payment_print.html", {
            "c": inst, "amount_words": _amount_in_words(inst.amount)})


class ChequeOutstandingView(PaymentReportMixin, View):
    """Outstanding (unpresented) payments AS AT a date, per method, with
    exports — judged on issue/cleared DATES via outstanding_asof, so the
    report is correct for any historical date (the reconciliation view of
    the world), not just today.

    Uses exactly the rule the bank reconciliation subtracts
    (`unpresented_payments_qs`: bank-clearing methods only — cash never
    clears through the bank), so the two totals always agree."""
    def get(self, request):
        import datetime as dtt
        from decimal import Decimal
        from .models import PaymentInstrument
        from reports.exports import csv_response, xlsx_response
        from statements.models import BankAccount
        as_of = dtt.date.today()
        if request.GET.get("as_of"):
            try:
                as_of = dtt.date.fromisoformat(request.GET["as_of"])
            except ValueError:
                pass
        qs = (unpresented_payments_qs(as_of)
              .select_related("expense__department", "remittance_batch",
                              "refund", "transfer", "bank_account")
              .prefetch_related("extra_expenses__department")
              .order_by("date_issued", "id"))
        method = request.GET.get("method", "")
        if method:
            qs = qs.filter(method=method)
        bank = request.GET.get("bank", "")
        if bank.isdigit():
            qs = qs.filter(bank_account_id=bank)
        rows = list(qs)
        for c in rows:
            c.days_out = (as_of - c.date_issued).days if c.date_issued else None
        header = ["Method", "Number", "Payee", "Source", "Fund(s)",
                  "Bank account", "Amount", "Date issued", "Days outstanding"]
        data = [[c.get_method_display(), c.instrument_number, c.payee,
                 c.source_label, c.fund_names,
                 str(c.bank_account) if c.bank_account_id else "",
                 float(c.amount), c.date_issued,
                 c.days_out if c.days_out is not None else ""]
                for c in rows]
        export = request.GET.get("export")
        if export == "csv":
            return csv_response(f"outstanding_payments_{as_of}", header, data)
        if export == "xlsx":
            return xlsx_response(f"outstanding_payments_{as_of}", header, data,
                                 title=f"Outstanding payments as at {as_of:%d %b %Y}")
        total = sum((c.amount for c in rows), Decimal(0))
        buckets = [("0–30 days", 0, 30), ("31–90 days", 31, 90),
                   ("91–180 days", 91, 180), ("Over 6 months (stale)", 181, None)]
        ageing = []
        for label, lo, hi in buckets:
            hit = [c for c in rows if c.days_out is not None and c.days_out >= lo
                   and (hi is None or c.days_out <= hi)]
            ageing.append({"label": label, "n": len(hit),
                           "t": sum((c.amount for c in hit), Decimal(0))})
        keep = request.GET.copy()
        keep.pop("export", None)
        keep["as_of"] = as_of.isoformat()
        return render(request, "cashbook/payment_outstanding.html", {
            "rows": rows, "total": total, "method": method, "bank": bank,
            "as_of": as_of, "ageing": ageing, "qs": keep.urlencode(),
            "banks": BankAccount.objects.all(),
            "methods": [m for m in PaymentInstrument.Method.choices
                        if m[0] in PaymentInstrument.BANK_CLEARING_METHODS]})


class PaymentAnalysisView(PaymentReportMixin, View):
    """Payments grouped by fund / bank account / method / source type over a
    period, plus the clearance-performance figures (cleared count, average
    and slowest days-to-clear) and cancelled/voided listing — the reporting
    side of the payment lifecycle."""

    def get(self, request):
        import datetime as dtt
        from decimal import Decimal
        from core.utils import parse_period
        from .models import PaymentInstrument
        from reports.exports import csv_response, xlsx_response
        start, end = parse_period(request)
        group = request.GET.get("group") or "fund"
        qs = (PaymentInstrument.objects.filter(
                date_issued__gte=start, date_issued__lte=end)
              .select_related("expense__department", "bank_account"))

        def _key(p):
            if group == "bank":
                return str(p.bank_account) if p.bank_account_id else "(no bank account)"
            if group == "method":
                return p.get_method_display()
            if group == "source":
                return p.get_source_kind_display()
            return p.fund_names or "(no fund)"

        agg = {}
        for pmt in qs:
            row = agg.setdefault(_key(pmt), {
                "count": 0, "total": Decimal(0),
                "cleared": 0, "cleared_total": Decimal(0),
                "outstanding": 0, "outstanding_total": Decimal(0),
                "cancelled": 0, "days": []})
            row["count"] += 1
            row["total"] += pmt.amount
            if pmt.status == PaymentInstrument.Status.CLEARED:
                row["cleared"] += 1
                row["cleared_total"] += pmt.amount
                if pmt.clearance_days is not None:
                    row["days"].append(pmt.clearance_days)
            elif pmt.is_outstanding:
                row["outstanding"] += 1
                row["outstanding_total"] += pmt.amount
            elif pmt.status in PaymentInstrument.TERMINAL_STATES:
                row["cancelled"] += 1
        rows = []
        for key in sorted(agg):
            r = agg[key]
            rows.append({
                "group": key, **r,
                "avg_days": (round(sum(r["days"]) / len(r["days"]), 1)
                             if r["days"] else None),
                "max_days": max(r["days"]) if r["days"] else None})

        export = request.GET.get("export")
        if export in ("csv", "xlsx"):
            from core.models import SiteConfig
            header = [group.title(), "Payments", "Total", "Cleared",
                      "Cleared total", "Outstanding", "Outstanding total",
                      "Cancelled", "Avg days to clear", "Slowest (days)"]
            data = [[r["group"], r["count"], float(r["total"]), r["cleared"],
                     float(r["cleared_total"]), r["outstanding"],
                     float(r["outstanding_total"]), r["cancelled"],
                     r["avg_days"] if r["avg_days"] is not None else "",
                     r["max_days"] if r["max_days"] is not None else ""]
                    for r in rows]
            fn = f"payments_by_{group}_{start}_{end}"
            if export == "xlsx":
                return xlsx_response(fn + ".xlsx", header, data,
                    title=f"Payments by {group} — {start:%d %b %Y} to {end:%d %b %Y}",
                    church=SiteConfig.get().church_name)
            return csv_response(fn + ".csv", header, data)
        return render(request, "cashbook/payment_analysis.html", {
            "rows": rows, "group": group, "start": start, "end": end,
            "f": request.GET})


def _resolve_batch_fund(post):
    """Header fund from the hidden id, or a unique typed name from the search box.

    The fund picker is a typeahead: typing without clicking a suggestion leaves
    ``department`` empty even when the visible label is a real fund. Matching
    that label exactly (or uniquely) recovers the intended fund.
    """
    from departments.models import Department, expense_departments

    raw = (post.get("department") or "").strip()
    if raw.isdigit():
        fund = Department.objects.filter(pk=int(raw)).first()
        if fund is not None:
            return fund

    label = (post.get("department_label") or "").strip()
    if not label:
        return None
    eligible = list(expense_departments())
    exact = [d for d in eligible if d.name.casefold() == label.casefold()]
    if len(exact) == 1:
        return exact[0]
    partial = [d for d in eligible if label.casefold() in d.name.casefold()]
    if len(partial) == 1:
        return partial[0]
    return None


def _petty_flag(raw):
    """A line's petty-cash value: True / False, or None to keep the header's."""
    raw = (raw or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return None


def _clean_amount(raw):
    """An amount as typed on the batch screen, thousands separators removed."""
    if raw is None:
        return None
    return str(raw).replace(",", "").replace(" ", "").strip()


def _batch_petty_balance():
    """The petty cash float on hand today, for the batch screen's warning.

    Best-effort: the screen must still open if the float cannot be computed."""
    try:
        from .services.treasury_position import petty_balance_asof
        return petty_balance_asof(dt.date.today())
    except Exception:
        from core.utils import log_exception as _lx
        _lx("cashbook/views.py")
        return None


def _batch_draft_from_post(post, fund=None):
    """Rebuild the client draft shape from a failed POST so lines are not lost."""
    def _list(name):
        return list(post.getlist(name))

    descriptions = _list("line_description")
    amounts = _list("line_amount")
    categories = _list("line_category")
    charges = _list("line_charge")
    line_dates = _list("line_date")
    line_depts = _list("line_department")
    line_dept_labels = _list("line_department_label")
    line_claimants = _list("line_claimant")
    line_payees = _list("line_payee")
    line_vendors = _list("line_vendor")
    line_methods = _list("line_method")
    line_vouchers = _list("line_voucher")
    line_petty = _list("line_petty_cash")

    def _at(seq, i):
        return seq[i] if i < len(seq) else ""

    lines = []
    for i, description in enumerate(descriptions):
        lines.append({
            "description": description or "",
            "amount": _at(amounts, i) or "",
            "category": _at(categories, i) or "",
            "charge": _at(charges, i) or "",
            "date": _at(line_dates, i) or "",
            "department": _at(line_depts, i) or "",
            "department_label": _at(line_dept_labels, i) or "",
            "claimant": _at(line_claimants, i) or "",
            "payee": _at(line_payees, i) or "",
            "vendor": _at(line_vendors, i) or "",
            "method": _at(line_methods, i) or "",
            "voucher": _at(line_vouchers, i) or "",
            "petty_cash": _at(line_petty, i) or "",
        })

    return {
        "defaults": {
            "date": post.get("date") or "",
            "department": str(fund.pk) if fund is not None else (post.get("department") or ""),
            "department_label": (
                post.get("department_label")
                or (fund.name if fund is not None else "")
                or ""),
            "claimant": post.get("claimant") or "",
            "vendor": post.get("vendor") or "",
            "payee": post.get("payee") or "",
            "method": post.get("method") or "",
            "category": post.get("category") or "",
            "expenditure_type": post.get("expenditure_type") or "",
            "voucher_no": post.get("voucher_no") or "",
            "paid_from_petty_cash": bool(post.get("paid_from_petty_cash")),
            "shared_charge": post.get("shared_charge") or "",
        },
        "lines": lines,
    }


class ExpenseBatchCreate(DataEntryRequiredMixin, TemplateView):
    """Several expenses that usually share a date, fund, claimant and method.

    A treasurer settling a stack of receipts was re-typing those four fields
    for every line — which is the slow part, and the part where the fund gets
    mistyped on line seven and nobody notices until the fund balances are wrong.

    Shared facts are entered once at the top as defaults. Each line carries the
    narration, amount, optional charge, and optional overrides (department,
    claimant, payee, vendor, method, date, voucher) when a receipt differs.
    Blank line fields keep the header default. The work itself goes through
    `services.expenses.record_batch`, the same function the single form and the
    spreadsheet import use, so a batch-entered expense is indistinguishable from
    one entered any other way.
    """
    right = "record_expenses"
    template_name = "cashbook/expense_batch.html"

    def get_context_data(self, **kwargs):
        from core.models import SiteConfig
        from core.services import idempotency
        from vendors.models import Vendor
        ctx = super().get_context_data(**kwargs)
        ctx.update({
            "categories": Expense.Category.choices,
            "methods": Expense.Method.choices,
            "expenditure_types": Expense.ExpenditureType.choices,
            "vendors": Vendor.objects.exclude(
                status=Vendor.Status.ARCHIVED).order_by("name"),
            "today": dt.date.today(),
            "auto_approve": not SiteConfig.get().require_expense_approval,
            # A fresh token per render; the post claims it once. See
            # core.services.idempotency.
            "submit_token": ctx.get("submit_token") or idempotency.issue(),
            "batch_draft": kwargs.get("batch_draft"),
            "petty_balance": _batch_petty_balance(),
        })
        return ctx

    def _redisplay(self, request, batch_draft, **kwargs):
        """Re-render the form with a new token and the posted draft intact."""
        return self.render_to_response(
            self.get_context_data(batch_draft=batch_draft, **kwargs))

    def post(self, request, *args, **kwargs):
        from django.urls import reverse
        from core.models import SiteConfig
        from core.services import idempotency
        from departments.models import Department
        from vendors.models import Vendor
        from .services import expenses as expense_svc

        post = request.POST
        fund = _resolve_batch_fund(post)
        when = _parse_date(post.get("date"))
        draft = _batch_draft_from_post(post, fund=fund)

        # Validate before claiming the idempotency token — a missing fund/date
        # must not burn the token or wipe the typed lines.
        if fund is None or when is None:
            if fund is None and when is None:
                messages.error(request, "Choose the fund and the date first.")
            elif when is None:
                messages.error(request, "Choose the date first.")
            else:
                typed = (post.get("department_label") or "").strip()
                if typed:
                    messages.error(
                        request,
                        f'Pick the fund from the suggestions — “{typed}” is '
                        f"not linked yet. Click the matching fund in the list.")
                else:
                    messages.error(
                        request,
                        "Choose the fund first — type a name and pick it from "
                        "the suggestions.")
            return self._redisplay(request, draft, **kwargs)

        vendor = None
        if (post.get("vendor") or "").isdigit():
            vendor = Vendor.objects.filter(pk=int(post["vendor"])).first()

        header = {
            "date": when, "department": fund,
            "claimant": post.get("claimant", ""), "payee": post.get("payee", ""),
            "vendor": vendor,
            "method": post.get("method") or Expense.Method.CASH,
            "category": post.get("category") or Expense.Category.OTHER,
            "expenditure_type": post.get("expenditure_type") or None,
            "voucher_no": post.get("voucher_no", ""),
            "paid_from_petty_cash": bool(post.get("paid_from_petty_cash")),
        }

        # Lines arrive as parallel lists, which is what a table of inputs
        # produces; zip rather than index arithmetic so a ragged post cannot
        # silently pair the wrong amount with the wrong narration.
        descriptions = post.getlist("line_description")
        amounts = post.getlist("line_amount")
        categories = post.getlist("line_category")
        charges = post.getlist("line_charge")
        line_dates = post.getlist("line_date")
        line_depts = post.getlist("line_department")
        line_claimants = post.getlist("line_claimant")
        line_payees = post.getlist("line_payee")
        line_vendors = post.getlist("line_vendor")
        line_methods = post.getlist("line_method")
        line_vouchers = post.getlist("line_voucher")
        # Each line says whether it came out of the petty cash float: "1" or
        # "0". A missing value (an older client) keeps the header's choice.
        line_petty = post.getlist("line_petty_cash")

        # Resolve override FKs once for the posted ids that appear, so each
        # blank line keeps the header without an extra query.
        override_dept_ids = {d for d in line_depts if (d or "").isdigit()}
        override_depts = {
            str(d.pk): d for d in Department.objects.filter(pk__in=override_dept_ids)
        } if override_dept_ids else {}
        override_vendor_ids = {v for v in line_vendors if (v or "").isdigit()}
        override_vendors = {
            str(v.pk): v for v in Vendor.objects.filter(pk__in=override_vendor_ids)
        } if override_vendor_ids else {}

        def _at(seq, i):
            return seq[i] if i < len(seq) else None

        lines = []
        for i, description in enumerate(descriptions):
            dept_raw = (_at(line_depts, i) or "").strip()
            vendor_raw = (_at(line_vendors, i) or "").strip()
            lines.append({
                "description": description,
                "amount": _clean_amount(_at(amounts, i)),
                "category": _at(categories, i),
                "charge": _at(charges, i),
                "date": _parse_date(_at(line_dates, i)),
                "department": override_depts.get(dept_raw) if dept_raw else None,
                "claimant": (_at(line_claimants, i) or "").strip() or None,
                "payee": (_at(line_payees, i) or "").strip() or None,
                "vendor": override_vendors.get(vendor_raw) if vendor_raw else None,
                "method": (_at(line_methods, i) or "").strip() or None,
                "voucher_no": (_at(line_vouchers, i) or "").strip() or None,
                "paid_from_petty_cash": _petty_flag(_at(line_petty, i)),
            })

        has_line = any(
            (ln.get("description") or "").strip() and str(ln.get("amount") or "").strip()
            for ln in lines)
        if not has_line:
            messages.error(request, "No lines had both a description and an amount.")
            return self._redisplay(request, draft, **kwargs)

        from core.models import period_locked
        for d in sorted({ln["date"] or when for ln in lines
                         if (ln.get("description") or "").strip()
                         and str(ln.get("amount") or "").strip()}):
            lock = period_locked(d)
            if lock:
                messages.error(
                    request,
                    f"Nothing was saved — {lock} is locked (a line is dated "
                    f"{d:%d %b %Y}). Unlock the period (Controls) or change the date.")
                return self._redisplay(request, draft, **kwargs)

        # A batch sent twice — the double click on a slow save — is one batch.
        # Claim only after the form is worth saving, so a validation miss does
        # not burn the token.
        if not idempotency.claim(request, view="expense_batch"):
            messages.info(request,
                          "Those lines were already saved — nothing was "
                          "recorded a second time.")
            return redirect(f"{reverse('expense_list')}?batch_cleared=1")

        try:
            created = expense_svc.record_batch(
                header=header, lines=lines, user=request.user,
                auto_approve=not SiteConfig.get().require_expense_approval,
                shared_charge=post.get("shared_charge"))
        except expense_svc.PettyFloatShort as exc:
            # #139: a refusal, not a fault — nothing to log
            messages.error(request, f"Nothing was saved — {exc}")
            return self._redisplay(request, draft, **kwargs)
        except Exception as exc:
            from core.utils import log_exception as _lx
            _lx("cashbook/views.py")
            messages.error(request, f"Nothing was saved — {exc}")
            return self._redisplay(request, draft, **kwargs)

        if not created:
            messages.error(request, "No lines had both a description and an amount.")
            return self._redisplay(request, draft, **kwargs)

        # Unlinked rows include principal lines and any shared batch charge.
        roots = [e for e in created if e.charge_for_id is None]
        funds = {e.department.name for e in roots}
        dates = {e.date for e in roots}
        fund_label = next(iter(funds)) if len(funds) == 1 else f"{len(funds)} funds"
        date_label = (f"for {next(iter(dates)):%d %b %Y}" if len(dates) == 1
                      else f"across {len(dates)} dates")
        messages.success(
            request,
            f"{len(created)} expense(s) recorded against {fund_label} "
            f"{date_label}.")
        # batch_cleared tells the expenses list to drop the localStorage draft.
        return redirect(f"{reverse('expense_list')}?batch_cleared=1")
