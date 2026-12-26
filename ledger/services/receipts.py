"""Which documents own cash postings on the consolidated ledger."""


def postable_receipts():
    """Queryset twin of postable_receipt for rebuild and integrity checks.

    An excluded credit with no fund is the statement counterpart of a
    refund, internal deposit or legacy receipt. An excluded credit *with*
    a fund can represent loan proceeds or a disposal and still posts.
    """
    from giving.models import Transaction
    return (Transaction.objects.confirmed_credits()
            .exclude(amount=0).exclude(is_banking=True)
            .exclude(channel=Transaction.Channel.BANK, manual_receipt=True)
            .exclude(excluded_from_income=True, expense_refund__isnull=False)
            .exclude(excluded_from_income=True, department__isnull=True,
                     loan_receipt__isnull=True))


def postable_receipt(txn):
    """Use the saved source fields without querying ordinary receipts."""
    from giving.models import Transaction
    if (txn.direction != Transaction.Direction.CREDIT or not txn.confirmed
            or txn.is_reversed or txn.is_reversal or txn.is_banking or txn.is_bank_memo
            or not txn.amount):
        return False
    if not txn.excluded_from_income:
        return True
    # Keep atypical credits consistent with the integrity-check queryset.
    return postable_receipts().filter(pk=txn.pk).exists()
