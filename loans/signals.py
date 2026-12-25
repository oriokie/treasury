from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver


@receiver(post_save, sender="loans.LoanNarrationPattern")
@receiver(post_delete, sender="loans.LoanNarrationPattern")
def _pattern_changed(sender, **kwargs):
    from loans.services.narration import clear_pattern_cache
    clear_pattern_cache()


@receiver(post_save, sender="giving.Transaction")
def _loan_receipt_status_changed(sender, instance, created=False, **kwargs):
    # The loan service creates its index after creating the source document.
    # A later reversal or confirmation has to refresh the loan's derived
    # status immediately, rather than waiting until someone opens its detail.
    if created or not (instance.excluded_from_income or (instance.reference or "").startswith("LOAN ")):
        return
    from .services.corrections import transaction_event
    event = transaction_event(instance)
    if event is not None:
        event.loan.refresh_status()


@receiver(post_save, sender="cashbook.Expense")
def _loan_expense_status_changed(sender, instance, created=False, **kwargs):
    if created or instance.category not in ("LOAN_REPAYMENT", "LOAN_INTEREST"):
        return
    from .services.corrections import expense_event
    event = expense_event(instance)
    if event is not None:
        event.loan.refresh_status()
