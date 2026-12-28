"""Year-specific reporting groups for real funds, independent of the chart of accounts."""
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.db import transaction, IntegrityError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.views import View

from accounts.forms import StyledFormMixin
from core import roles
from core.models import YearEndClose
from core.permissions import TreasurerRequiredMixin
from core.rights import has_right
from .models import Budget, BudgetAccount, BudgetYear, Department


def account_sections(year, rows, fund_key, fields):
    """Place each budget row once. Derive subtotals after calculating church totals."""
    accounts = BudgetAccount.objects.filter(year=year)
    sections = {a.pk: {"account": a, "rows": []} for a in accounts}
    if not sections:
        return rows
    members = dict(Budget.objects.filter(year=year, account_id__in=sections)
                   .values_list("department_id", "account_id"))
    remaining = []
    for row in rows:
        section = sections.get(members.get(row[fund_key].pk))
        if section:
            section["rows"].append(row)
        else:
            remaining.append(row)
    for section in sections.values():
        for key in fields:
            section[key] = sum((r[key] for r in section["rows"]), Decimal(0))
    display = []
    for section in sections.values():
        display.append(section)
        display.extend(dict(row, under_account=True) for row in section["rows"])
    return display + remaining


def locked(year):
    return (BudgetYear.objects.filter(year=year, status=BudgetYear.Status.APPROVED).exists()
            or YearEndClose.objects.filter(year=year).exists())


def available(year, account):
    assigned = Budget.objects.filter(year=year, account__isnull=False)
    if account.pk:
        assigned = assigned.exclude(account=account)
    return (Department.objects.filter(active=True, parent=None, budget_under=None)
            .exclude(pk__in=assigned.values("department_id")).order_by("name"))


class AccountForm(StyledFormMixin, forms.Form):
    name = forms.CharField(label="Budget account name", max_length=80)
    funds = forms.ModelMultipleChoiceField(
        label="Real funds to show under this account", required=False,
        queryset=Department.objects.none(), widget=forms.CheckboxSelectMultiple)
    new_fund = forms.CharField(label="Create a new local fund (optional)", required=False, max_length=80,
        help_text="This creates a real fund with a zero opening balance in Funds & departments.")
    version = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, account, can_create, **kwargs):
        self.account = account
        initial = {"name": account.name or "SPECIAL COLLECTION", "version": account.version}
        if account.pk:
            initial["funds"] = account.budgets.values_list("department_id", flat=True)
        super().__init__(*args, initial=initial, **kwargs)
        self.fields["funds"].queryset = available(account.year, account)
        if not can_create:
            del self.fields["new_fund"]
        self._style()

    def clean_name(self):
        name = self.cleaned_data["name"]
        if BudgetAccount.objects.filter(year=self.account.year, name__iexact=name).exclude(
                pk=self.account.pk).exists():
            raise forms.ValidationError("This name is already used in this year's budget.")
        return name

    def clean_new_fund(self):
        name = self.cleaned_data["new_fund"]
        if name and (not slugify(name) or Department.objects.filter(slug=slugify(name)[:50]).exists()
                     or name.casefold() == self.cleaned_data.get("name", "").casefold()):
            raise forms.ValidationError("Choose an unused fund name distinct from the budget account.")
        return name

    def clean_version(self):
        version = self.cleaned_data["version"]
        if version != self.account.version:
            raise forms.ValidationError("Another user changed this account. Reopen it before saving.")
        return version


class AccountView(TreasurerRequiredMixin, View):
    right = "manage_budgets"

    def get(self, request, year, pk=None):
        return self.edit(request, year, pk)

    @transaction.atomic
    def post(self, request, year, pk=None):
        return self.edit(request, year, pk, save=True)

    def edit(self, request, year, pk, save=False):
        if not 1900 <= year <= 9999:
            raise Http404
        back = f"{reverse('budget')}?year={year}"
        if save:
            BudgetYear.objects.select_for_update().filter(year=year).first()
        if locked(year):
            messages.error(request, "Budget accounts are locked for approved or closed years.")
            return redirect(back)
        qs = BudgetAccount.objects.filter(year=year)
        if save:
            qs = qs.select_for_update()
        account = get_object_or_404(qs, pk=pk) if pk else BudgetAccount(year=year)
        can_create = roles.can_approve(request.user) or has_right(request.user, "manage_funds")
        form = AccountForm(request.POST if save else None, account=account, can_create=can_create)
        if save and form.is_valid():
            try:
                with transaction.atomic():
                    self.save(account, form.cleaned_data)
            except IntegrityError:
                form.add_error(None, "A name or fund assignment changed. Reopen the account and check your selection.")
            else:
                messages.success(request, f"Saved {account.name} for {year}.")
                return redirect(back)
        return render(request, "departments/budget_account.html",
                      {"form": form, "account": account, "back": back})

    def save(self, account, data):
        selected = {f.pk for f in data["funds"]}
        year = account.year
        current = set(account.budgets.values_list("department_id", flat=True)) if account.pk else set()
        # Serialize competing assignments, and never detach a hidden, closed fund.
        ids = selected | current
        list(Department.objects.select_related(None).select_for_update().filter(
            pk__in=ids).order_by("pk").values_list("pk", flat=True))
        allowed = set(available(year, account).filter(pk__in=ids).values_list("pk", flat=True))
        if not selected <= allowed:
            raise IntegrityError("Fund assignment changed")
        if account.pk:
            account.version += 1
        account.name = data["name"]
        account.save()
        if data.get("new_fund"):
            selected.add(Department.objects.create(name=data["new_fund"]).pk)
        for fund_id in sorted(selected ^ (current & allowed)):
            budget, _ = Budget.objects.select_for_update().get_or_create(
                year=year, department_id=fund_id)
            if budget.account_id not in (None, account.pk):
                raise IntegrityError("Fund already assigned")
            budget.account = account if fund_id in selected else None
            budget.save(update_fields=["account"])
