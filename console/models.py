"""The platform console (phase 6): its staff, audit log, signups, support
sessions, announcements, releases and usage figures.

Every table here lives in the control database (see tenants.router). A
church's own records are never copied here: the console sees a church's
figures (users, members, transactions this month, storage) and nothing of its
books, except through an audited support session.
"""
import hashlib
import secrets

from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.utils import timezone

from tenants.models import CODE_VALIDATOR, Church, Plan, PlatformEncryptedCharField


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class StaffUser(models.Model):
    """Someone who runs the platform: you, and any staff you add. Kept apart
    from every church's users, so no church login opens the console and no
    console login opens a church."""

    username = models.CharField(max_length=60, unique=True)
    full_name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    password = models.CharField(max_length=200)
    is_active = models.BooleanField(default=True)
    #: owners also manage staff, delete churches and give unlimited licences
    is_owner = models.BooleanField(default=False)
    totp_secret = PlatformEncryptedCharField(max_length=300, blank=True)
    last_login_at = models.DateTimeField(null=True, blank=True)
    failed_logins = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    #: raised to sign the staff member out everywhere
    session_epoch = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["username"]

    def __str__(self):
        return self.full_name or self.username

    def set_password(self, raw):
        self.password = make_password(raw)

    def check_password(self, raw):
        return bool(self.password) and check_password(raw, self.password)


