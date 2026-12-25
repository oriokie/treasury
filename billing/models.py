"""Invoices, payments and renewal reminders for church licences (SaaS plan,
phase 5).

Platform records in the control database, never in a church's own books (see
tenants.router). Everything a price or tax depends on is a setting the
platform owner edits: plan prices (tenants.Plan), add-on module prices, extra
office users, the training copy, VAT on or off with its rate, and whether
prices already include VAT.
"""
import secrets
from decimal import Decimal

from django.db import models, transaction
from django.utils import timezone

from tenants.models import Church, Licence, PlatformEncryptedCharField

ZERO = Decimal("0.00")


class BillingSettings(models.Model):
    """The platform's business details, tax, prices beyond the plan prices,
    payment details and reminder schedule. One row."""

    # --- Your business, printed on every invoice ----------------------------
    business_name = models.CharField(max_length=200, blank=True, default="")
    business_address = models.TextField(blank=True, default="")
    business_pin = models.CharField("KRA PIN", max_length=40, blank=True, default="")
    business_email = models.CharField(max_length=200, blank=True, default="")
    business_phone = models.CharField(max_length=60, blank=True, default="")
    invoice_footer = models.TextField(blank=True, default="")

    # --- Tax ----------------------------------------------------------------
    vat_enabled = models.BooleanField(default=False)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("16.00"))
    vat_label = models.CharField(max_length=20, default="VAT")
    prices_include_vat = models.BooleanField(
        default=False, help_text="On: the prices you set already include VAT. "
                                 "Off: VAT is added on top.")

    # --- Numbering and timing -----------------------------------------------
    invoice_prefix = models.CharField(max_length=10, default="INV")
    credit_note_prefix = models.CharField(max_length=10, default="CN")
    receipt_prefix = models.CharField(max_length=10, default="RCT")
    invoice_days_before = models.PositiveSmallIntegerField(
        default=30, help_text="Days before a licence ends that its renewal invoice is raised.")
    default_term = models.CharField(
        max_length=10, choices=[("monthly", "Monthly"), ("annual", "Annual")],
        default="annual", help_text="Term invoiced when a trial or open licence renews.")
    #: days relative to the licence end date (negative: before)
    reminder_days = models.JSONField(default=list, blank=True)
    remind_by_email = models.BooleanField(default=True)
    remind_by_sms = models.BooleanField(default=False)

    # --- Prices beyond the plan price (per term) ----------------------------
    #: {"loans": {"monthly": "500", "annual": "5000"}, ...}
    module_prices = models.JSONField(default=dict, blank=True)
    extra_staff_monthly = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    extra_staff_annual = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    training_monthly = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    training_annual = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    # --- Bank details, printed on invoices ----------------------------------
    bank_name = models.CharField(max_length=120, blank=True, default="")
    bank_branch = models.CharField(max_length=120, blank=True, default="")
    bank_account_name = models.CharField(max_length=200, blank=True, default="")
    bank_account_number = models.CharField(max_length=60, blank=True, default="")
    bank_swift = models.CharField(max_length=20, blank=True, default="")

    # --- Cash, settled by hand -----------------------------------------------
    cash_enabled = models.BooleanField(
        default=False, help_text="Offer cash on invoices and the church's Plan and billing "
                                 "page. Staff record each cash payment on the invoice.")
    cash_instructions = models.TextField(
        blank=True, default="",
        help_text="Where and to whom cash is paid, printed on invoices. For example: "
                  "at our office in Nairobi, Monday to Friday; ask for a receipt.")

    # --- M-Pesa (Safaricom Daraja) ------------------------------------------
    mpesa_enabled = models.BooleanField(default=False)
    mpesa_environment = models.CharField(
        max_length=10, choices=[("sandbox", "Sandbox"), ("production", "Production")],
        default="sandbox")
    mpesa_shortcode = models.CharField("Paybill number", max_length=20, blank=True, default="")
    mpesa_consumer_key = PlatformEncryptedCharField(max_length=500, blank=True, default="")
    mpesa_consumer_secret = PlatformEncryptedCharField(max_length=500, blank=True, default="")
    mpesa_passkey = PlatformEncryptedCharField(max_length=500, blank=True, default="")
    #: a secret in the callback addresses, so only Safaricom (told the address
    #: when it is registered) can post payments
    callback_token = models.CharField(max_length=64, blank=True, default="")
    public_base_url = models.CharField(
        max_length=200, blank=True, default="",
        help_text="The platform's own address for payment callbacks, e.g. "
                  "https://billing.example.org")

    # --- The platform's own SMS, for reminders ------------------------------
    sms_api_url = models.CharField(max_length=200, blank=True,
                                   default="https://quicksms.advantasms.com")
    sms_api_key = PlatformEncryptedCharField(max_length=500, blank=True, default="")
    sms_partner_id = models.CharField(max_length=40, blank=True, default="")
    sms_shortcode = models.CharField(max_length=40, blank=True, default="")

    updated_at = models.DateTimeField(auto_now=True)

    DEFAULT_REMINDER_DAYS = [-14, -7, -1, 0, 7, 14, 30, 60, 90]

    class Meta:
        verbose_name_plural = "billing settings"

    def __str__(self):
        return "Billing settings"

    @classmethod
    def get(cls):
        obj = cls.objects.using("control").filter(pk=1).first()
        if obj is None:
            obj = cls(pk=1, reminder_days=list(cls.DEFAULT_REMINDER_DAYS),
                      callback_token=secrets.token_urlsafe(24))
            obj.save(using="control")
        return obj

    def schedule(self):
        days = self.reminder_days if isinstance(self.reminder_days, list) else []
        out = []
        for d in days or self.DEFAULT_REMINDER_DAYS:
            try:
                out.append(int(d))
            except (TypeError, ValueError):
                continue
        return sorted(set(out))

    def module_price(self, key, term):
        entry = (self.module_prices or {}).get(key) or {}
        try:
            return Decimal(str(entry.get(term, "0") or "0"))
        except Exception:  # noqa: BLE001
            return ZERO


