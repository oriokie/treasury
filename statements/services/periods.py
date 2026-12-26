"""Guard bank postings and the entries they can change in another month."""
from django.core.exceptions import ValidationError

from core.models import blocked_reasons


class LockedBankPeriod(ValidationError):
    """A bank operation would change a locked accounting month."""


def require_open_periods(*dates):
    # A counted Sabbath can still receive bank lines on a later open Sabbath.
    # Accounting dates themselves must always stay in an open period.
    blocked = blocked_reasons(dates, check_sabbath=False)
    for day in dates:
        if day in blocked:
            raise LockedBankPeriod(blocked[day])
