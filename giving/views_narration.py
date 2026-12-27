"""Period-limited narration suggestions for the review queue."""
import calendar
import json
import re

from django import forms
from django.contrib import messages
from django.core import signing
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views import View

from accounts.forms import StyledFormMixin
from core import roles
from core.models import blocked_reasons
from core.permissions import AllocateRequiredMixin
from core.rights import has_right
from departments.models import Department
from .models import BulkPostingError, NarrationRule, Transaction


def words(value):
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def eligible():
    return Transaction.objects.filter(
        Transaction.review_credits(), channel=Transaction.Channel.BANK,
        department__isnull=True, confirmed=True, excluded_from_income=False,
        split_of__isnull=True, split_children__isnull=True,
        envelope__isnull=True, envelope_lines__isnull=True)


def saved_rules():
    return NarrationRule.objects.filter(
        archived=False, department__active=True, department__selectable=True
    ).select_related("department", "department__parent")


def suggest_for_page(items):
    candidates = [t for t in items if t.channel == Transaction.Channel.BANK and t.confirmed
                  and not t.department_id and not t.excluded_from_income and not t.split_of_id]
    if not candidates:
        return
    dates = [t.date for t in candidates]
    rules = [(rule, f" {words(rule.phrase)} ") for rule in saved_rules().filter(
        valid_from__lte=max(dates), valid_to__gte=min(dates))]
    for item in candidates:
        # Whole words keep "Group 1" separate from "Group 10".
        narration = f" {words(item.raw_narration)} "
        item.narration_rules = [r for r, phrase in rules
                                if r.valid_from <= item.date <= r.valid_to and phrase in narration]


