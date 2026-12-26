from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver


def _ready():
    from ledger.services import posting
    return posting.chart_ready()


def _saved_values(instance, update_fields, *related):
    """Partial saves may leave stale or unsaved financial fields in memory.

    Use the stored row and current fund links. Do not mutate the caller's
    instance, which may still have other work in progress.
    """
    if update_fields is None:
        return instance
    return type(instance).objects.select_related(*related).get(pk=instance.pk)


@receiver(post_save, sender="giving.Transaction")
def _txn_saved(sender, instance, **kwargs):
    if _ready():
        from ledger.services import posting
        posting.post_transaction(_saved_values(instance, kwargs.get("update_fields"), "department"))


@receiver(post_save, sender="cashbook.Expense")
def _exp_saved(sender, instance, created=False, **kwargs):
    if _ready():
        from ledger.services import posting
        instance = _saved_values(instance, kwargs.get("update_fields"), "department")
        posting.post_expense(instance)
        # A refund is posted to its expense's fund and account, and only while
        # the expense counts, so it follows every change to the expense.
        # A previously prefetched refund list may no longer be current.
        for ref in (() if created else instance.refunds.order_by()):
            ref.expense = instance
            posting.post_refund(ref)


@receiver(post_delete, sender="giving.Transaction")
def _txn_deleted(sender, instance, **kwargs):
    from ledger.models import JournalEntry
    JournalEntry.objects.filter(source_type="transaction", source_id=instance.pk).delete()


@receiver(post_delete, sender="cashbook.Expense")
def _exp_deleted(sender, instance, **kwargs):
    from ledger.models import JournalEntry
    JournalEntry.objects.filter(source_type="expense", source_id=instance.pk).delete()


@receiver(post_save, sender="cashbook.FundTransfer")
def _transfer_saved(sender, instance, **kwargs):
    if _ready():
        from ledger.services import posting
        posting.post_transfer(_saved_values(instance, kwargs.get("update_fields"), "source", "destination"))


@receiver(post_delete, sender="cashbook.FundTransfer")
def _transfer_deleted(sender, instance, **kwargs):
    from ledger.models import JournalEntry
    JournalEntry.objects.filter(source_type="transfer", source_id=instance.pk).delete()


@receiver(post_save, sender="cashbook.ExpenseRefund")
def _refund_saved(sender, instance, **kwargs):
    if _ready():
        from ledger.services import posting
        # The expense may have changed since this refund was retrieved, even
        # on a full save of the refund itself.
        saved = sender.objects.select_related("expense__department").get(pk=instance.pk)
        posting.post_refund(saved)


@receiver(post_delete, sender="cashbook.ExpenseRefund")
def _refund_deleted(sender, instance, **kwargs):
    from ledger.models import JournalEntry
    JournalEntry.objects.filter(source_type="refund", source_id=instance.pk).delete()
