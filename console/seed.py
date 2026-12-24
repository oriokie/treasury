"""Starter data for a new church's database: roles, a standard set of SDA
church funds with the 50/50 split offerings, the reference rules that sort
M-Pesa and bank narrations into them, and the chart of accounts.

Runs inside tenants.context.use(church), once, right after the migrations.
Everything is get_or_create, so running it again changes nothing.
"""
from decimal import Decimal

from django.contrib.auth.models import Group
from django.db import transaction


def starter_data(church_name, field_name="", site_url=""):
    from core.models import SiteConfig
    from core.roles import ALL_ROLES
    from core.management.commands.seed_demo import (FUNDS, RULES, SPLIT_FUNDS,
                                                     SPLIT_RULES, SUBGROUPS)
    from departments.models import Department
    from giving.models import AllocationRule, SplitComponent, SplitFund
    from giving.services.allocation import normalize_reference
    from ledger.services import posting

    counts = {}
    with transaction.atomic():
        cfg = SiteConfig.get()
        cfg.church_name = church_name[:120]
        if field_name:
            cfg.field_name = field_name[:120]
        if site_url:
            cfg.site_base_url = site_url[:200]
        cfg.setup_pending = True
        cfg.save()

        for name in ALL_ROLES:
            Group.objects.get_or_create(name=name)

        funds = {}
        for name, ftype, cat, opening in FUNDS:
            funds[name], _ = Department.objects.get_or_create(
                name=name, defaults=dict(fund_type=ftype, category=cat,
                                         opening_balance=Decimal(opening)))
        for name, parent_name, opening in SUBGROUPS:
            parent = funds[parent_name]
            funds[name], _ = Department.objects.get_or_create(
                name=name, defaults=dict(parent=parent, category=parent.category,
                                         opening_balance=Decimal(opening)))
        counts["funds"] = len(funds)

        splits = {}
        for sf_name, parts in SPLIT_FUNDS.items():
            sf, _ = SplitFund.objects.get_or_create(name=sf_name)
            for fund_name, pct in parts:
                SplitComponent.objects.get_or_create(
                    split_fund=sf, department=funds[fund_name],
                    defaults=dict(percent=Decimal(pct)))
                half = funds[fund_name]
                if half.selectable:
                    half.selectable = False
                    half.save(update_fields=["selectable"])
            splits[sf_name] = sf
        counts["split_funds"] = len(splits)

        rules = 0
        for ref, fund_name in RULES.items():
            rules += AllocationRule.objects.get_or_create(
                reference=normalize_reference(ref),
                defaults=dict(department=funds[fund_name],
                              source=AllocationRule.Source.SEED))[1]
        for ref, sf_name in SPLIT_RULES.items():
            rules += AllocationRule.objects.get_or_create(
                reference=normalize_reference(ref),
                defaults=dict(split_fund=splits[sf_name],
                              source=AllocationRule.Source.SEED))[1]
        counts["rules"] = rules
    posting.ensure_chart()
    return counts


def first_treasurer(full_name, email, phone=""):
    """The church's first office user: a Treasurer with no password yet. They
    choose one from the setup link. The username is the email's first part."""
    from django.contrib.auth.models import User
    from accounts.models import UserProfile, log_user_admin_action
    from core.roles import TREASURER

    base = (email.split("@")[0] or "treasurer").lower()
    base = "".join(c for c in base if c.isalnum() or c in "._-")[:30] or "treasurer"
    username, n = base, 1
    while User.objects.filter(username=username).exists():
        n += 1
        username = f"{base}{n}"
    first, _, last = full_name.strip().partition(" ")
    user = User(username=username, email=email, first_name=first[:150],
                last_name=last[:150])
    user.set_unusable_password()
    user.save()
    user.groups.set([Group.objects.get_or_create(name=TREASURER)[0]])
    profile = UserProfile.for_user(user)
    if phone and hasattr(profile, "phone"):
        profile.phone = phone
        profile.save(update_fields=["phone"])
    log_user_admin_action(None, user, "CREATED",
                          detail="First treasurer, set up by the Treasury platform")
    return user


def setup_link(user, host):
    """A one-time link for ``user`` to choose a password: the app's own
    password reset page, valid for PASSWORD_RESET_TIMEOUT."""
    from django.contrib.auth.tokens import default_token_generator
    from django.urls import reverse
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    path = reverse("password_reset_confirm", kwargs={"uidb64": uid, "token": token})
    return f"https://{host}{path}"
