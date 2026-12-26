"""Expense refunds: the register, recording one on an expense, and claiming a
bank credit as one. The rules live in ExpenseRefund.clean and
services.refunds."""
import datetime as dt
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction as db_tx
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import TemplateView

from core.permissions import (AllocateRequiredMixin, DataEntryRequiredMixin,
                              ReadAccessMixin, TreasurerRequiredMixin)
from core.utils import block_if_locked

from .models import Expense, ExpenseRefund
from .services import refunds as svc

#: The form's extra choice: cash that went back into the petty cash tin.
PETTY = "PETTY"
PER_PAGE = 50


def _date(value):
    try:
        return dt.date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _errors(request, exc):
    messages.error(request, " ".join(exc.messages))


def _to_expense(pk):
    return redirect(reverse("expense_detail", args=[pk]) + "#refunds")


def _review_capital_cost(request, expense):
    if expense.capitalized_asset_id:
        messages.warning(request, "This voucher is linked to an asset. The asset register has "
                                  "not changed. Review its cost and depreciation against the ledger.")


def went_to(refund):
    """Where the money came back to, in words."""
    if refund.to_petty_cash:
        return "Petty cash"
    return refund.get_method_display()


class RefundListView(ReadAccessMixin, TemplateView):
    """Every refund, whichever expense it belongs to."""
    template_name = "cashbook/refunds.html"

    def _range(self):
        """This year on a bare visit; exactly what was asked for otherwise."""
        g = self.request.GET
        if "start" in g or "end" in g:
            return _date(g.get("start")), _date(g.get("end"))
        today = dt.date.today()
        return dt.date(today.year, 1, 1), today

    def _rows(self):
        g = self.request.GET
        start, end = self._range()
        qs = svc.counted_refunds().select_related(
            "expense", "expense__department", "recorded_by", "bank_transaction")
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        if (g.get("fund") or "").isdigit():
            qs = qs.filter(expense__department_id=g["fund"])
        to = g.get("to")
        if to == PETTY:
            qs = qs.filter(to_petty_cash=True)
        elif to in Expense.Method.values:
            qs = qs.filter(to_petty_cash=False, method=to)
        elif to == "unmatched":
            qs = qs.filter(svc.awaiting_match_q())
        q = (g.get("q") or "").strip()
        if q:
            match = (Q(expense__description__icontains=q)
                     | Q(expense__claimant__icontains=q)
                     | Q(expense__voucher_no__icontains=q)
                     | Q(note__icontains=q) | Q(reference__icontains=q))
            if q.lstrip("#").isdigit():
                match |= Q(expense_id=int(q.lstrip("#")))
            qs = qs.filter(match)
        return qs.order_by("-date", "-id")

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") == "xlsx":
            return self._xlsx()
        return super().get(request, *args, **kwargs)

    def _xlsx(self):
        from core.models import SiteConfig
        from reports.exports import xlsx_response
        header = ["Refund date", "Expense ID", "Expense", "Expense date", "Fund",
                  "Claimant", "Voucher", "Returned to", "Reference", "Note",
                  "Bank credit", "Recorded by", "Expense amount", "Refunded"]
        rows = []
        for r in self._rows():
            e = r.expense
            rows.append([
                r.date.isoformat(), e.id, e.description, e.date.isoformat(),
                e.department.name, e.claimant, e.voucher_no, went_to(r),
                r.reference, r.note,
                "Linked" if r.bank_transaction_id
                else "Not matched yet" if r.awaiting_bank_match else "",
                r.recorded_by.get_full_name() or r.recorded_by.username,
                float(e.amount), float(r.amount)])
        return xlsx_response("refunds.xlsx", header, rows, title="Expense refunds",
                             church=SiteConfig.get().church_name)

    def get_context_data(self, **kwargs):
        from departments.models import Department
        ctx = super().get_context_data(**kwargs)
        rows = self._rows()
        start, end = self._range()
        page = Paginator(rows, PER_PAGE).get_page(self.request.GET.get("page"))
        credits = svc.queued_credits(
            r.amount for r in page if r.awaiting_bank_match)
        for r in page:
            r.went_to = went_to(r)
            r.queued_credit = credits.get(r.amount) if r.awaiting_bank_match else None
        params = self.request.GET.copy()
        for key in ("page", "export"):
            params.pop(key, None)
        ctx.update({
            "page": page, "qs": params.urlencode(),
            "filters": self.request.GET, "start": start, "end": end,
            "narrowed": bool(params), "petty_value": PETTY,
            "methods": Expense.Method.choices,
            "funds": Department.objects.filter(
                id__in=ExpenseRefund.objects.values("expense__department")).order_by("name"),
            "totals": rows.aggregate(
                n=Count("id"), total=Sum("amount"),
                petty=Sum("amount", filter=Q(to_petty_cash=True)),
                unmatched=Sum("amount", filter=svc.awaiting_match_q()),
                n_unmatched=Count("id", filter=svc.awaiting_match_q())),
        })
        return ctx