class ChurchBilling(models.Model):
    """Who receives a church's invoices and reminders, and a pause."""

    church = models.OneToOneField(Church, on_delete=models.CASCADE, related_name="billing")
    contact_name = models.CharField(max_length=200, blank=True, default="")
    email = models.CharField(max_length=200, blank=True, default="",
                             help_text="Comma-separated for several.")
    phone = models.CharField(max_length=60, blank=True, default="")
    address = models.TextField(blank=True, default="")
    kra_pin = models.CharField(max_length=40, blank=True, default="")
    reminders_paused_until = models.DateField(null=True, blank=True)
    pause_reason = models.CharField(max_length=200, blank=True, default="")

    def __str__(self):
        return f"Billing for {self.church_id}"

    @classmethod
    def for_church(cls, church):
        obj = cls.objects.using("control").filter(church=church).first()
        if obj is None:
            obj = cls(church=church, contact_name=church.name)
            obj.save(using="control")
        return obj

    def paused(self, today=None):
        today = today or timezone.localdate()
        return bool(self.reminders_paused_until and self.reminders_paused_until >= today)


class NumberSequence(models.Model):
    """One running number per document type and year, never reused."""

    key = models.CharField(max_length=20)
    year = models.PositiveSmallIntegerField()
    last = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = [("key", "year")]

    @classmethod
    def next(cls, key, prefix, year):
        with transaction.atomic(using="control"):
            seq, _ = cls.objects.using("control").select_for_update().get_or_create(
                key=key, year=year)
            seq.last += 1
            seq.save(using="control", update_fields=["last"])
            return f"{prefix}-{year}-{seq.last:04d}"