class AuditEntry(models.Model):
    """What platform staff did, with a reason where one is asked for."""

    at = models.DateTimeField(auto_now_add=True, db_index=True)
    staff = models.ForeignKey(StaffUser, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    who = models.CharField(max_length=150)
    action = models.CharField(max_length=40)
    church = models.ForeignKey(Church, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    church_code = models.CharField(max_length=30, blank=True)
    detail = models.TextField(blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-at", "-id"]


class PlatformSettings(models.Model):
    """The console's own settings: one row."""

    BACKEND_SQLITE = "sqlite"
    BACKEND_CPANEL = "cpanel"
    BACKEND_MANUAL = "manual"
    BACKEND_SERVER = "server"
    BACKENDS = [(BACKEND_SERVER, "On this server: Treasury creates it"),
                (BACKEND_MANUAL, "I create each database myself"),
                (BACKEND_CPANEL, "cPanel creates the database (API token)"),
                (BACKEND_SQLITE, "SQLite file (testing only)")]

    #: churches get <code>.<product_domain>
    product_domain = models.CharField(max_length=200, blank=True,
                                      help_text="Churches get <code>.<this domain>.")
    console_url = models.URLField(blank=True,
                                  help_text="This console's own address, for links in emails.")
    alert_email = models.EmailField(blank=True,
                                    help_text="Where new signups and health problems are sent.")
    provision_backend = models.CharField(max_length=10, choices=BACKENDS,
                                         default=BACKEND_MANUAL)
    sqlite_dir = models.CharField(max_length=300, blank=True)
    cpanel_host = models.CharField(max_length=200, blank=True,
                                   help_text="For example server.example.com (port 2083).")
    cpanel_user = models.CharField(max_length=100, blank=True)
    cpanel_token = PlatformEncryptedCharField(max_length=500, blank=True)
    db_prefix = models.CharField(max_length=30, blank=True,
                                 help_text="cPanel's database prefix, for example tutoress_.")
    db_host = models.CharField(max_length=200, blank=True, default="localhost")
    create_subdomain = models.BooleanField(
        default=False, help_text="Also create the church's subdomain in cPanel.")
    subdomain_root = models.CharField(max_length=300, blank=True, default="public_html",
                                      help_text="Folder the cPanel subdomain points at.")
    #: DNS records for new churches (console.onboarding.Cloudflare)
    cloudflare_token = PlatformEncryptedCharField(max_length=500, blank=True)
    cloudflare_proxied = models.BooleanField(
        default=True, help_text="Send visitors through Cloudflare, not straight to the server.")
    server_ip = models.CharField(max_length=45, blank=True,
                                 help_text="The web server's IPv4 address, for DNS records.")
    signup_open = models.BooleanField(default=False)
    auto_approve = models.BooleanField(
        default=False, help_text="Set a church up as soon as its email is confirmed.")
    signup_plan_codes = models.JSONField(default=list, blank=True,
                                         help_text="Plans offered at signup; empty means all.")
    terms_version = models.CharField(max_length=20, default="draft")
    terms_text = models.TextField(blank=True)
    privacy_text = models.TextField(blank=True)
    dpa_text = models.TextField(blank=True)
    support_hours = models.PositiveSmallIntegerField(
        default=2, help_text="How long a support session lasts.")
    #: a case with no reply for this long is shown as late
    case_hours_normal = models.PositiveSmallIntegerField(default=24)
    case_hours_urgent = models.PositiveSmallIntegerField(default=4)
    #: heartbeats, written by the jobs that run on a schedule
    last_jobs_run = models.DateTimeField(null=True, blank=True)
    last_billing_daily = models.DateTimeField(null=True, blank=True)
    last_usage_run = models.DateTimeField(null=True, blank=True)
    last_health_alert = models.DateTimeField(null=True, blank=True)
    #: the monthly test restore (platform restore-test)
    last_restore_test = models.DateTimeField(null=True, blank=True)
    last_restore_test_ok = models.BooleanField(null=True, blank=True)
    last_restore_test_detail = models.TextField(blank=True)
    #: the nightly off-server copy of every church's newest backup and of the
    #: control database (platform offsite-copy); see console/offsite_copy.py
    offsite_kind = models.CharField(max_length=8, blank=True)
    #: {kind: {field: value}} as JSON, encrypted with the platform key
    offsite_config = models.TextField(blank=True)
    offsite_keep_days = models.PositiveSmallIntegerField(default=30)
    offsite_tested_at = models.DateTimeField(null=True, blank=True)
    last_offsite_copy = models.DateTimeField(null=True, blank=True)
    last_offsite_ok = models.BooleanField(null=True, blank=True)
    last_offsite_detail = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "platform settings"

    @classmethod
    def get(cls):
        obj = cls.objects.using("control").order_by("pk").first()
        if obj is None:
            obj = cls()
            obj.save(using="control")
        return obj

    def host_for(self, code):
        return f"{code}.{self.product_domain}" if self.product_domain else ""


class Signup(models.Model):
    """A church asking to join, from the signup page."""

    EMAIL = "email"           # waiting for the email to be confirmed
    PENDING = "pending"       # waiting for staff
    APPROVED = "approved"     # being set up
    DONE = "done"
    REJECTED = "rejected"
    FAILED = "failed"
    STATUSES = [(EMAIL, "Email not confirmed"), (PENDING, "Waiting for approval"),
                (APPROVED, "Being set up"), (DONE, "Set up"), (REJECTED, "Rejected"),
                (FAILED, "Set-up failed")]

    church_name = models.CharField(max_length=200)
    code = models.CharField(max_length=30, validators=[CODE_VALIDATOR],
                            help_text="The church's address: <code>.<domain>.")
    field_name = models.CharField(max_length=120, blank=True)
    location = models.CharField(max_length=200, blank=True)
    contact_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone = models.CharField(max_length=30)
    plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    terms_version = models.CharField(max_length=20)
    accepted_at = models.DateTimeField()
    ip = models.GenericIPAddressField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default=EMAIL)
    email_confirmed_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.CharField(max_length=150, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)
    church = models.ForeignKey(Church, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.church_name} ({self.code})"


class ProvisionJob(models.Model):
    """Setting up one church: database, schema, starter data, first treasurer,
    setup email. Run by the console straight away, or by the next run_jobs."""

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STATUSES = [(PENDING, "Waiting"), (RUNNING, "Running"), (DONE, "Done"),
                (FAILED, "Failed")]

    code = models.CharField(max_length=30, validators=[CODE_VALIDATOR])
    church_name = models.CharField(max_length=200)
    field_name = models.CharField(max_length=120, blank=True)
    host = models.CharField(max_length=253)
    plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    #: blank: a trial of the plan; "open": every module, no end date
    licence = models.CharField(max_length=10, default="trial")
    treasurer_name = models.CharField(max_length=150)
    treasurer_email = models.EmailField()
    treasurer_phone = models.CharField(max_length=30, blank=True)
    #: for the manual backend: a database created by hand
    db_name = models.CharField(max_length=200, blank=True)
    db_user = models.CharField(max_length=100, blank=True)
    db_password = PlatformEncryptedCharField(max_length=300, blank=True)
    #: this job found the database above empty, so what is in it now is its own
    db_checked = models.BooleanField(default=False)
    signup = models.ForeignKey(Signup, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="jobs")
    church = models.ForeignKey(Church, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    status = models.CharField(max_length=10, choices=STATUSES, default=PENDING)
    log = models.TextField(blank=True)
    error = models.TextField(blank=True)
    requested_by = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def seconds(self):
        if self.started_at and self.finished_at:
            return round((self.finished_at - self.started_at).total_seconds(), 1)
        return None


class SetupStep(models.Model):
    """One of the things left once a church is built, before it is open to the
    web (console.onboarding). Shown on the church's set-up page."""

    DNS, SUBDOMAIN, WEB, LIVE = "dns", "subdomain", "web", "live"
    BACKUP, EMAIL, LOGIN = "backup", "email", "login"
    KEYS = [(DNS, "DNS record"), (SUBDOMAIN, "Subdomain"), (WEB, "Web server"),
            (LIVE, "The address opens"), (BACKUP, "First backup"),
            (EMAIL, "Sign-in email"), (LOGIN, "First sign-in")]

    WAITING = "waiting"       # done by itself, when it can be
    TODO = "todo"             # needs a person
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STATES = [(WAITING, "Waiting"), (TODO, "For you to do"), (RUNNING, "Working"),
              (DONE, "Done"), (FAILED, "Failed")]

    job = models.ForeignKey(ProvisionJob, on_delete=models.CASCADE, related_name="steps")
    key = models.CharField(max_length=10, choices=KEYS)
    position = models.PositiveSmallIntegerField(default=0)
    state = models.CharField(max_length=8, choices=STATES, default=WAITING)
    note = models.TextField(blank=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["position"]
        unique_together = [("job", "key")]


class SupportSession(models.Model):
    """Platform staff inside a church: view only, or with edit rights while
    the church's treasurer allows it. Shown to the church on a banner and
    written to both audit logs."""

    VIEW = "view"
    EDIT = "edit"
    MODES = [(VIEW, "View only"), (EDIT, "With edit rights")]

    staff = models.ForeignKey(StaffUser, on_delete=models.PROTECT, related_name="support")
    church = models.ForeignKey(Church, on_delete=models.CASCADE, related_name="+")
    mode = models.CharField(max_length=4, choices=MODES, default=VIEW)
    reason = models.TextField()
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    entered_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @staticmethod
    def new_token():
        token = secrets.token_urlsafe(32)
        return token, token_hash(token)

    def is_live(self, now=None):
        now = now or timezone.now()
        return self.ended_at is None and self.expires_at > now


class Announcement(models.Model):
    """A message on every page of all churches or chosen ones, such as planned
    maintenance."""

    INFO = "info"
    WARNING = "warn"
    LEVELS = [(INFO, "Information"), (WARNING, "Warning")]

    title = models.CharField(max_length=120)
    body = models.TextField(blank=True)
    level = models.CharField(max_length=4, choices=LEVELS, default=INFO)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    all_churches = models.BooleanField(default=True)
    churches = models.ManyToManyField(Church, blank=True, related_name="+")
    include_training = models.BooleanField(default=False)
    created_by = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return self.title


class MigrationRun(models.Model):
    """One church's schema update during a release."""

    church = models.ForeignKey(Church, on_delete=models.CASCADE, related_name="+")
    at = models.DateTimeField(auto_now_add=True)
    version = models.CharField(max_length=40)
    ok = models.BooleanField()
    applied = models.PositiveIntegerField(default=0)
    seconds = models.FloatField(default=0)
    output = models.TextField(blank=True)
    by = models.CharField(max_length=150)

    class Meta:
        ordering = ["-at", "-id"]


class ChurchUsage(models.Model):
    """A church's figures, measured daily: no financial data."""

    church = models.OneToOneField(Church, on_delete=models.CASCADE, related_name="usage")
    office_users = models.PositiveIntegerField(default=0)
    members = models.PositiveIntegerField(default=0)
    transactions_month = models.PositiveIntegerField(default=0)
    storage_bytes = models.BigIntegerField(default=0)
    last_activity = models.DateTimeField(null=True, blank=True)
    pending_migrations = models.IntegerField(default=0)
    reachable = models.BooleanField(default=True)
    error = models.TextField(blank=True)
    measured_at = models.DateTimeField()

    @property
    def has_snapshot(self):
        # A first failed or deferred count also has a row and timestamp.
        # Only show retained figures if we have evidence of an earlier count.
        return ((self.reachable and not self.pending_migrations)
                or any((self.office_users, self.members, self.transactions_month,
                        self.last_activity)))

    @property
    def current_month_snapshot(self):
        if self.has_snapshot and timezone.localdate(self.measured_at).replace(day=1) == \
                timezone.localdate().replace(day=1):
            return self
        return None


# ---------------------------------------------------------------- support cases

class SupportCase(models.Model):
    """A question or problem a church raised, from its own site (Help and
    support) or logged by staff after a call. The church is known by its row
    here; who raised it is kept as text, because church users live in the
    church's own database."""

    OPEN = "open"
    WAITING = "waiting"
    SOLVED = "solved"
    #: how staff see each status, and how the church does
    STATUSES = [(OPEN, "Needs our reply"), (WAITING, "Waiting for the church"),
                (SOLVED, "Solved")]
    CHURCH_LABELS = {OPEN: "With support", WAITING: "Waiting for you", SOLVED: "Solved"}

    NORMAL = "normal"
    URGENT = "urgent"
    PRIORITIES = [(NORMAL, "Normal"), (URGENT, "Urgent")]

    CATEGORIES = [("question", "How do I…?"), ("problem", "Something isn't working"),
                  ("signin", "Signing in and users"), ("figures", "Figures look wrong"),
                  ("billing", "Plan and billing"), ("idea", "An idea or request")]

    church = models.ForeignKey(Church, on_delete=models.CASCADE, related_name="+")
    subject = models.CharField(max_length=150)
    category = models.CharField(max_length=10, choices=CATEGORIES, default="question")
    priority = models.CharField(max_length=6, choices=PRIORITIES, default=NORMAL)
    status = models.CharField(max_length=7, choices=STATUSES, default=OPEN)
    #: the church user's id in the church's own database; empty when staff
    #: logged the case for someone they couldn't match to a login
    church_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    raised_by = models.CharField(max_length=150)
    raised_by_email = models.EmailField(blank=True)
    #: sent from the sign-in page: nobody had signed in, so the name and the
    #: address are only what was typed. church_user_id is then the login they
    #: named, not proof of who wrote.
    from_signin = models.BooleanField(default=False)
    #: the page they were on when they asked for help
    page = models.CharField(max_length=300, blank=True)
    logged_by = models.CharField(max_length=150, blank=True,
                                 help_text="The staff member who logged it, if any.")
    assigned_to = models.ForeignKey(StaffUser, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="cases")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(default=timezone.now)
    #: since when the church has been waiting for a reply; empty once we reply
    waiting_since = models.DateTimeField(null=True, blank=True)
    first_reply_at = models.DateTimeField(null=True, blank=True)
    solved_at = models.DateTimeField(null=True, blank=True)
    #: a reply the church hasn't opened yet
    church_unread = models.BooleanField(default=False)

    class Meta:
        ordering = ["-updated_at", "-id"]
        indexes = [models.Index(fields=["status", "waiting_since"]),
                   models.Index(fields=["church", "-updated_at"])]

    def __str__(self):
        return f"{self.number} {self.subject}"

    @property
    def number(self):
        return f"C-{self.pk}"

    @property
    def church_label(self):
        return self.CHURCH_LABELS.get(self.status, self.status)


class CaseMessage(models.Model):
    """One entry in a case: from the church, from staff, an internal note
    only staff see, or something that was done (a support visit, a reset)."""

    CHURCH = "church"
    STAFF = "staff"
    NOTE = "note"
    EVENT = "event"
    KINDS = [(CHURCH, "The church"), (STAFF, "Support"), (NOTE, "Internal note"),
             (EVENT, "Event")]

    case = models.ForeignKey(SupportCase, on_delete=models.CASCADE, related_name="messages")
    kind = models.CharField(max_length=6, choices=KINDS)
    author = models.CharField(max_length=150)
    body = models.TextField()
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["at", "id"]


class CaseFile(models.Model):
    """A screenshot or document on a case. Kept in the control database, not
    in the media folder: no church's address serves it by itself, it is in the
    control backup, and it goes when its case does."""

    message = models.ForeignKey(CaseMessage, on_delete=models.CASCADE, related_name="files")
    name = models.CharField(max_length=150)
    size = models.PositiveIntegerField()
    data = models.BinaryField()

    class Meta:
        ordering = ["id"]


class OffsiteCopy(models.Model):
    """One backup file sent to the platform's off-server destination, so it
    is sent once and tidied away after the days kept."""
    name = models.CharField(max_length=255)
    #: the church's code, or "control" for the list of churches
    source = models.CharField(max_length=40)
    kind = models.CharField(max_length=8)
    #: which place it went to (offsite_copy.place_key): a copy sent to an
    #: earlier bucket or server doesn't count for a new one
    place = models.CharField(max_length=64, default="")
    remote_id = models.CharField(max_length=500)
    size = models.BigIntegerField(default=0)
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-sent_at"]
        constraints = [models.UniqueConstraint(fields=["place", "name"],
                                               name="offsite_copy_once_per_place")]

    def __str__(self):
        return self.name
