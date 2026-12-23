from django.apps import AppConfig


class TenantsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "tenants"
    verbose_name = "Churches (platform)"

    def ready(self):
        from django.db.backends.signals import connection_created
        from tenants.context import install_guard
        connection_created.connect(install_guard,
                                   dispatch_uid="tenants.install_guard")
        # a connection opened before this app was ready (another app's
        # ready() reading the database) gets the guard too
        from django.db import connections
        for conn in connections.all(initialized_only=True):
            install_guard(None, conn)
        # Django remembers content types per database alias, and every church
        # is the alias "default": key that memory by church as well, since
        # two churches' databases can number their content types differently
        from django.contrib.contenttypes.models import ContentType
        from tenants.context import ChurchKeyedCache
        ContentType.objects._cache = ChurchKeyedCache(ContentType.objects._cache)
