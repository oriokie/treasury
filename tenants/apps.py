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
