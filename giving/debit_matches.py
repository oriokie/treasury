"""Manual debit matching. A registered payment is one choice, even with several vouchers."""
from decimal import Decimal

from django.db.models import Prefetch, Q
from django.db.models.functions import Coalesce

from cashbook.models import Expense, PaymentInstrument
from statements.services.reconcile import _cheque_numbers, _narration, _voucher_number


def same_bank(debit, payment):
    return not (debit.bank_account_id and payment.bank_account_id
                and debit.bank_account_id != payment.bank_account_id)


def matches(debit, query=""):
    """Rank exact totals before recent partials. Never guess a subset of unrelated vouchers."""
    numbers = _cheque_numbers(_narration(debit))
    candidates = []
    eligible = Expense.objects.filter(
        bank_transaction=None, status__in=(Expense.Status.APPROVED, Expense.Status.PAID))
    live = PaymentInstrument.objects.filter(
        status__in=(*PaymentInstrument.OUTSTANDING_STATES, PaymentInstrument.Status.CLEARED))
    payments = live.filter(bank_transaction=None, expense__isnull=False, amount__lte=debit.amount)
    if debit.bank_account_id:
        payments = payments.filter(Q(bank_account=None) | Q(bank_account_id=debit.bank_account_id))
    single = (eligible.exclude(payments__in=live).exclude(covering_payments__in=live)
              .filter(amount__lte=debit.amount))
    if query:
        search = (Q(description__icontains=query) | Q(voucher_no__icontains=query)
                  | Q(payee__icontains=query) | Q(claimant__icontains=query)
                  | Q(department__name__icontains=query))
        value = query.replace(",", "")
        amount = None
        if value.replace(".", "", 1).isdecimal() and len(value) <= 13:
            amount = Decimal(value)
            search |= Q(amount=amount)
        found = eligible.filter(search)
        single = single.filter(search)
        criterion = (Q(instrument_number__icontains=query) | Q(payee__icontains=query)
                     | Q(expense__in=found) | Q(extra_expenses__in=found))
        if amount is not None:
            criterion |= Q(amount=amount)
        if query.isdecimal() and query.startswith("0"):
            criterion |= Q(instrument_number=query.lstrip("0") or "0")
        payments = payments.filter(criterion).distinct()

    def add(expenses, amount, date, method, number="", payee=""):
        exact = amount == debit.amount
        cheque = method == "CHEQUE"
        numbered = exact and cheque and (
            (number.lstrip("0") or "0") in numbers if number else
            any(_voucher_number(e) in numbers for e in expenses))
        # Use the payment/issue date relative to the bank line, not today's date.
        # A late entry is still available for manual review.
        rank = (not exact, not numbered, date > debit.date,
                abs((debit.date - date).days), not cheque, -expenses[0].pk)
        label = "Cheque number and total" if numbered else "Exact total" if exact else ""
        info = [date.strftime("%d %b %Y"), method.title(), number, payee]
        lines = [" · ".join(filter(None, [
            e.voucher_no, e.description, e.department.name,
            e.payee or e.claimant, e.get_status_display(),
            f"{e.amount:,.2f}" if len(expenses) > 1 else ""])) for e in expenses]
        candidates.append((rank, dict(ids=[e.pk for e in expenses], amount=amount,
                                     label=label, detail=" · ".join(filter(None, info)), lines=lines)))

    # The recent fallback is bounded independently so a busy month cannot hide
    # an older exact match. A search runs across the complete unmatched register.
    def pool(qs):
        yield from qs.filter(amount=debit.amount)
        yield from qs.filter(amount__lt=debit.amount).order_by("-match_date", "-pk")[:100]

    payments = (payments.select_related("expense__department")
                .prefetch_related(Prefetch("extra_expenses", queryset=Expense.objects.select_related("department")))
                .annotate(match_date=Coalesce("date_issued", "date_payment", "expense__paid_date", "expense__date")))
    for payment in pool(payments):
        expenses = payment.all_expenses
        if (payment.status in PaymentInstrument.OUTSTANDING_STATES
                and (not payment.date_issued or payment.date_issued > debit.date)):
            continue
        if (any(e.bank_transaction_id or e.status not in (Expense.Status.APPROVED, Expense.Status.PAID)
                for e in expenses)
                or sum(e.amount for e in expenses) != payment.amount):
            continue
        add(expenses, payment.amount, payment.match_date, payment.method,
            payment.instrument_number, payment.payee)
    single = single.select_related("department").annotate(match_date=Coalesce("paid_date", "date"))
    for expense in pool(single):
        add([expense], expense.amount, expense.match_date, expense.method)
    candidates.sort(key=lambda item: item[0])
    return [data for _, data in candidates]


def valid_payment_selection(debit, expenses):
    """Reject a partial register payment or a different bank, including stale form posts."""
    chosen = {e.pk for e in expenses}
    linked = PaymentInstrument.objects.filter(
        Q(expense_id__in=chosen) | Q(extra_expenses__pk__in=chosen),
        status__in=(*PaymentInstrument.OUTSTANDING_STATES, PaymentInstrument.Status.CLEARED))
    payments = (PaymentInstrument.objects.select_for_update().filter(pk__in=linked.values("pk"))
                .order_by("pk").prefetch_related("extra_expenses"))
    used = set()
    amounts = {e.pk: e.amount for e in expenses}
    for payment in payments:
        ids = {e.pk for e in payment.extra_expenses.all()}
        if payment.expense_id:
            ids.add(payment.expense_id)
        if (payment.bank_transaction_id or not same_bank(debit, payment)
                or ids & used or not ids.issubset(chosen)
                or sum(amounts[i] for i in ids) != payment.amount):
            return False
        used.update(ids)
    return True
