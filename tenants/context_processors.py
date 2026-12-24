def church(request):
    """The church being served, for the TRAINING banner (multi-church mode)."""
    from tenants.context import current
    ch = current()
    training = ch if ch is not None and ch.is_training else None
    out = {"CURRENT_CHURCH": ch, "TRAINING_CHURCH": training,
           "can_reset_training": False}
    if training is not None:
        from tenants.views import may_reset_training
        out["can_reset_training"] = may_reset_training(getattr(request, "user", None))
    return out


def licence(request):
    """The licence banner: a trial countdown and the grace and read-only
    notices for office users, the ending-soon notice for the treasurer."""
    from tenants import licensing
    info = licensing.current()
    if info.unlimited:
        # no licence to show: KWS's menu stays exactly as it was
        return {"LICENCE_BANNER": None, "LICENCE_LIMITED": False}
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return {"LICENCE_BANNER": None, "LICENCE_LIMITED": True}
    from core.roles import is_staff_role, is_treasurer
    office = user.is_superuser or is_staff_role(user)
    treasurer = user.is_superuser or is_treasurer(user)
    if not office:
        return {"LICENCE_BANNER": None, "LICENCE_LIMITED": True}
    state = info.state()
    days = info.days_left()
    end = info.end
    when = end.strftime("%-d %b %Y") if end else ""
    text, tone = None, "info"
    if info.problem:
        text, tone = ("Treasury is read-only: its licence file could not be "
                      "checked. " + info.problem), "danger"
    elif state == licensing.TRIAL:
        text = (f"Trial of the {info.plan_name} plan: {days} day"
                f"{'s' if days != 1 else ''} left, until {when}.")
    elif state == licensing.EXPIRING and treasurer:
        text, tone = f"Your licence ends on {when}.", "warn"
        number = _renewal_invoice_number()
        text += (f" Invoice {number} is ready." if number else " Renew it on Plan and billing.")
    elif state == licensing.GRACE:
        grace_end = info.milestones()["grace_ends"].strftime("%-d %b %Y")
        text, tone = (f"This church's licence ended on {when}. Everything works "
                      f"until {grace_end}; after that Treasury becomes read-only "
                      f"until it is renewed."), "warn"
    elif state == licensing.READONLY:
        text, tone = (f"This church's licence ended on {when}, so Treasury is "
                      f"read-only: every page and report opens, but nothing can be "
                      f"added or changed until it is renewed."), "danger"
    if not text:
        return {"LICENCE_BANNER": None, "LICENCE_LIMITED": True}
    return {"LICENCE_BANNER": {"text": text, "tone": tone, "state": state,
                               "link": treasurer}, "LICENCE_LIMITED": True}


def _renewal_invoice_number():
    """The open renewal invoice of the church being served, for the banner."""
    try:
        from billing.models import Invoice
        from tenants import context
        church = context.current()
        if church is None or church.is_training:
            return None
        inv = (Invoice.objects.using("control")
               .filter(church=church, kind=Invoice.RENEWAL,
                       status__in=(Invoice.SENT, Invoice.PART_PAID))
               .order_by("-issue_date").first())
        return inv.number if inv else None
    except Exception:  # noqa: BLE001 - a banner never breaks a page
        return None
