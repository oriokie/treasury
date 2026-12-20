from decimal import Decimal
from django import template

register = template.Library()


# --- central money formatting -------------------------------------------------
# The single place money is turned into a display string. Replaces the
# `{{ x|floatformat:N|intcomma }}` pattern that was scattered across ~167
# templates. `money` is a byte-identical drop-in for that pattern (verified
# against Django's own floatformat+intcomma over a battery of values), so
# migrating a template changes nothing a user sees — it just centralises the
# rule so decimals, rounding, grouping and blank-handling live in one place.
#
# This is display only: it never computes a figure, so it does not touch the
# Financial Metrics Registry. Output is plain text (a real minus sign, real
# parentheses) so it survives the Word-HTML and PNG-table export paths, which
# read rendered text rather than re-running CSS.
import decimal as _decimal


def _to_decimal(value):
    """Coerce a template value to Decimal, or None if it isn't a number.
    Mirrors what floatformat accepts (Decimal, int, float, numeric str)."""
    if value is None or value == "":
        return None
    if isinstance(value, _decimal.Decimal):
        return value
    try:
        return _decimal.Decimal(str(value))
    except (_decimal.InvalidOperation, ValueError, TypeError):
        return None


def _grouped(dec, places):
    """Format a non-negative Decimal with thousands separators and exactly
    `places` decimals, rounding half-up — matching floatformat:N|intcomma."""
    q = _decimal.Decimal(1).scaleb(-places) if places else _decimal.Decimal(1)
    dec = dec.quantize(q, rounding=_decimal.ROUND_HALF_UP)
    sign, digits, exp = dec.as_tuple()
    s = f"{dec:.{places}f}"
    intpart, _, frac = s.partition(".")
    intpart = f"{int(intpart):,}"
    return f"{intpart}.{frac}" if places else intpart


@register.filter
def money(value, places=2):
    """Format money for display: thousands separators, fixed decimals, a real
    leading minus for negatives, and an em dash for blank/non-numeric values.

    `{{ x|money }}`  -> "1,234.50"   (2 dp, the default)
    `{{ x|money:0 }}` -> "1,235"      (0 dp)
    `{{ None|money }}` -> "—"

    Drop-in for `{{ x|floatformat:2|intcomma }}` and
    `{{ x|floatformat:0|intcomma }}`.

    Honours the reader's "negative figures" preference: a treasurer who has
    chosen accounting style gets "(1,234.50)" here without every one of the
    several hundred templates that call this filter having to be changed. Use
    `money_acct` where the accounting convention is required regardless of who
    is looking — a statutory statement, say — and `money_plain` where a minus
    sign is required regardless.
    """
    from core.numberstyle import negatives_style
    return _money(value, places, accounting=negatives_style() == "PARENS")


@register.filter
def money_plain(value, places=2):
    """Always a minus sign, whatever the reader prefers.

    For the few places where parentheses would be wrong or ambiguous — a
    variance shown beside a signed chart axis, or a figure being copied into
    something that parses it back."""
    return _money(value, places, accounting=False)


@register.filter
def money_acct(value, places=2):
    """Accounting presentation: negatives in parentheses instead of a minus,
    e.g. -1234.5 -> "(1,234.50)". The parentheses are real characters (not a
    CSS effect), so they survive Word and PNG exports. Pair with the `.num`
    cell class — reports tint parenthesised figures via the existing
    `is_negative` styling. Blank/non-numeric -> em dash."""
    return _money(value, places, accounting=True)


def _money(value, places, accounting):
    try:
        places = int(places)
    except (TypeError, ValueError):
        places = 2
    dec = _to_decimal(value)
    if dec is None:
        return "—"
    body = _grouped(abs(dec), places)
    # a value that rounds to zero is neither negative nor parenthesised
    zero = _grouped(_decimal.Decimal(0), places)
    if dec < 0 and body != zero:
        return f"({body})" if accounting else f"-{body}"
    return body


@register.filter
def get_item(d, key):
    """Look up a dict value by variable key in templates."""
    try:
        return d.get(key)
    except AttributeError:
        return None


