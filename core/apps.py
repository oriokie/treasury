import os
from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        # cache-busting signals for the aggregate cache (cheap; always on)
        try:
            from core import perf_signals
            perf_signals.register()
        except Exception:
            pass
        # The batch lookup memo is only switched on once its invalidating
        # receivers are connected, so this one is not wrapped: a failure here
        # should be loud, and leaves the memo off rather than stale.
        from core import perf_signals as _ps
        _ps.register_lookup_invalidation()
        # `user_roles` memoises a user's groups for the life of a request. This
        # is what keeps that memo honest: grant or revoke a role and every
        # cached copy is invalidated at once.
        from django.contrib.auth.models import User
        from django.db.models.signals import m2m_changed
        from core.roles import _bump_groups_generation
        m2m_changed.connect(_bump_groups_generation,
                            sender=User.groups.through,
                            dispatch_uid="core.roles.groups_generation")
        # Settings -> Modules: a saved settings row drops every rights memo,
        # so switching a module off is seen at once.
        from core.modules import connect_signals as _module_signals
        _module_signals()
        # `user_rights` memoises the same way, keyed to the profiles: editing a
        # profile's rights, deleting one, or changing who holds one invalidates
        # every cached copy.
        from django.db.models.signals import post_delete, post_save
        from accounts.models import Profile
        from core.rights import _bump_profiles_generation
        m2m_changed.connect(_bump_profiles_generation,
                            sender=Profile.users.through,
                            dispatch_uid="core.rights.profiles_generation_m2m")
        post_save.connect(_bump_profiles_generation, sender=Profile,
                          dispatch_uid="core.rights.profiles_generation_save")
        post_delete.connect(_bump_profiles_generation, sender=Profile,
                            dispatch_uid="core.rights.profiles_generation_del")
        # Only start the in-app Telegram poller in a real server process, never
        # during migrations/tests/shell. RUN_MAIN guards the autoreloader's
        # double-start in development.
        import sys
        if any(c in sys.argv for c in ("migrate", "makemigrations", "test",
                                       "collectstatic", "shell", "loaddata",
                                       "dumpdata", "seed_demo", "import_legacy",
                                       "check", "showmigrations", "sqlmigrate",
                                       "createsuperuser")):
            return
        if os.environ.get("RUN_MAIN") == "false":
            return
        try:
            from core.services.telegram_poller import start_in_app_poller
            start_in_app_poller()
        except Exception:
            pass
