"""Context for the actions panels of registry reports: the forms and links
for work done from a report (remit and pay, email leaders, set the opening
bank balance, copy a budget forward). Figures never come from here; each
action posts to its own existing view, which does the work and its own
permission check.
"""
from reports import registry_common as rc


def remit(request, rendered):
    from statements.models import BankAccount
    return {"bank_accounts": BankAccount.objects.all()}


def dev_groups(request, rendered):
    return {"unassigned": rendered.context.metric("dev_unassigned")}


def dev_group_members(request, rendered):
    return {"group": rc.group_of(rendered.filters)}


def fund(request, rendered):
    return {"fund": rc.fund_of(rendered.filters)}


def budget_estimates(request, rendered):
    from departments.models import BudgetYear
    year = (rendered.context.start.year if rendered.context.start else None)
    if year is None:
        return {}
    nby = BudgetYear.objects.filter(year=year + 1).first()
    return {"year": year, "next_year": year + 1,
            "next_approved": bool(nby and nby.is_approved)}


def bank_position(request, rendered):
    from core import roles
    from core.forms import opening_cash_locked
    data = dict(rendered.context.metric("bank_position_report"))
    data["opening_locked"] = not data["opening_configured"] and opening_cash_locked()
    data["can_set_opening"] = roles.is_treasurer(request.user) and not data["opening_locked"]
    return data