@register.filter
def acct0(value):
    """Whole currency in accounting style, with a dash for zero — the style of
    a printed budget table, where a column of zeros hides the figures that matter."""
    try:
        if value is None or Decimal(str(value)) == 0:
            return "–"
    except Exception:  # noqa: BLE001
        return value
    return money_acct(value, 0)


@register.filter
def index(seq, i):
    """Item ``i`` of a list in templates (``months|index:forloop.counter0``)."""
    try:
        return seq[int(i)]
    except (IndexError, TypeError, ValueError, KeyError):
        return ""


@register.filter
def in_names(name, names):
    """Exact membership in a space-separated list of names.

    ``{% if f.name in 'amount date' %}`` is Django's ``in`` against a STRING,
    so it is a substring test: a field called ``at`` or ``e d`` would match by
    accident (recommendation #127a-i). ``{% if f.name|in_names:'amount date' %}``
    splits on whitespace and compares whole names."""
    return str(name) in str(names or "").split()


@register.filter
def pct_width(value):
    """Clamp a percentage to 0..100 for progress bars."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, v))


@register.filter
def pct_of_12(value):
    """Turn a 12-column grid width into a flex-basis percentage (6 -> 50)."""
    try:
        w = int(value)
    except (TypeError, ValueError):
        return 100
    w = max(1, min(12, w))
    return round(w / 12 * 100)


@register.filter
def sentence_fund(name):
    """Display a fund/department/member name in a readable case instead of the
    ALL CAPS many were originally entered in. Short all-caps tokens (<=4
    letters — AMM, AWM, LCB, PF, SDA...) are kept as acronyms; longer words
    are turned into ordinary Sentence Case. Leaves already-mixed-case names
    untouched. Underscores become spaces (e.g. "AMM_CHOIR" -> "AMM Choir")."""
    if not name:
        return name
    s = str(name)
    if s != s.upper():
        return s   # already has lowercase somewhere -> leave as authored
    words = s.replace("_", " ").split()
    out = []
    for w in words:
        core = w.strip("()/.-")
        if core.isalpha() and len(core) <= 4:
            out.append(w)               # short acronym -> keep upper
        else:
            out.append(w.capitalize())
    return " ".join(out)


@register.filter
def abs_val(value):
    """Absolute value of a number, for rendering signed movement deltas where
    the sign/arrow is shown separately (e.g. '▲ 1,234' vs '▼ 1,234')."""
    try:
        return abs(float(value))
    except (TypeError, ValueError):
        return value


@register.filter
def is_negative(value):
    """True where a cell's value is a negative number; safely False for
    blanks, text and None — used by the report engine to tint negative
    figures without erroring on mixed-type cells."""
    try:
        return float(value) < 0
    except (TypeError, ValueError):
        return False


@register.simple_tag
def portal_claim_open():
    """Whether the sign-in page offers members a way to open their own portal
    login (D2): the setting is on and SMS can actually be sent."""
    try:
        from benevolent.services.portal_claim import enabled
        return enabled()
    except Exception:  # noqa: BLE001 — the sign-in page must always render
        return False


@register.simple_tag(name="report_url")
def report_url_tag(name, *args, **query):
    """``{% report_url 'report_fund' dept.id start=s %}``: the report a
    (possibly retired) URL name now shows, linked directly rather than
    through the retired page's redirect."""
    from reports.legacy_redirects import report_url
    return report_url(name, *args, **query)


@register.filter
def css_str(value):
    """Text for inside a double-quoted CSS string (e.g. the printed page's
    margin boxes): quotes, backslashes, line breaks and "<" become CSS escapes,
    so a title like “Treasurer's Report” prints as written and no text can
    close the <style> element."""
    from django.utils.safestring import mark_safe
    out = []
    for ch in "" if value is None else str(value):
        if ch in '"\\<>&\'' or ord(ch) < 32:
            out.append("\\%x " % ord(ch))
        else:
            out.append(ch)
    return mark_safe("".join(out))
