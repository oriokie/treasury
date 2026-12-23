from django.contrib import admin
from django import forms
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.models import User

from .models import Profile, TwoFactor, UserAdminLogEntry, UserProfile


class ReadOnlyAdmin(admin.ModelAdmin):
    """Shown, never edited here: audit trails and security records keep their
    integrity, and changes go through the app, which logs them."""
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class UserProfileInline(admin.StackedInline):
    model = UserProfile
    fk_name = "user"
    can_delete = False
    extra = 0
    fields = ("phone", "position", "department", "church_assignment",
              "must_change_password", "locked", "locked_reason", "notes")
    raw_id_fields = ("department",)


admin.site.unregister(User)


class LicensedUserChangeForm(UserChangeForm):
    """The licence's office-user limit applies here too (phase 4): giving an
    office role to an active account, or reactivating an office user, stops
    at the limit like it does on the Users & roles page."""

    def clean(self):
        data = super().clean()
        from core.roles import OFFICE_ROLES
        groups = data.get("groups")
        active = data.get("is_active", self.instance.is_active)
        if groups is None or not active or data.get("is_superuser"):
            return data
        if not any(g.name in OFFICE_ROLES for g in groups):
            return data
        from tenants.licensing import staff_limit_message, staff_users
        if self.instance.pk and staff_users().filter(pk=self.instance.pk).exists():
            return data
        msg = staff_limit_message(exclude_user=self.instance)
        if msg:
            raise forms.ValidationError(msg)
        return data


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Django's user admin, plus the treasury's profile fields, roles and
    permission profiles at a glance. Day-to-day user management (with its
    audit log) lives on the app's Users & roles page."""
    form = LicensedUserChangeForm
    inlines = [UserProfileInline]
    list_display = ("username", "get_full_name", "email", "roles", "rights_profiles",
                    "is_active", "is_superuser", "last_login")
    list_filter = ("is_active", "is_superuser", "groups", "profiles")
    search_fields = ("username", "first_name", "last_name", "email",
                     "profile__phone")
    ordering = ("username",)

    def get_queryset(self, request):
        return (super().get_queryset(request)
                .prefetch_related("groups", "profiles"))

    @admin.display(description="Roles")
    def roles(self, obj):
        return ", ".join(sorted(g.name for g in obj.groups.all())) or "—"

    @admin.display(description="Profiles")
    def rights_profiles(self, obj):
        return ", ".join(p.name for p in obj.profiles.all()) or "Role defaults"


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("name", "n_rights", "report_scope", "n_people", "is_system",
                    "created_at")
    list_filter = ("is_system",)
    search_fields = ("name", "description")
    filter_horizontal = ("users",)
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("users")

    @admin.display(description="Rights")
    def n_rights(self, obj):
        return len(obj.rights or [])

    @admin.display(description="Reports")
    def report_scope(self, obj):
        return obj.report_scope_label or "—"

    @admin.display(description="People")
    def n_people(self, obj):
        return len(obj.users.all())


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "phone", "position", "department", "locked",
                    "must_change_password", "updated_at")
    list_filter = ("locked", "must_change_password", "gender")
    search_fields = ("user__username", "user__first_name", "user__last_name",
                     "phone", "position")
    raw_id_fields = ("user", "department", "created_by", "locked_by")
    list_select_related = ("user", "department")


@admin.register(TwoFactor)
class TwoFactorAdmin(ReadOnlyAdmin):
    """Which accounts have two-factor sign-in, and how. Secrets, codes and
    recovery codes are never shown; resetting 2FA is done from the user's
    page in the app, which records it in the user admin log."""
    list_display = ("user", "method", "confirmed", "created_at", "last_used_at")
    list_filter = ("method", "confirmed")
    search_fields = ("user__username",)
    fields = ("user", "method", "confirmed", "phone", "delivery_email",
              "created_at", "last_used_at")
    list_select_related = ("user",)


@admin.register(UserAdminLogEntry)
class UserAdminLogEntryAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "action", "target_user", "actor", "detail",
                    "ip_address")
    list_filter = ("action",)
    search_fields = ("target_user__username", "actor__username", "detail")
    date_hierarchy = "created_at"
    list_select_related = ("target_user", "actor")