class ReviewForm(StyledFormMixin, forms.Form):
    phrase = forms.CharField(label="Words in the bank narration", max_length=100,
        help_text="Use the shared words in order. Case, spaces and punctuation are ignored between words.")
    valid_from = forms.DateField(label="From", widget=forms.DateInput(attrs={"type": "date"}))
    valid_to = forms.DateField(label="Through", widget=forms.DateInput(attrs={"type": "date"}))
    department = forms.ModelChoiceField(label="Existing fund", required=False,
        queryset=Department.objects.filter(active=True, selectable=True), empty_label="Choose a fund")
    new_name = forms.CharField(max_length=80, required=False, label="New collection fund name")
    parent = forms.ModelChoiceField(label="Parent of new fund (optional)", required=False,
        queryset=Department.objects.filter(active=True, parent=None, fund_type="LOCAL"))
    remember = forms.BooleanField(required=False, label="Suggest this fund for matching credits during this period")

    def __init__(self, *args, can_create, can_save, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_create:
            del self.fields["new_name"], self.fields["parent"]
        if not can_save:
            del self.fields["remember"]
        self._style()

    def clean_phrase(self):
        phrase = self.cleaned_data["phrase"]
        if not words(phrase):
            raise forms.ValidationError("Enter words or a code from the narration.")
        return phrase

    def clean(self):
        data = super().clean()
        if data.get("valid_from") and data.get("valid_to") and data["valid_from"] > data["valid_to"]:
            self.add_error("valid_to", "Choose an end date on or after the start date.")
        name = data.get("new_name")
        if bool(data.get("department")) == bool(name):
            raise forms.ValidationError("Choose one existing fund or enter a new collection fund name.")
        if name:
            slug = slugify(name)[:50]
            if not slug or Department.objects.filter(slug=slug).exists():
                self.add_error("new_name", "Use a distinct fund name with letters or numbers.")
        elif data.get("parent"):
            self.add_error("parent", "A parent applies only to a new fund.")
        return data


class NarrationReviewView(AllocateRequiredMixin, View):
    template_name = "giving/narration_review.html"
    limit = 300

    def dispatch(self, request, *args, **kwargs):
        user = request.user
        self.can_create = user.is_authenticated and (
            roles.can_approve(user) or has_right(user, "manage_funds"))
        self.can_save = user.is_authenticated and (
            roles.can_enter_data(user) or has_right(user, "manage_rules"))
        return super().dispatch(request, *args, **kwargs)

    def form(self, *args, **kwargs):
        return ReviewForm(*args, can_create=self.can_create, can_save=self.can_save, **kwargs)

    def page(self, form, **kwargs):
        return render(self.request, self.template_name, dict(
            form=form, rules=saved_rules(), can_save=self.can_save, **kwargs))

    def get(self, request):
        if request.GET.get("rule", "").isdecimal():
            rule = get_object_or_404(saved_rules(), pk=request.GET["rule"])
            return self.preview(self.form(dict(phrase=rule.phrase, valid_from=rule.valid_from,
                                               valid_to=rule.valid_to, department=rule.department_id)))
        sample = None
        if request.GET.get("entry", "").isdecimal():
            sample = get_object_or_404(eligible(), pk=request.GET["entry"])
        day = sample.date if sample else timezone.localdate()
        return self.page(self.form(initial={
            "phrase": sample.raw_narration[:100] if sample else "",
            "valid_from": day.replace(day=1),
            "valid_to": day.replace(day=calendar.monthrange(day.year, day.month)[1]),
        }), sample=sample)

    def token(self, data, row):
        # Bind each selection to its reviewed source, destination, dates and user.
        values = [self.request.user.pk, data["phrase"], data["valid_from"], data["valid_to"],
                  getattr(data.get("department"), "pk", None), data.get("new_name"),
                  getattr(data.get("parent"), "pk", None), data.get("remember"),
                  row.pk, row.amount, row.date, row.raw_narration, row.reference, row.bank_account_id]
        return f"{row.pk}." + signing.Signer(salt="narration-review").signature(
            json.dumps(values, default=str))

    def preview(self, form):
        if not form.is_valid():
            return self.page(form)
        data = form.cleaned_data
        rows = []
        more = False
        qs = eligible().filter(date__range=(data["valid_from"], data["valid_to"])).order_by("date", "pk")
        phrase = " " + words(data["phrase"]) + " "
        for t in qs.iterator():
            if phrase in f" {words(t.raw_narration)} ":
                if len(rows) == self.limit:
                    more = True
                    break
                rows.append(t)
        locks = blocked_reasons((t.date for t in rows), check_sabbath=False)
        for t in rows:
            t.locked_reason = locks.get(t.date)
            t.choice = self.token(data, t)
        return self.page(form, preview=True, rows=rows, more=more)

    def post(self, request):
        action = request.POST.get("action")
        if action == "archive" and self.can_save:
            rule = get_object_or_404(saved_rules(), pk=request.POST.get("rule"))
            rule.archived = True
            rule.save(update_fields=["archived"])
            messages.success(request, "Narration suggestion archived.")
            return redirect("queue_narration")
        form = self.form(request.POST)
        if action != "apply" or not form.is_valid():
            return self.preview(form)
        choices = request.POST.getlist("choice")
        ids = [v.partition(".")[0] for v in choices]
        if not choices or len(choices) > self.limit or any(not i.isdecimal() or len(i) > 18 for i in ids):
            messages.error(request, "Select at least one reviewed credit.")
            return self.preview(form)
        try:
            with transaction.atomic():
                data = form.cleaned_data
                # Lock source rows without outer joins, then recheck eligibility.
                locked = list(Transaction.objects.select_for_update().filter(
                    pk__in=ids).order_by("pk").values_list("pk", flat=True))
                rows = list(eligible().filter(pk__in=locked, date__range=(
                    data["valid_from"], data["valid_to"])))
                if (len(rows) != len(choices) or set(choices) != {self.token(data, t) for t in rows}
                        or blocked_reasons((t.date for t in rows), check_sabbath=False)):
                    messages.error(request, "The selection or accounting period changed. Review the updated list.")
                    return self.preview(form)
                fund = data.get("department")
                if not fund:
                    fund = Department.objects.create(name=data["new_name"], parent=data.get("parent"),
                                                     collection_only=True)
                if data.get("remember"):
                    NarrationRule.objects.get_or_create(
                        phrase=data["phrase"], department=fund, valid_from=data["valid_from"],
                        valid_to=data["valid_to"], archived=False, defaults={"created_by": request.user})
                now = timezone.now()
                for t in rows:
                    t.department = fund
                    t.allocation_status = Transaction.Status.MANUAL
                    t.claimed_by, t.claimed_at = request.user, now
                Transaction.bulk_save_changed(rows, ("department", "allocation_status", "claimed_by", "claimed_at"),
                    user=request.user, reason="Reviewed narration: " + data["phrase"][:78])
        except (BulkPostingError, IntegrityError):
            messages.error(request, "No changes saved. Check the fund and review the batch again.")
            return self.page(form)
        messages.success(request, f"Allocated {len(rows)} credit(s) to {fund.name}.")
        return redirect("queue")
