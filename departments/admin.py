from django.contrib import admin
from .models import Department, DevelopmentGroup, FundLeader


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ("name", "parent", "fund_type", "category", "opening_balance",
                    "active")
    list_filter = ("fund_type", "category", "active", "parent")
    search_fields = ("name",)

    def get_readonly_fields(self, request, obj=None):
        from core.models import YearEndClose
        if YearEndClose.objects.exists():
            return ("opening_balance", "fund_type", "parent") if obj else ("opening_balance",)
        return super().get_readonly_fields(request, obj)


@admin.register(DevelopmentGroup)
class DevelopmentGroupAdmin(admin.ModelAdmin):
    list_display = ("number", "name", "target", "active")
    list_filter = ("active",)
    search_fields = ("number", "name")

from .models import Budget, BudgetLine, BudgetIncomeLine, BudgetYear, BudgetRevision
admin.site.register(Budget)
admin.site.register(BudgetLine)
admin.site.register(BudgetIncomeLine)
admin.site.register(BudgetYear)
admin.site.register(BudgetRevision)


from .models import DepartmentLeadership


@admin.register(DepartmentLeadership)
class DepartmentLeadershipAdmin(admin.ModelAdmin):
    list_display = ("user", "department", "created_at")
    list_filter = ("department",)
    search_fields = ("user__username", "department__name")
    raw_id_fields = ("user", "department")


@admin.register(FundLeader)
class FundLeaderAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "email", "active")
    list_filter = ("active",)
    search_fields = ("name", "phone", "email")
    filter_horizontal = ("departments", "groups")
