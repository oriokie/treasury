"""Protect dated financial records reached through Django administration.

A row may be edited via the parent form, on its own generated admin page or
through Simple History. Checks based only on the submitted date would allow
moving a locked item into an open period before changing it.
"""
from django import forms
from django.core.exceptions import PermissionDenied
from django.db import transaction

from core.models import PeriodLocks, SiteConfig


# The site auto-registers even the individual children of inline formsets.
# Use the parent's date when a child has no accounting date of its own.
GENERATED_DATED_MODELS = {
    "cashbook.fundtransfer": "date",
    "cashbook.expenserefund": "date",
    "cashbook.pettycashtopup": "date",
    "cashbook.pettycashbankdeposit": "date",
    "cashbook.advancetopup": "date",
    "envelopes.envelopeline": "envelope__date",
    "ledger.journalline": "entry__date",
    "statements.reconciliationitem": "reconciliation__statement_date",
}


def _fields(model):
    if model._meta.label_lower == "cashbook.expense":
        return ("date", "paid_date")
    if model._meta.label_lower == "giving.transaction":
        return ("date", "service_sabbath")
    return (GENERATED_DATED_MODELS.get(model._meta.label_lower, "date"),)


def _date(value, related):
    return getattr(value, related, None) if related else value


def _locked(obj, locks):
    for path in _fields(type(obj)):
        field, _, related = path.partition("__")
        if locks.covers(_date(getattr(obj, field), related)):
            return True
    return False


class DatedAdminForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        locks = PeriodLocks()
        for path in _fields(type(self.instance)):
            field, _, related = path.partition("__")
            if locks.covers(_date(data.get(field), related)):
                self.add_error(field, "This accounting period is locked.")
        return data


class DatedAdminMixin:
    """Keep open periods editable and closed records available for viewing."""

    form = DatedAdminForm

    def _editable(self, request, obj):
        if obj is None:
            return True
        # The delete confirmation can check hundreds of individual objects.
        if not hasattr(request, "_admin_period_locks"):
            request._admin_period_locks = PeriodLocks()
        return not _locked(obj, request._admin_period_locks)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._editable(request, obj)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and self._editable(request, obj)

    def _check_write(self, queryset, destination=None):
        # Recheck both the persisted dates and new values under the same
        # church lock as Controls. History restores can have an old instance.
        SiteConfig.objects.select_for_update().get_or_create(pk=1)
        locks = PeriodLocks()
        if destination is not None and _locked(destination, locks):
            raise PermissionDenied
        for dates in queryset.values_list(*_fields(self.model)):
            if any(locks.covers(day) for day in dates):
                raise PermissionDenied

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        self._check_write(self.model.objects.filter(pk=obj.pk), obj)
        super().save_model(request, obj, form, change)

    @transaction.atomic
    def delete_model(self, request, obj):
        self._check_write(self.model.objects.filter(pk=obj.pk))
        super().delete_model(request, obj)

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        self._check_write(queryset)
        super().delete_queryset(request, queryset)

    def revert_disabled(self, request, obj=None):
        # Simple History renders a previous version which can have a different
        # date from the currently stored row. Protect both directions.
        if super().revert_disabled(request, obj) or not self._editable(request, obj):
            return True
        current = self.get_object(request, obj.pk) if obj is not None else None
        return not self._editable(request, current)

    def history_form_view(self, request, object_id, version_id, extra_context=None):
        if request.method == "POST":
            version = self.model.history.filter(id=object_id, history_id=version_id).first()
            if version and self.revert_disabled(request, version.instance):
                raise PermissionDenied
        return super().history_form_view(request, object_id, version_id, extra_context)
