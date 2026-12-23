"""The control database: which churches exist and where their data lives.

These tables live only in the ``control`` database (see tenants.router). A
church database never holds them, and nothing in a church database points here.
"""
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models

from tenants import secrets as platform_secrets

CODE_VALIDATOR = RegexValidator(
    r"^[a-z][a-z0-9-]{1,29}$",
    "Lower-case letters, digits and hyphens, starting with a letter (2 to 30).")


class PlatformEncryptedCharField(models.CharField):
    """Encrypted with the platform key, never a church's own key, so the
    control database reads the same whichever church a thread is serving."""

    def from_db_value(self, value, expression, connection):
        return platform_secrets.decrypt(value)

    def to_python(self, value):
        if isinstance(value, str):
            return platform_secrets.decrypt(value)
        return value

    def get_prep_value(self, value):
        return platform_secrets.encrypt(super().get_prep_value(value))


class Church(models.Model):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    ARCHIVED = "ARCHIVED"
    STATUS_CHOICES = [(ACTIVE, "Active"), (SUSPENDED, "Suspended"),
                      (ARCHIVED, "Archived")]

    code = models.CharField(max_length=30, unique=True,
                            validators=[CODE_VALIDATOR])
    name = models.CharField(max_length=200)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES,
                              default=ACTIVE)
    # A training copy of another church: no messages leave it (phase 3).
    is_training = models.BooleanField(default=False)
    parent = models.ForeignKey("self", null=True, blank=True,
                               on_delete=models.PROTECT,
                               related_name="training_copies")

    # Where the church's data lives. The engine is always the deployment's own
    # (DATABASES["default"]["ENGINE"]): one connection object is reused for
    # every church a worker thread serves, so every church must speak the same
    # database dialect.
    db_name = models.CharField(max_length=200)
    db_user = models.CharField(max_length=100, blank=True)
    db_password = PlatformEncryptedCharField(max_length=500, blank=True)
    db_host = models.CharField(max_length=200, blank=True)
    db_port = models.CharField(max_length=10, blank=True)

    # Where its uploaded files live. Blank means MEDIA_ROOT/churches/<code>.
    # "." keeps them directly under MEDIA_ROOT, where KWS's files are today, so
    # KWS can switch to multi-church mode without moving a file. Nothing else
    # is allowed, so every other church's folder is under churches/.
    media_dir = models.CharField(max_length=200, blank=True)

    # The church's own key for encrypted settings (SMS and API credentials).
    # Blank means the deployment key, which is what KWS uses today.
    encryption_key = PlatformEncryptedCharField(max_length=500, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "churches"

    def __str__(self):
        return f"{self.name} ({self.code})"

    def clean(self):
        if self.is_training and not self.parent_id:
            raise ValidationError({"parent": "A training church needs the church it copies."})
        if self.parent_id and self.parent_id == self.pk:
            raise ValidationError({"parent": "A church cannot be its own training copy."})
        md = (self.media_dir or "").strip()
        if md not in ("", "."):
            # Every church but one keeps its files under churches/<code>, so
            # the one at MEDIA_ROOT can leave that single folder out of its
            # backups and restores. Any other folder would sit inside its.
            raise ValidationError({"media_dir": "Leave blank (churches/<code>) "
                                   "or use \".\" for MEDIA_ROOT itself."})
        if md == "." and Church.objects.using("control").filter(
                media_dir=".").exclude(pk=self.pk).exists():
            raise ValidationError({"media_dir": "Only one church can keep its files "
                                   "directly under MEDIA_ROOT."})

    @property
    def media_subdir(self):
        """Its file folder relative to MEDIA_ROOT ("" for MEDIA_ROOT itself)."""
        if (self.media_dir or "").strip() == ".":
            return ""
        return f"churches/{self.code}"

    @property
    def is_active(self):
        return self.status == self.ACTIVE

    def database_settings(self):
        """A full settings dict for this church's database: the deployment's
        own default settings with the name and credentials replaced. A fresh
        dict every call, never the shared one in settings.DATABASES."""
        from django.db import connections
        base = dict(connections.settings["default"])
        base["NAME"] = self.db_name
        for attr, key in (("db_user", "USER"), ("db_password", "PASSWORD"),
                          ("db_host", "HOST"), ("db_port", "PORT")):
            value = getattr(self, attr)
            if value:
                base[key] = value
        # a church's test database is never created by the test runner
        base["TEST"] = dict(base.get("TEST") or {})
        return base


class ChurchDomain(models.Model):
    """An address a church answers on, such as kws.example.org. A church can
    have several (KWS keeps its old address as an alias)."""

    church = models.ForeignKey(Church, on_delete=models.CASCADE,
                               related_name="domains")
    host = models.CharField(max_length=253, unique=True)
    is_primary = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_primary", "host"]

    def __str__(self):
        return self.host

    def save(self, *args, **kwargs):
        self.host = normalise_host(self.host)
        super().save(*args, **kwargs)


def normalise_host(host):
    """Lower-case, no port, no trailing dot."""
    host = (host or "").strip().lower()
    if host.startswith("["):          # IPv6 literal, keep as is minus port
        return host.split("]")[0] + "]"
    return host.split(":")[0].rstrip(".")


