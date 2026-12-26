"""The Django admin, made fit for a treasury.

* Branded with the church's name and the app's colours, with a standing
  reminder that edits here skip the app's approvals, period locks and journal
  postings, and a way back to the Treasury.
* Every model of the project's own apps is reachable. A model an app did not
  register itself — or registered bare, with no columns — gets a sensible
  admin built from its fields: informative columns, filters on its choices
  and flags, search over its names and references, a date drill-down, and
  raw-id pickers so a page never loads every member into a dropdown. Models
  with change history get the History button.
* Hand-written admins (accounts, the ledger, giving …) are left as they are.

Wired in through ``TreasuryAdminConfig`` (INSTALLED_APPS), which makes
``TreasuryAdminSite`` the default ``admin.site``.
"""
import threading

from django.contrib import admin
from django.contrib.admin.apps import AdminConfig

#: never shown as a column or searched: secrets and one-time codes
_SENSITIVE_BITS = ("password", "secret", "hash", "token", "otp", "recovery",
                   "api_key", "apikey", "pin")

#: fields that make a good date drill-down, in order of preference
_DATE_NAMES = ("date", "txn_date", "created_at", "created", "date_issued",
               "recorded_at", "updated_at")


def _is_sensitive(name):
    name = name.lower()
    return any(bit in name for bit in _SENSITIVE_BITS)


def _build_admin(model, base):
    """A ModelAdmin for ``model`` derived from its fields."""
    from django.db import models as m
    fields = [f for f in model._meta.concrete_fields
              if not f.primary_key and not _is_sensitive(f.name)]

    def short(f):
        return not isinstance(f, (m.TextField, m.JSONField, m.BinaryField,
                                  m.FileField, m.UUIDField)) and not (
            isinstance(f, m.CharField) and (f.max_length or 0) > 200)

    def rank(f):
        stamp = isinstance(f, m.DateField) and (f.auto_now or f.auto_now_add)
        if stamp:                       # created/updated stamps: last resort
            return 3
        if f.choices or isinstance(f, (m.DecimalField, m.DateField)):
            return 0                    # amounts, dates, statuses
        if isinstance(f, (m.CharField, m.ForeignKey, m.BooleanField)):
            return 1                    # names, references, links, flags
        return 2

    ranked = sorted((f for f in fields if short(f)), key=rank)
    shown = [f for f in fields if f in ranked[:6]]          # model order
    # The fields say more than a long __str__ (which can push an amount off
    # the screen); fall back to it only when the model has little to show.
    list_display = [f.name for f in shown]
    if len(list_display) < 2:
        list_display.insert(0, "__str__")
    list_filter = [f.name for f in fields
                   if (f.choices or isinstance(f, m.BooleanField))][:5]
    search = [f.name for f in fields
              if isinstance(f, (m.CharField, m.EmailField)) and not f.choices
              and (f.max_length or 0) <= 200][:5]
    dates = {f.name for f in fields if isinstance(f, m.DateField)}
    hierarchy = next((n for n in _DATE_NAMES if n in dates), None)
    relations = [f.name for f in fields
                 if isinstance(f, (m.ForeignKey, m.OneToOneField))]
    attrs = {
        "list_display": tuple(list_display),
        "list_filter": tuple(list_filter),
        "search_fields": tuple(search),
        "raw_id_fields": tuple(relations),
        "list_select_related": tuple(n for n in relations
                                     if n in list_display) or False,
        "list_per_page": 50,
        "show_full_result_count": False,
        "__module__": __name__,
    }
    if hierarchy:
        attrs["date_hierarchy"] = hierarchy
    secret = tuple(f.name for f in model._meta.concrete_fields
                   if _is_sensitive(f.name))
    if secret:
        attrs["exclude"] = secret
    from core.admin_periods import DatedAdminMixin, GENERATED_DATED_MODELS
    bases = ((DatedAdminMixin, base) if model._meta.label_lower in GENERATED_DATED_MODELS
             else (base,))
    return type(f"{model.__name__}AutoAdmin", bases, attrs)


def _has_history(model):
    return hasattr(model, "history") and model.__name__ != "HistoricalRecords"


