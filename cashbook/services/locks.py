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

On SQLite ``FOR UPDATE`` is ignored, and a read alone takes no write lock:
two requests could both read the float, and the second to write would fail
with "database is locked" instead of waiting and re-checking. So on SQLite
the lock row is *written* as the first statement, which takes SQLite's write
lock straight away; a competing request then waits at that same point (up to
the connection timeout) and reads the balance only once the first has
committed.
"""
from contextlib import contextmanager

from django.db import transaction

PETTY_FLOAT = "petty_cash_float"


@contextmanager
def balance_lock(name):
    from cashbook.models import BalanceLock
    with transaction.atomic():
        conn = transaction.get_connection()
        if conn.vendor == "sqlite":
            # A write, not a read: it takes the write lock now.
            if not BalanceLock.objects.filter(name=name).update(name=name):
                BalanceLock.objects.get_or_create(name=name)
        else:
            BalanceLock.objects.select_for_update().get_or_create(name=name)
        yield


def petty_float_lock():
    """Hold the petty-cash float steady while a disbursement is checked and
    recorded."""
    return balance_lock(PETTY_FLOAT)
