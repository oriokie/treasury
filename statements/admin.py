from django.contrib import admin

from core.models import period_locked
from .models import StatementImport


@admin.register(StatementImport)
class StatementImportAdmin(admin.ModelAdmin):
    list_display = ("filename", "uploaded_by", "uploaded_at", "status",
                    "total_rows", "imported", "duplicates_skipped",
                    "queued_for_review", "failed")
    list_filter = ("status",)
    readonly_fields = ("uploaded_at",)

from .models import BankReconciliation, ReconciliationItem


class ReconItemInline(admin.TabularInline):
    model = ReconciliationItem
    extra = 1


@admin.register(BankReconciliation)
class BankReconciliationAdmin(admin.ModelAdmin):
    list_display = ("statement_date", "bank_balance", "adjusted_balance",
                    "book_balance", "is_reconciled")
    inlines = [ReconItemInline]

    def has_change_permission(self, request, obj=None):
        return (super().has_change_permission(request, obj)
                and (obj is None or not period_locked(obj.statement_date)))

    def has_delete_permission(self, request, obj=None):
        return (super().has_delete_permission(request, obj)
                and (obj is None or not period_locked(obj.statement_date)))


from .models import ReconciliationMatch
admin.site.register(ReconciliationMatch)

from statements.models import BankAccount
@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = ("name", "bank_name", "kind", "is_default", "active")
    list_filter = ("kind", "active")