def _read_form(request, refund):
    """Put the posted refund form on ``refund``. Raises ValidationError."""
    p = request.POST
    if "date" in p or refund.pk is None:
        raw = (p.get("date") or "").strip()
        day = _date(raw) if raw else dt.date.today()
        if day is None:
            raise ValidationError("That refund date isn't a valid date.")
        try:
            amount = Decimal((p.get("amount") or "").replace(",", "").strip())
        except InvalidOperation:
            raise ValidationError("Enter the amount that was returned.")
        method = p.get("method") or Expense.Method.CASH
        refund.date, refund.amount = day, amount
        refund.to_petty_cash = method == PETTY or bool(p.get("to_petty_cash"))
        refund.method = Expense.Method.CASH if method == PETTY else method
    refund.reference = (p.get("reference") or "").strip()[:40]
    refund.note = (p.get("note") or "").strip()[:200]


class ExpenseRefundCreate(DataEntryRequiredMixin, View):
    """Record money returned to the fund against an expense (e.g. unspent change
    from an over-issued purchase). The original expense is never altered, so
    only the refund's own date has to be in an open period."""
    right = "record_expenses"

    def post(self, request, pk):
        with db_tx.atomic():
            exp = get_object_or_404(Expense.objects.select_for_update(), pk=pk)
            ref = ExpenseRefund(expense=exp, recorded_by=request.user)
            try:
                _read_form(request, ref)
                if block_if_locked(request, ref.date):
                    return _to_expense(pk)
                ref.full_clean()
            except ValidationError as exc:
                _errors(request, exc)
                return _to_expense(pk)
            ref.save()
        _review_capital_cost(request, exp)
        messages.success(request, f"Refund of {ref.amount:,.2f} recorded. "
                                  f"{exp.department.name} has the money back, and this "
                                  f"expense now costs it {exp.net_amount:,.2f}.")
        return _to_expense(pk)


class ExpenseRefundEdit(TreasurerRequiredMixin, View):
    """Correct a refund. Once it is linked to a bank credit its date and amount
    are the bank's, so only the reference and note can change."""

    def post(self, request, pk, ref):
        with db_tx.atomic():
            get_object_or_404(Expense.objects.select_for_update(), pk=pk)
            r = get_object_or_404(ExpenseRefund, pk=ref, expense_id=pk)
            if block_if_locked(request, r.date):
                return _to_expense(pk)
            try:
                if r.bank_transaction_id:
                    r.reference = (request.POST.get("reference") or "").strip()[:40]
                    r.note = (request.POST.get("note") or "").strip()[:200]
                else:
                    _read_form(request, r)
                    if block_if_locked(request, r.date):
                        return _to_expense(pk)
                    r.full_clean()
            except ValidationError as exc:
                _errors(request, exc)
                return redirect(reverse("expense_detail", args=[pk])
                                + f"?edit_refund={ref}#refunds")
            r.save()
        _review_capital_cost(request, r.expense)
        messages.success(request, "Refund updated.")
        return _to_expense(pk)


class ExpenseRefundDelete(TreasurerRequiredMixin, View):
    def post(self, request, pk, ref):
        r = get_object_or_404(ExpenseRefund.objects.select_related("bank_transaction"),
                              pk=ref, expense_id=pk)
        credit = r.bank_transaction
        if block_if_locked(request, r.date) or (
                credit and block_if_locked(request, credit.date)):
            return _to_expense(pk)
        with db_tx.atomic():
            r.delete()
        _review_capital_cost(request, r.expense)
        messages.success(request, "Refund removed." + (
            " Its bank credit is back in the review queue." if credit else ""))
        return _to_expense(pk)


class RefundFromBankView(AllocateRequiredMixin, View):
    """A credit in the review queue that is money coming back, not giving:
    choose the refund or the expense it belongs to."""

    def _credit(self, pk):
        return get_object_or_404(svc.available_credits(), pk=pk)

    def get(self, request, txn):
        credit = self._credit(txn)
        q = (request.GET.get("q") or "").strip()
        expenses = list(svc.refundable_expenses(credit.amount, credit.date, q)[:200])
        # whoever sent the money back is often whoever was paid
        names = {w for w in (credit.payer_name or "").lower().split() if len(w) > 2}
        for e in expenses:
            words = set(f"{e.claimant} {e.payee}".lower().split())
            e.name_match = len(names & words) >= min(2, len(names) or 9)
        expenses.sort(key=lambda e: not e.name_match)       # stable: newest first
        return render(request, "cashbook/refund_from_bank.html", {
            "txn": credit, "q": q, "expenses": expenses[:30],
            "refunds": svc.matching_refunds(credit)[:10],
            "recent_days": svc.RECENT_DAYS})

    def post(self, request, txn):
        credit = self._credit(txn)
        if block_if_locked(request, credit.date):
            return redirect("queue")
        refund = expense = None
        if (request.POST.get("refund") or "").isdigit():
            refund = get_object_or_404(ExpenseRefund, pk=request.POST["refund"])
            if block_if_locked(request, refund.date):
                return redirect("queue")
        elif (request.POST.get("expense") or "").isdigit():
            expense = get_object_or_404(Expense, pk=request.POST["expense"])
        else:
            messages.error(request, "Choose the expense this money came back from.")
            return redirect("refund_from_bank", txn=txn)
        try:
            refund = svc.link_credit(credit, request.user, refund=refund, expense=expense)
        except ValidationError as exc:
            _errors(request, exc)
            return redirect("refund_from_bank", txn=txn)
        _review_capital_cost(request, refund.expense)
        messages.success(request, f"{refund.amount:,.2f} recorded as a refund on "
                                  f"“{refund.expense.description}”, not as giving.")
        return redirect("queue")
