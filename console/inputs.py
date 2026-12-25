"""Strict amount and count entry for platform forms."""
import re
from decimal import Decimal


def amount(text, *, digits=12):
    """Accept 1234.50 or 1,234.50, never round or guess malformed grouping."""
    text = (text or "").strip()
    if not re.fullmatch(r"(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{0,2})?|\.[0-9]{1,2})", text):
        raise ValueError("Use a nonnegative amount with up to two decimal places.")
    value = Decimal(text.replace(",", ""))
    if value >= 10 ** (digits - 2):
        raise ValueError("The amount is too large.")
    return value


def count(text, label, *, minimum=0, maximum=2147483647):
    text = (text or "").strip()
    if not (text.isascii() and text.isdecimal() and len(text) <= 10
            and minimum <= int(text) <= maximum):
        raise ValueError(f"{label} must be a whole number from {minimum} to {maximum}.")
    return int(text)
