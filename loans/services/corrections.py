"""Prevent generic giving/expense workflows from breaking a linked loan.

A source document is one leg of a loan event, not free-standing income or
expenditure. Amount/fund/date changes need to be an explicit correction of
that event. In particular neither half of a conversion/write-off can be
corrected independently, and a petty-cash receipt has a separate float leg.
"""
from django.db.models import Q

from loans.models import Loan, LoanTransaction


def transaction_event(txn):
    if not txn.pk:
        return None
    return (LoanTransaction.objects.filter(
        Q(receipt_transaction_id=txn.pk) | Q(income_transaction_id=txn.pk))
        .select_related("loan").first())


def expense_event(expense):
    if not expense.pk:
        return None
    return (LoanTransaction.objects.filter(expense_id=expense.pk)
            .select_related("loan").first())


def transaction_edit_refusal(txn, changed_fields):
    protected = {"date", "channel", "direction", "department", "dev_group", "member",
                 "amount", "allocation_status", "manual_receipt"}
    if not protected.intersection(changed_fields):
        return None
    return transaction_reclassification_refusal(txn)


def transaction_reclassification_refusal(txn):
    event = transaction_event(txn)
    if event is None:
        return None
    return (f"This entry belongs to loan {event.loan.number}. Do not split, delete, "
            "or reallocate a loan document as giving. Correct the loan's recorded "
            "transactions together; a standalone edit would make its balance disagree.")


def transaction_reverse_refusal(txn):
    event = transaction_event(txn)
    if event is None:
        return None
    if event.kind != LoanTransaction.Kind.RECEIPT or event.petty_topup_id:
        return (f"This entry belongs to loan {event.loan.number} and has another "
                "linked accounting leg. Reversing it alone would break the loan or "
                "petty-cash balance; both legs must be corrected together.")
    from django.db import connection
    loan = (Loan.objects.select_for_update().get(pk=event.loan_id)
            if connection.in_atomic_block else event.loan)
    if event.effective and loan.principal_available(event.date) < event.amount:
        return (f"Loan {event.loan.number} has already settled part of this receipt. "
                "Correct the settlements first so reversing the receipt cannot leave "
                "a negative principal.")
    return None


def expense_edit_refusal(expense, changed_fields):
    protected = {"date", "department", "amount", "category", "expenditure_type",
                 "capitalized_asset", "method", "paid_from_petty_cash", "charge"}
    if not protected.intersection(changed_fields):
        return None
    event = expense_event(expense)
    if event is None:
        return None
    return (f"This voucher belongs to loan {event.loan.number}. Correct the original "
            "loan event instead of editing its amount, date, fund or accounting fields.")


def expense_decision_refusal(expense, action):
    """Refuse independent paired-leg mutations and pending over-repayments.

    The cashbook decision paths already hold a transaction while checking and
    saving; share the loan row lock that the loan service uses for new entries.
    """
    event = expense_event(expense)
    if event is None:
        return None
    if action == "delete":
        return (f"This voucher belongs to loan {event.loan.number}. Keep the loan's "
                "audit trail; reject an incorrect repayment or interest voucher instead.")
    if action == "reject" and event.kind in (LoanTransaction.Kind.CONVERSION,
                                             LoanTransaction.Kind.WRITE_OFF):
        return (f"This voucher is one half of a retirement of loan {event.loan.number}. "
                "Both accounting legs must be corrected together.")
    if action in ("approve", "pay") and event.kind == LoanTransaction.Kind.PRINCIPAL:
        from cashbook.models import Expense
        if expense.status not in (Expense.Status.APPROVED, Expense.Status.PAID):
            loan = Loan.objects.select_for_update().get(pk=event.loan_id)
            if expense.amount > loan.principal_available(event.date):
                return (f"This would repay more than the outstanding principal of loan "
                        f"{loan.number}. Correct the payment first.")
    return None