class Invoice(models.Model):
    DRAFT = "draft"
    SENT = "sent"
    PART_PAID = "part_paid"
    PAID = "paid"
    VOID = "void"
    STATUS_CHOICES = [(DRAFT, "Draft"), (SENT, "Sent"), (PART_PAID, "Part paid"),
                      (PAID, "Paid"), (VOID, "Void")]

    RENEWAL = "renewal"
    CHANGE = "change"
    MANUAL = "manual"
    KIND_CHOICES = [(RENEWAL, "Renewal"), (CHANGE, "Mid-term change"), (MANUAL, "Other")]

    number = models.CharField(max_length=30, unique=True, null=True, blank=True)
    church = models.ForeignKey(Church, on_delete=models.PROTECT, related_name="invoices")
    licence = models.ForeignKey(Licence, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="invoices")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=MANUAL)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    issue_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    term = models.CharField(max_length=10, blank=True, default="")
    plan_code = models.CharField(max_length=30, blank=True, default="")

    currency = models.CharField(max_length=3, default="KES")
    vat_enabled = models.BooleanField(default=False)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    vat_label = models.CharField(max_length=20, default="VAT")
    prices_include_vat = models.BooleanField(default=False)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    amount_credited = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    bill_to_name = models.CharField(max_length=200, blank=True, default="")
    bill_to_address = models.TextField(blank=True, default="")
    bill_to_email = models.CharField(max_length=200, blank=True, default="")
    bill_to_phone = models.CharField(max_length=60, blank=True, default="")
    bill_to_pin = models.CharField(max_length=40, blank=True, default="")
    #: what the church types as the M-Pesa account number: the invoice number
    #: without its dashes, unique
    payment_reference = models.CharField(max_length=30, unique=True, null=True, blank=True)
    notes = models.TextField(blank=True, default="")

    #: the licence was extended for this invoice (once only)
    applied_at = models.DateTimeField(null=True, blank=True)
    created_by = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.CharField(max_length=200, blank=True, default="")
    #: "<licence id>:<period start>" on a live renewal invoice, cleared when
    #: it is voided: the database keeps one renewal invoice per licence term
    #: even when the daily run and staff raise one at the same moment
    renewal_key = models.CharField(max_length=40, unique=True, null=True, blank=True,
                                   editable=False)

    class Meta:
        ordering = ["-issue_date", "-pk"]
        indexes = [models.Index(fields=["status", "due_date"])]

    def __str__(self):
        return self.number or f"Draft invoice {self.pk}"

    def save(self, *args, **kwargs):
        # a void invoice (voided, or credited in full) never holds its term:
        # a replacement may be raised
        if self.status == self.VOID and self.renewal_key is not None:
            self.renewal_key = None
            fields = kwargs.get("update_fields")
            if fields is not None and "renewal_key" not in fields:
                kwargs["update_fields"] = list(fields) + ["renewal_key"]
        super().save(*args, **kwargs)

    @property
    def balance(self):
        return self.total - self.amount_paid - self.amount_credited

    def is_overdue(self, today=None):
        today = today or timezone.localdate()
        return (self.status in (self.SENT, self.PART_PAID) and self.due_date is not None
                and today > self.due_date and self.balance > 0)

    @property
    def status_label(self):
        if self.is_overdue():
            return "Overdue"
        if self.status == self.SENT and self.sent_at is None:
            return "Issued"
        return self.get_status_display()


class InvoiceLine(models.Model):
    PLAN = "plan"
    MODULE = "module"
    STAFF = "staff"
    TRAINING = "training"
    OTHER = "other"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveSmallIntegerField(default=0)
    kind = models.CharField(max_length=10, default=OTHER)
    module_key = models.CharField(max_length=30, blank=True, default="")
    description = models.CharField(max_length=300)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1"))
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    #: as priced: before VAT, or including it when prices include VAT
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    class Meta:
        ordering = ["position", "pk"]


class CreditNote(models.Model):
    """Corrects an issued invoice: an invoice is never edited or deleted once
    sent."""

    number = models.CharField(max_length=30, unique=True)
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="credit_notes")
    issue_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2,
                                 help_text="Including VAT, as it reduces the invoice total.")
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    reason = models.CharField(max_length=300)
    created_by = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issue_date", "-pk"]

    def __str__(self):
        return self.number


