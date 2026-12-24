"""What a licence costs: invoice lines from the plan price, add-on modules,
extra office users and the training copy, then VAT as the settings say."""
import datetime as dt
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from tenants import licensing

ZERO = Decimal("0.00")
CENT = Decimal("0.01")


def money(value):
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Line:
    kind: str
    description: str
    amount: Decimal
    quantity: Decimal = Decimal("1")
    unit_price: Decimal = ZERO
    module_key: str = ""
    period_start: dt.date = None
    period_end: dt.date = None


def _fmt(day):
    return day.strftime("%-d %b %Y") if day else ""


def term_label(term):
    return {"monthly": "monthly", "annual": "annual"}.get(term, term)


def renewal_term(lic, settings):
    if lic.term in ("monthly", "annual"):
        return lic.term
    return settings.default_term or "annual"


def plan_price(lic, term):
    """The agreed price for a term: the licence's own price when it has one
    (a negotiated deal), otherwise the plan's current price."""
    if lic.price and lic.price > 0 and lic.term == term:
        return money(lic.price)
    return money(licensing.term_price(lic.plan, term))


def term_lines(lic, term, start, end, settings, factor=Decimal("1"), only=None):
    """Lines for one term of a licence. ``factor`` prorates them (a change
    mid-term); ``only`` limits them to some kinds or modules."""
    period = f"{_fmt(start)} to {_fmt(end)}"
    lines = []
    plan = lic.plan
    plan_modules = set(plan.modules or ()) if plan else set()
    if only is None:
        name = plan.name if plan else "Custom"
        price = plan_price(lic, term)
        lines.append(Line("plan", f"{name} plan, {term_label(term)}: {period}",
                          money(price * factor), unit_price=price,
                          period_start=start, period_end=end))
    from core.modules import BY_KEY
    keys = set(lic.modules or ())
    if only is None:
        keys -= set(lic.remove_at_renewal or ())   # leaving at this renewal
    if only is not None:
        keys |= set(only.get("modules", ()))       # being added now
    for key in sorted(keys):
        if key in plan_modules:
            continue
        if only is not None and key not in only.get("modules", ()):
            continue
        price = settings.module_price(key, term)
        label = BY_KEY[key].label if key in BY_KEY else key
        lines.append(Line("module", f"{label} module (add-on): {period}",
                          money(price * factor), unit_price=price, module_key=key,
                          period_start=start, period_end=end))
    extra = 0
    if lic.staff_user_limit is not None and plan and plan.staff_user_limit is not None:
        extra = max(0, lic.staff_user_limit - plan.staff_user_limit)
    if only is not None:
        extra = only.get("staff", 0)
    if extra:
        unit = money(settings.extra_staff_annual if term == "annual"
                     else settings.extra_staff_monthly)
        lines.append(Line("staff", f"{extra} extra office user{'s' if extra != 1 else ''}: "
                          f"{period}", money(unit * extra * factor),
                          quantity=Decimal(extra), unit_price=unit,
                          period_start=start, period_end=end))
    wants_training = lic.includes_training and not (plan and plan.includes_training)
    if only is not None:
        wants_training = only.get("training", False)
    if wants_training:
        unit = money(settings.training_annual if term == "annual" else settings.training_monthly)
        lines.append(Line("training", f"Training copy: {period}", money(unit * factor),
                          unit_price=unit, period_start=start, period_end=end))
    return lines


def renewal_period(lic, term, today=None):
    """The term a renewal invoice covers: from the day after the paid end."""
    start = (lic.ends_on + dt.timedelta(days=1)) if lic.ends_on else (today or dt.date.today())
    return start, licensing._add_term(start, term)


def totals(amounts, settings_or_invoice):
    """(subtotal before VAT, VAT, total) for line amounts, as the VAT
    settings say. Rounded to the cent once, on the whole invoice."""
    s = settings_or_invoice
    gross = money(sum((Decimal(a) for a in amounts), ZERO))
    if not s.vat_enabled or not s.vat_rate:
        return gross, ZERO, gross
    rate = Decimal(s.vat_rate)
    if s.prices_include_vat:
        vat = money(gross * rate / (Decimal("100") + rate))
        return gross - vat, vat, gross
    vat = money(gross * rate / Decimal("100"))
    return gross, vat, gross + vat


def proration(start, end, today):
    """(factor, days left, days in term) for the rest of a term from today."""
    days = (end - start).days + 1
    left = max(0, (end - max(today, start)).days + 1)
    if days <= 0:
        return Decimal("0"), 0, 0
    return (Decimal(left) / Decimal(days)), left, days
