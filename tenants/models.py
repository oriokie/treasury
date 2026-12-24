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

    #: until the church sets up its own email, send its receipts and notices
    #: through Treasury's own email. Off for churches that existed before it
    #: (KWS), on for churches set up from the console or signup.
    platform_email = models.BooleanField(default=False)

    #: a release's schema update failed here: read-only until it is retried
    update_held = models.BooleanField(default=False)
    held_reason = models.TextField(blank=True)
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




# ---------------------------------------------------------------------------
# Licensing (phase 4). Platform records: the church's own books never hold
# them. See tenants/licensing.py for the states and how the app enforces them.
# ---------------------------------------------------------------------------

class LicenceSettings(models.Model):
    """Platform-wide licence timings and contact, one row. Every length can
    be overridden on a single church's licence."""

    trial_days = models.PositiveSmallIntegerField(
        default=30, help_text="Length of a new church's trial.")
    expiring_days = models.PositiveSmallIntegerField(
        default=30, help_text="Days before the end date that the treasurer is warned.")
    grace_days = models.PositiveSmallIntegerField(
        default=14, help_text="Days after the end date with full use.")
    readonly_until_day = models.PositiveSmallIntegerField(
        default=90, help_text="Last day after the end date that the church can "
                              "still sign in and see everything, without changes.")
    archive_after_days = models.PositiveSmallIntegerField(
        default=365, help_text="Days suspended before the church is due to be archived.")
    currency = models.CharField(max_length=3, default="KES")
    support_contact = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Shown on the renewal notices, e.g. an email address and phone number.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "licence settings"

    def __str__(self):
        return "Licence settings"

    @classmethod
    def get(cls):
        obj = cls.objects.using("control").filter(pk=1).first()
        if obj is None:
            obj = cls(pk=1)
            obj.save(using="control")
        return obj


class Plan(models.Model):
    """What a plan includes and costs. Prices are per term and editable."""

    code = models.CharField(max_length=30, unique=True, validators=[CODE_VALIDATOR])
    name = models.CharField(max_length=80)
    #: optional module keys (core.modules) the plan includes; Core always is
    modules = models.JSONField(default=list, blank=True)
    monthly_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    annual_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default="KES")
    staff_user_limit = models.PositiveIntegerField(
        null=True, blank=True, help_text="Office users allowed. Blank: no limit.")
    member_limit = models.PositiveIntegerField(
        null=True, blank=True, help_text="Members on the roll before a warning. Blank: no limit.")
    includes_training = models.BooleanField(default=False)
    sort_order = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError
        from core.modules import missing_dependencies
        problems = missing_dependencies(self.modules)
        if problems:
            raise ValidationError({"modules": problems})


class Licence(models.Model):
    """A church's current licence. A church with no licence row has every
    module with no end date, which is how KWS has always run."""

    TRIAL = "trial"
    MONTHLY = "monthly"
    ANNUAL = "annual"
    OPEN = "open"
    TERM_CHOICES = [(TRIAL, "Trial"), (MONTHLY, "Monthly"), (ANNUAL, "Annual"),
                    (OPEN, "No end date")]

    church = models.OneToOneField(Church, on_delete=models.CASCADE,
                                  related_name="licence")
    plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.PROTECT,
                             help_text="Blank: a custom licence.")
    modules = models.JSONField(default=list, blank=True,
                               help_text="Optional modules included (Core always is).")
    #: modules that left the licence: still visible, nothing can be changed
    readonly_modules = models.JSONField(default=list, blank=True)
    #: modules to drop at the next renewal (a removal takes effect then)
    remove_at_renewal = models.JSONField(default=list, blank=True)
    term = models.CharField(max_length=10, choices=TERM_CHOICES, default=OPEN)
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True, help_text="Blank: no end date.")
    #: a hand extension by platform staff; renewal still counts from ends_on
    extended_until = models.DateField(null=True, blank=True)
    staff_user_limit = models.PositiveIntegerField(null=True, blank=True)
    member_limit = models.PositiveIntegerField(null=True, blank=True)
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    #: the price was agreed for this church (not the plan's list price), so a
    #: renewal of the same term keeps it
    price_negotiated = models.BooleanField(default=False)
    currency = models.CharField(max_length=3, default="KES")
    includes_training = models.BooleanField(default=False)
    #: per-church overrides of LicenceSettings; blank uses the platform's
    grace_days = models.PositiveSmallIntegerField(null=True, blank=True)
    readonly_until_day = models.PositiveSmallIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Licence for {self.church_id}"

    def snapshot(self):
        return {
            "plan": self.plan.code if self.plan_id else None,
            "modules": sorted(self.modules or []),
            "readonly_modules": sorted(self.readonly_modules or []),
            "remove_at_renewal": sorted(self.remove_at_renewal or []),
            "term": self.term,
            "starts_on": self.starts_on.isoformat() if self.starts_on else None,
            "ends_on": self.ends_on.isoformat() if self.ends_on else None,
            "extended_until": self.extended_until.isoformat() if self.extended_until else None,
            "staff_user_limit": self.staff_user_limit,
            "member_limit": self.member_limit,
            "price": str(self.price),
            "price_negotiated": self.price_negotiated,
            "currency": self.currency,
            "includes_training": self.includes_training,
            "grace_days": self.grace_days,
            "readonly_until_day": self.readonly_until_day,
        }


class LicenceChange(models.Model):
    """Every change to a licence, who made it and why. Kept forever."""

    licence = models.ForeignKey(Licence, on_delete=models.CASCADE, related_name="changes")
    at = models.DateTimeField(auto_now_add=True)
    by = models.CharField(max_length=150)
    action = models.CharField(max_length=20)
    reason = models.TextField()
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-at", "-pk"]

    def __str__(self):
        return f"{self.action} by {self.by}"