#: set while the admin's system checks run (per thread)
_checking = threading.local()


class TreasuryAdminSite(admin.AdminSite):
    site_title = "Treasury admin"
    site_header = "Treasury admin"
    index_title = "Database administration"
    site_url = "/"
    enable_nav_sidebar = True

    _completed = False
    _registering = False

    def _whole(self):
        """True while every registered model counts, modules aside: while
        the registry is being built, and while system checks run (they check
        the code, which is the same for every church, so a church whose plan
        leaves out a module must not fail them)."""
        return self._registering or not self._completed or getattr(_checking, "on", False)

    def check(self, app_configs):
        _checking.on = True
        try:
            return super().check(app_configs)
        finally:
            _checking.on = False

    @staticmethod
    def _model_on(model):
        """False when the model's tables belong to a switched-off module."""
        from core.modules import is_on, module_for_path
        meta = model._meta
        return is_on(module_for_path(
            f"admin/{meta.app_label}/{meta.model_name}/") or "core")

    def is_registered(self, model):
        """Once the registry is complete, a model of a switched-off module
        counts as not registered, so other admin pages stop offering links to
        it: the "add another", "change" and "view" buttons beside a related
        field, raw-id lookups and the links in a delete confirmation."""
        if not super().is_registered(model):
            return False
        if self._whole():
            return True
        return self._model_on(model)

    def get_model_admin(self, model):
        """Same rule as ``is_registered``: the related-field wrapper asks this
        whether to offer "add another" and "change" beside a field."""
        from django.contrib.admin.exceptions import NotRegistered
        admin_obj = super().get_model_admin(model)
        if not (self._whole() or self._model_on(model)):
            raise NotRegistered(f"{model.__name__}'s module is switched off.")
        return admin_obj

    def each_context(self, request):
        ctx = super().each_context(request)
        try:
            from core.models import SiteConfig
            name = SiteConfig.get().church_name
        except Exception:  # noqa: BLE001 — the admin must always render
            name = ""
        if name:
            ctx["site_header"] = f"{name} · Treasury admin"
            ctx["site_title"] = f"{name} admin"
        return ctx

    def complete_registry(self):
        """Register every project model the apps left out, and give a bare
        registration real columns. Runs once, after admin autodiscovery."""
        if self._completed:
            return
        self._registering = True
        try:
            self._complete_registry()
        finally:
            self._registering = False
            self._completed = True

    def _complete_registry(self):
        from django.apps import apps
        from django.conf import settings
        base_dir = str(settings.BASE_DIR)
        try:
            from simple_history.admin import SimpleHistoryAdmin
        except ImportError:  # pragma: no cover
            SimpleHistoryAdmin = admin.ModelAdmin
        for model in apps.get_models():
            cfg = model._meta.app_config
            if not cfg.path.startswith(base_dir):
                continue
            from tenants.router import PLATFORM_APPS
            if cfg.label in PLATFORM_APPS:
                # the platform's church list lives in the control database:
                # never in a church's own admin
                continue
            if model.__name__.startswith("Historical") or model._meta.proxy:
                continue
            current = self._registry.get(model)
            bare = current is not None and type(current) in (
                admin.ModelAdmin, SimpleHistoryAdmin)
            if current is not None and not bare:
                continue
            base = SimpleHistoryAdmin if _has_history(model) else admin.ModelAdmin
            if current is not None:
                self.unregister(model)
            self.register(model, _build_admin(model, base))

    def get_urls(self):
        self.complete_registry()
        return super().get_urls()

    def get_app_list(self, request, app_label=None):
        self.complete_registry()
        apps = super().get_app_list(request, app_label)
        # Settings -> Modules: a switched-off module's tables leave the admin
        # index too (their pages already answer 404 through the module gate).
        from core.modules import is_on, module_for_path
        out = []
        for app in apps:
            models = [m for m in app["models"]
                      if is_on(module_for_path(
                          f"admin/{app['app_label']}/{m['object_name'].lower()}/")
                          or "core")]
            if models:
                out.append({**app, "models": models})
        return out


class TreasuryAdminConfig(AdminConfig):
    default_site = "core.admin_site.TreasuryAdminSite"