class Payment(models.Model):
    MPESA_PAYBILL = "mpesa_c2b"
    MPESA_PROMPT = "mpesa_stk"
    BANK = "bank"
    CASH = "cash"
    CARD = "card"
    OTHER = "other"
    METHOD_CHOICES = [(MPESA_PAYBILL, "M-Pesa paybill"), (MPESA_PROMPT, "M-Pesa prompt"),
                      (BANK, "Bank transfer"), (CASH, "Cash"), (CARD, "Card"),
                      (OTHER, "Other")]
    #: recorded by platform staff rather than arriving by itself
    STAFF_METHODS = (BANK, CASH, OTHER)

    church = models.ForeignKey(Church, null=True, blank=True, on_delete=models.PROTECT,
                               related_name="payments")
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.PROTECT,
                                related_name="payments")
    method = models.CharField(max_length=10, choices=METHOD_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="KES")
    received_at = models.DateTimeField()
    #: the M-Pesa transaction code or bank reference; one payment each
    reference = models.CharField(max_length=60, blank=True, default="")
    #: the account number the payer typed, as typed
    account_text = models.CharField(max_length=60, blank=True, default="")
    payer_name = models.CharField(max_length=200, blank=True, default="")
    payer_phone = models.CharField(max_length=30, blank=True, default="")
    receipt_number = models.CharField(max_length=30, unique=True, null=True, blank=True)
    receipt_sent_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True, default="")
    raw = models.JSONField(default=dict, blank=True)
    recorded_by = models.CharField(max_length=150, blank=True, default="")
    #: cash: who took the money, and the day it was paid into the bank
    received_by = models.CharField(max_length=150, blank=True, default="")
    banked_on = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    #: one row per real transaction, kept unique by the database itself: an
    #: M-Pesa code counts once whichever callback (paybill or prompt) brings
    #: it. Empty when there is no reference. A plain unique column, because
    #: MySQL ignores unique constraints with a condition.
    dedupe_key = models.CharField(max_length=80, unique=True, null=True, blank=True,
                                  editable=False)

    MPESA_METHODS = (MPESA_PAYBILL, MPESA_PROMPT)

    class Meta:
        ordering = ["-received_at", "-pk"]

    def __str__(self):
        return f"{self.get_method_display()} {self.reference or self.pk}"

    @classmethod
    def key_for(cls, method, reference):
        reference = (reference or "").strip()
        if not reference:
            return None
        if method in cls.MPESA_METHODS:
            return f"mpesa:{reference.upper()}"[:80]
        return f"{method}:{reference}"[:80]

    def save(self, *args, **kwargs):
        self.dedupe_key = self.key_for(self.method, self.reference)
        if "update_fields" in kwargs and kwargs["update_fields"] is not None \
                and "reference" in kwargs["update_fields"]:
            kwargs["update_fields"] = list(kwargs["update_fields"]) + ["dedupe_key"]
        super().save(*args, **kwargs)


class PaymentPrompt(models.Model):
    """An M-Pesa payment prompt (STK push) sent to a treasurer's phone."""

    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="prompts")
    phone = models.CharField(max_length=20)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    merchant_request_id = models.CharField(max_length=80, blank=True, default="")
    checkout_request_id = models.CharField(max_length=80, unique=True, null=True, blank=True)
    status = models.CharField(max_length=10, default=PENDING)
    result_code = models.CharField(max_length=20, blank=True, default="")
    result_desc = models.CharField(max_length=300, blank=True, default="")
    requested_by = models.CharField(max_length=150, blank=True, default="")
    raw = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class ReminderLog(models.Model):
    """Every renewal reminder, sent or not. One per licence end date, day,
    channel and recipient, so a reminder is never sent twice."""

    SENT = "sent"
    FAILED = "failed"

    church = models.ForeignKey(Church, on_delete=models.CASCADE, related_name="reminders")
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.SET_NULL)
    licence_end = models.DateField()
    day = models.SmallIntegerField(help_text="Days from the licence end date.")
    channel = models.CharField(max_length=10)
    recipient = models.CharField(max_length=200)
    status = models.CharField(max_length=10, default=SENT)
    subject = models.CharField(max_length=200, blank=True, default="")
    detail = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]
        unique_together = [("church", "licence_end", "day", "channel", "recipient")]
