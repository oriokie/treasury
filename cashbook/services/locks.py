"""Serialise checks against balances that are computed, not stored.

Usage::

    with petty_float_lock():
        refusal = _petty_float_refusal(on, amount, charge)
        if refusal:
            ...            # nothing written; the lock is released
        else:
            StaffAdvance.objects.create(...)

The block is one database transaction. The lock row is taken with
``SELECT ... FOR UPDATE`` as the transaction's FIRST statement, which matters on
MySQL/InnoDB (REPEATABLE READ): the snapshot that later reads see is only fixed
at the first plain read, so taking the lock first guarantees the balance read
inside the block already includes anything a competing request committed while
this one waited. Call it before reading the balance, never after.

On SQLite ``FOR UPDATE`` is ignored, but SQLite serialises writers anyway, so
the behaviour is the same for a single-server install.
"""
from contextlib import contextmanager

from django.db import transaction

PETTY_FLOAT = "petty_cash_float"


@contextmanager
def balance_lock(name):
    from cashbook.models import BalanceLock
    with transaction.atomic():
        BalanceLock.objects.select_for_update().get_or_create(name=name)
        yield


def petty_float_lock():
    """Hold the petty-cash float steady while a disbursement is checked and
    recorded."""
    return balance_lock(PETTY_FLOAT)
