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
        # a training copy never sends email, whichever code path builds it
        _block_email_in_training()


def _block_email_in_training():
    from django.core.mail.message import EmailMessage
    if getattr(EmailMessage.send, "_tenants_wrapped", False):
        return
    original = EmailMessage.send

    def send(self, fail_silently=False):
        from tenants.context import is_training
        if is_training():
            import logging
            logging.getLogger("tenants").info(
                "Training database: email to %s not sent", self.to)
            return 0
        return original(self, fail_silently=fail_silently)
    send._tenants_wrapped = True
    EmailMessage.send = send
