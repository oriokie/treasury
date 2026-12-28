from django.db import models
from decimal import Decimal, ROUND_DOWN, InvalidOperation
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from simple_history.models import HistoricalRecords


class UnconfiguredSplitError(ValidationError):
    """A split exists but has no component funds to receive the money."""


class BulkPostingError(RuntimeError):
    """The source update and its associated journal changes were rolled back."""


class SplitFund(models.Model):
    """A collection a member gives as one lump sum that is split, by percentage,
    across several real funds — e.g. Combined Offering = 50% Trust + 50% Local.

    Giving to a split fund (by cash entry, envelope line, or a bank reference)
    is expanded into one ledger posting per component.
    """
    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(unique=True, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify
            self.slug = slugify(self.name)[:50]
        super().save(*args, **kwargs)

    @property
    def percent_total(self):
        return sum((c.percent for c in self.components.all()), Decimal(0))

    def split(self, amount):
        """Return positive [(department, amount), …] summing exactly to amount.

        An unconfigured split returns an empty list. Posting callers must use
        ``allocation_parts`` to refuse that state instead of losing the gift.
        Allocate whole cents first, then distribute the remaining cents to
        the largest fractional remainders (ties use component order). Rounding
        each leg independently and dumping the difference on the last fund
        can make that fund negative: 0.02 split four ways at 25% used to be
        0.01 + 0.01 + 0.01 - 0.01.
        """
        try:
            amount = Decimal(amount)
            if not amount.is_finite() or amount <= 0 or amount.quantize(Decimal("0.01")) != amount:
                raise ValueError
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("A split needs a positive amount in whole cents.")
        comps = list(self.components.select_related("department").all())
        if not comps:
            return []  # unconfigured is distinct from a malformed percentage set
        if any(not c.percent.is_finite() or c.percent < 0 or c.percent > 100 for c in comps):
            raise ValidationError(f"The split '{self.name}' has a component outside 0–100%.")
        total = sum((c.percent for c in comps), Decimal(0))
        if total != Decimal(100):
            raise ValidationError(
                f"The split '{self.name}' is set up to divide "
                f"{total}% of what it receives, not 100%. "
                f"Correct the split before allocating money through it.")
        cents = int(amount * 100)
        precise = [Decimal(cents) * c.percent / Decimal(100) for c in comps]
        shares = [int(n.to_integral_value(rounding=ROUND_DOWN)) for n in precise]
        remaining = cents - sum(shares)
        for i in sorted(range(len(comps)), key=lambda i: precise[i] - shares[i],
                        reverse=True)[:remaining]:
            shares[i] += 1
        # Zero-value legs are not receipts. Keeping them creates invalid money
        # rows in the bank importer, whereas dropping them loses no value.
        return [(c.department, Decimal(n) / 100) for c, n in zip(comps, shares) if n]

    def allocation_parts(self, amount):
        """The posting contract: one or more positive legs, or a refusal.

        ``split()`` retains its empty-list meaning for unconfigured splits so
        configuration and preview callers can distinguish them from malformed
        percentages. A money-writing caller must never interpret that empty
        list as a completed allocation.
        """
        parts = self.split(amount)
        if not parts:
            raise UnconfiguredSplitError(f"The split '{self.name}' has no component funds.")
        return parts


class SplitComponent(models.Model):
    split_fund = models.ForeignKey(SplitFund, on_delete=models.CASCADE,
                                   related_name="components")
    department = models.ForeignKey("departments.Department", on_delete=models.PROTECT)
    percent = models.DecimalField(max_digits=5, decimal_places=2,
                                  help_text="e.g. 50.00 for 50%.")

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.split_fund} → {self.department} {self.percent}%"


class AllocationRule(models.Model):
    """Maps a normalised payment reference to a department (or a split fund).
    SEED rules are trusted (AUTO); LEARNED rules come from the review queue."""

    class Source(models.TextChoices):
        SEED = "SEED", "Seeded"
        LEARNED = "LEARNED", "Learned"

    class MatchType(models.TextChoices):
        EXACT = "EXACT", "Matches exactly"
        STARTS = "STARTS", "Starts with"
        ENDS = "ENDS", "Ends with"
        CONTAINS = "CONTAINS", "Contains"
        REGEX = "REGEX", "Matches a pattern (regex)"

    match_type = models.CharField(max_length=8, choices=MatchType.choices,
                                  default=MatchType.EXACT)

    reference = models.CharField(max_length=60, db_index=True)  # normalised/lowercased
    valid_from = models.DateField(null=True, blank=True,
        help_text="First date this rule applies. Blank = no lower bound.")
    valid_to = models.DateField(null=True, blank=True,
        help_text="Last date this rule applies. Blank = no upper bound. "
                  "Leave both blank for a permanent rule (any period).")
    department = models.ForeignKey("departments.Department", on_delete=models.CASCADE,
                                   null=True, blank=True)
    split_fund = models.ForeignKey(SplitFund, on_delete=models.CASCADE,
                                   null=True, blank=True,
                                   help_text="If set, the reference splits across funds.")
    source = models.CharField(max_length=8, choices=Source.choices, default=Source.LEARNED)
    archived = models.BooleanField(default=False, db_index=True,
        help_text="Archived rules are kept for the audit trail but no longer "
                  "used to allocate new giving.")
    archived_at = models.DateTimeField(null=True, blank=True)
    history = HistoricalRecords()
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_period(self):
        return bool(self.valid_from or self.valid_to)

    @property
    def is_expired(self):
        """A temporary rule whose validity window has ended."""
        import datetime as _d
        return bool(self.valid_to and self.valid_to < _d.date.today())

    def archive(self):
        from django.utils import timezone
        if not self.archived:
            self.archived = True
            self.archived_at = timezone.now()
            self.save(update_fields=["archived", "archived_at"])

    def restore(self):
        if self.archived:
            self.archived = False
            self.archived_at = None
            self.save(update_fields=["archived", "archived_at"])

    def covers(self, date):
        """True if this rule applies on the given date (permanent rules always do)."""
        if not self.is_period:
            return True
        if date is None:
            return False
        if self.valid_from and date < self.valid_from:
            return False
        if self.valid_to and date > self.valid_to:
            return False
        return True

    class Meta:
        ordering = ["reference"]

    def __str__(self):
        target = self.split_fund or self.department
        return f"{self.reference} -> {target}"


class NarrationRule(models.Model):
    """A dated suggestion for human review. Never an automatic posting rule."""
    phrase = models.CharField(max_length=100)
    department = models.ForeignKey("departments.Department", on_delete=models.CASCADE)
    valid_from = models.DateField()
    valid_to = models.DateField()
    created_by = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    archived = models.BooleanField(default=False)
    history = HistoricalRecords()

    class Meta:
        ordering = ["-valid_from", "-pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(valid_to__gte=models.F("valid_from")),
                                   name="narration_period_order"),
        ]


class DevGroupPattern(models.Model):
    """A configurable regex used to recognise development-group contributions in
    bank narrations (e.g. 'DEVGR7', 'dev grp 11', 'DEV GP39'). Patterns are
    matched against the normalised (lowercased, spaces removed) reference.

    - NUMBERED patterns must contain one capturing group for the group number;
      a match routes the gift to that development group.
    - WORD patterns just flag the reference as development (no number) so it is
      booked to the development fund and queued for a group to be assigned.

    Replaces the previously hard-coded regexes so treasurers can manage the
    spellings without a code change."""
    class Kind(models.TextChoices):
        NUMBERED = "NUMBERED", "Captures a group number"
        WORD = "WORD", "Development marker (no number)"

    label = models.CharField(max_length=60,
        help_text="A short name for this pattern, e.g. 'dev/grp + number'.")
    pattern = models.CharField(max_length=200,
        help_text="Python regex, matched against the normalised reference "
                  "(lowercase, no spaces). NUMBERED patterns need one (…) group "
                  "for the number.")
    kind = models.CharField(max_length=10, choices=Kind.choices,
                            default=Kind.NUMBERED)
    enabled = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=100,
        help_text="Lower numbers are tried first.")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.label

    def clean(self):
        import re
        from django.core.exceptions import ValidationError
        try:
            rx = re.compile(self.pattern)
        except re.error as exc:
            raise ValidationError({"pattern": f"Invalid regular expression: {exc}"})
        if self.kind == self.Kind.NUMBERED and rx.groups < 1:
            raise ValidationError({"pattern": "A numbered pattern needs a capturing "
                "group '(\\d+)' for the group number."})


class DevGroupExemption(models.Model):
    """A reference that would match a development-group pattern, but must not
    be treated as development giving.

    Patterns alone cannot tell ``aymissiongrp2`` (Adventist Youth Mission
    group 2) from ``devgrp2``. An exemption opts that narration out before
    the patterns run. Conditions are evaluated against the normalised
    reference (lowercase, no spaces), the same string the patterns see.

    - STARTS: the reference begins with the value (e.g. ``aymission``).
    - LACKS: the reference does not contain the value (e.g. exempt when
      ``dev`` is missing — so ``grp2`` alone is ignored, ``devgrp2`` still
      matches).
    - CONTAINS: the reference contains the value (e.g. ``ministry``).
    - REGEX: the value is a regular expression that matches the reference.
    """
    class Kind(models.TextChoices):
        STARTS = "STARTS", "Starts with"
        LACKS = "LACKS", "Does not contain"
        CONTAINS = "CONTAINS", "Contains"
        REGEX = "REGEX", "Regular expression"

    label = models.CharField(max_length=60,
        help_text="A short name, e.g. 'AY Mission groups'.")
    kind = models.CharField(max_length=10, choices=Kind.choices,
                            default=Kind.STARTS)
    value = models.CharField(max_length=120,
        help_text="Matched against the normalised reference. For Starts with / "
                  "Contains / Does not contain, spaces are ignored and case does "
                  "not matter. For a regular expression, write the pattern as-is.")
    enabled = models.BooleanField(default=True)
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.label

    def clean(self):
        import re
        from django.core.exceptions import ValidationError
        value = (self.value or "").strip()
        if not value:
            raise ValidationError({"value": "Enter the text or pattern to match."})
        if self.kind == self.Kind.REGEX:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValidationError({"value": f"Invalid regular expression: {exc}"})
        else:
            # Store the same normalised form detect_dev_group will compare against.
            self.value = re.sub(r"\s+", "", value.lower())

    def matches(self, normalised_reference):
        """True when this exemption applies to the normalised reference."""
        import re
        s = normalised_reference or ""
        v = self.value or ""
        if self.kind == self.Kind.STARTS:
            return bool(v) and s.startswith(v)
        if self.kind == self.Kind.CONTAINS:
            return bool(v) and v in s
        if self.kind == self.Kind.LACKS:
            return bool(v) and v not in s
        if self.kind == self.Kind.REGEX:
            try:
                return bool(re.search(v, s))
            except re.error:
                return False
        return False


class TransactionQuerySet(models.QuerySet):
    """One canonical definition of which rows count, so every report agrees."""
    def active(self):
        # exclude reversed originals and their contra entries (the 'live' set)
        return self.filter(is_reversed=False, is_reversal=False)

    def confirmed_credits(self):
        # recognised donations only: confirmed, not reversed, not a contra
        return self.active().filter(direction="CREDIT", confirmed=True)

    def signed_cash_total(self):
        """Aggregate the queryset's true effect on cash, signed the ONE
        canonical way (see Transaction.signed_cash_case): reversals invert
        the original sign, bank-memo and banking rows are zero. Every running balance, cash book
        and export total should use this (or the Case directly) rather than
        re-deriving the signs — re-derivation is exactly how the reversal and
        memo double-counts happened."""
        from decimal import Decimal
        from django.db.models import Sum
        agg = self.aggregate(total=Sum(Transaction.signed_cash_case()))
        return agg["total"] or Decimal(0)


class Transaction(models.Model):
    """The central ledger row. Every receipt and bank debit lives here."""

    @classmethod
    def review_credits(cls):
        """Rows that can still be resolved from the giving queue."""
        return models.Q(allocation_status=cls.Status.REVIEW, direction=cls.Direction.CREDIT,
                        is_reversed=False, is_reversal=False, is_banking=False,
                        processed_via_envelope=False, manual_receipt=False)

    @classmethod
    def review_debits(cls):
        return models.Q(allocation_status=cls.Status.REVIEW, direction=cls.Direction.DEBIT,
                        channel=cls.Channel.BANK, is_reversed=False, is_reversal=False)

    class Channel(models.TextChoices):
        BANK = "BANK", "Bank / M-Pesa"
        CASH = "CASH", "Cash"
        ENVELOPE = "ENVELOPE", "Envelope"

    class Status(models.TextChoices):
        AUTO = "AUTO", "Auto-allocated"
        LEARNED = "LEARNED", "Learned rule"
        MANUAL = "MANUAL", "Manual"
        REVIEW = "REVIEW", "Needs review"

    class Direction(models.TextChoices):
        CREDIT = "CREDIT", "Credit (giving)"
        DEBIT = "DEBIT", "Debit (outflow)"

    date = models.DateField(db_index=True)
    sabbath_week = models.PositiveSmallIntegerField(null=True, blank=True)
    service_sabbath = models.DateField(null=True, blank=True, db_index=True,
        help_text="The Sabbath this contribution is credited to (honours the count cutoff). "
                  "May differ from the transaction date for late/after-cutoff contributions.)")  # 1..5
    channel = models.CharField(max_length=8, choices=Channel.choices)
    direction = models.CharField(max_length=6, choices=Direction.choices,
                                 default=Direction.CREDIT)
    amount = models.DecimalField(max_digits=12, decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Always positive; reversals create an explicit contra entry via reverse().")
    confirmed = models.BooleanField(default=True, db_index=True,
        help_text="Auto-allocated imports may be held unconfirmed until a treasurer "
                  "reviews them; unconfirmed rows do not affect balances or the ledger.")

    department = models.ForeignKey("departments.Department", null=True,
                                   on_delete=models.PROTECT, db_index=True)
    dev_group = models.ForeignKey("departments.DevelopmentGroup", null=True, blank=True,
                                  on_delete=models.SET_NULL, related_name="transactions")
    member = models.ForeignKey("members.Member", null=True, blank=True,
                               on_delete=models.SET_NULL)
    # When True, ``member`` is who the gift is *for* (from a match code in the
    # reference); ``payer_name`` / ``payer_phone`` are who actually paid. Lets
    # development-group tallies and pledges credit the recipient while the
    # statement still shows the payer.
    attributed_via_code = models.BooleanField(
        default=False, db_index=True,
        help_text="Gift credited to member via a match code; payer_* is who paid.")

    reference = models.CharField(max_length=60, blank=True)
    payer_name = models.CharField(max_length=120, blank=True)
    payer_phone = models.CharField(max_length=12, blank=True)

    core_ref = models.CharField(max_length=40, unique=True, null=True, blank=True)
    bank_receipt = models.CharField(max_length=20, unique=True, null=True, blank=True)
    mpesa_ref = models.CharField(max_length=30, blank=True, db_index=True,
                                 help_text="M-Pesa / channel reference from the statement.")
    split_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="split_children",
        help_text="Set on every row split_into() creates, pointing at the ORIGINAL "
                  "entry (which keeps its own id and is never itself split_of anything). "
                  "The authoritative way to find a split's siblings — see "
                  "split_siblings() — rather than inferring the relationship from "
                  "shared reference text, which two different people's unrelated "
                  "payments can coincidentally share.")
    processed_via_envelope = models.BooleanField(
        default=False, db_index=True,
        help_text="A SYSTEM envelope record exists for this bank entry (it was "
                  "receipted through the app). Set by the receipt-bank-giving pull "
                  "and the per-contribution receipt action. Kept out of the receipting flow "
                  "so it isn't receipted twice.")
    manual_receipt = models.BooleanField(
        default=False, db_index=True,
        help_text="This bank entry was receipted MANUALLY on paper (e.g. a "
                  "hand-written envelope) with no link to the ledger. No system "
                  "envelope is created. Kept out of both the review queue and the "
                  "receipt-bank-giving pull so it is never receipted again. "
                  "Reversible — untick to make it eligible for a system receipt.")
    sabbath_confirm_pending = models.BooleanField(
        default=False, db_index=True,
        help_text="Set by the statement importer when the contribution's service Sabbath "
                  "had already passed on the day of import; the treasurer confirms "
                  "whether it stays on that Sabbath or moves to the next.")
    statement_import = models.ForeignKey("statements.StatementImport", null=True,
                                         blank=True, on_delete=models.SET_NULL,
                                         related_name="transactions")
    bank_account = models.ForeignKey("statements.BankAccount", null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name="transactions",
                                     help_text="Which bank account this entry belongs to.")

    allocation_status = models.CharField(max_length=8, choices=Status.choices,
                                         db_index=True)
    raw_narration = models.TextField(blank=True)

    claimed_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="claimed_txns")
    claimed_at = models.DateTimeField(null=True, blank=True)

    is_reversed = models.BooleanField(default=False)
    reversed_at = models.DateTimeField(null=True, blank=True)
    is_reversal = models.BooleanField(default=False, help_text="A contra entry that reverses another.")
    excluded_from_income = models.BooleanField(default=False, db_index=True,
        help_text="A capital receipt (e.g. asset-disposal proceeds) — real cash in "
                  "the fund, but not operating income, so it is kept out of the "
                  "Income & Expenditure statement (only the gain/loss is shown there).")
    is_banking = models.BooleanField(default=False, db_index=True,
        help_text="A banking/deposit entry: the bank credit that is the OTHER LEG "
                  "of cash already receipted (e.g. Sabbath cash counted, then "
                  "deposited). It reconciles the bank statement line so the "
                  "register matches, but it is NOT income and belongs to NO fund "
                  "— the income and the fund balance were recognised when the cash "
                  "was counted, and recognising them again on deposit would "
                  "double-count. Always department=None, excluded_from_income=True. "
                  "It counts toward the bank position (the money really is at the "
                  "bank) but nowhere else.")
    name_not_required = models.BooleanField(
        default=False, db_index=True,
        help_text="Treasurer has dismissed this bank credit from the nameless "
                  "queue — leave it unlinked (e.g. anonymous gift, or not a "
                  "personal contribution). Does not invent a member.")

    # Campaign fallback allocation (e.g. camp-meeting expense contributions
    # matched to a group when the normal rules miss). Kept on the row so the
    # group is reportable; cleared (SET_NULL) if the campaign is later deleted.
    campaign = models.ForeignKey("giving.Campaign", null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name="transactions")
    campaign_group = models.CharField(max_length=40, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    history = HistoricalRecords()
    objects = TransactionQuerySet.as_manager()

    def save(self, *args, **kwargs):
        # keep names in a consistent uppercase register
        if self.payer_name:
            self.payer_name = " ".join(self.payer_name.upper().split())
        # default the service Sabbath: a gift for an already-closed Sabbath rolls
        # to the next open one, so a counted Sabbath is never reopened. The real
        # transaction date is never changed.
        if self.service_sabbath is None and self.date:
            import datetime as _dt
            d = self.date
            if isinstance(d, str):
                try:
                    d = _dt.date.fromisoformat(d)
                except ValueError:
                    d = None
            if isinstance(d, _dt.date):
                from core.models import service_sabbath_for
                self.service_sabbath = service_sabbath_for(d)
        super().save(*args, **kwargs)

    def reverse(self, user, reason=""):
        """Create a contra posting that nets this entry to zero, keeping both for
        the audit trail. Never deletes. Returns the contra Transaction."""
        from django.db import transaction
        from django.utils import timezone

        reason_limit = TransactionReversal._meta.get_field("reason").max_length

        # A reversal is three coupled writes (contra, original and its audit
        # record), plus ledger/history signals. Lock and re-read the original
        # inside the transaction: another browser may have reversed it after
        # this instance was fetched. Failure anywhere must restore the books.
        with transaction.atomic():
            current = Transaction.objects.select_for_update().get(pk=self.pk)
            from core.models import period_locked
            if period_locked(current.date):
                raise ValueError("This entry belongs to a locked period.")
            if current.is_reversed:
                raise ValueError("This entry has already been reversed.")
            if current.is_reversal:
                raise ValueError("A reversal entry cannot itself be reversed.")
            contra = Transaction.objects.create(
                date=current.date, sabbath_week=current.sabbath_week,
                channel=current.channel, direction=current.direction,
                amount=current.amount, department=current.department,
                dev_group=current.dev_group, member=current.member,
                reference=current.reference, payer_name=current.payer_name,
                payer_phone=current.payer_phone, confirmed=current.confirmed,
                allocation_status=Transaction.Status.MANUAL, is_reversal=True,
                raw_narration=f"[Reversal of #{current.pk}] {reason}".strip())
            current.is_reversed = True
            current.reversed_at = timezone.now()
            current.save(update_fields=["is_reversed", "reversed_at"])
            # The full reason is in the contra's TextField narration above.
            # Keep the existing audit summary within its bounded CharField.
            TransactionReversal.objects.create(
                original=current, contra=contra, reason=reason[:reason_limit], created_by=user)
        self.is_reversed = current.is_reversed
        self.reversed_at = current.reversed_at
        return contra

    def strict_split_siblings(self):
        """Like split_siblings(), but deliberately narrower: only matches by
        a bank-assigned unique identifier (the core_ref base, or an exact
        M-Pesa reference) — never the loose "same reference text + date"
        fallback split_siblings() also checks.

        That fallback exists because a CASH entry has no bank identifier at
        all, so cash-side split cascades (e.g. deleting a cash entry and its
        siblings) genuinely need it. But a plain reference like "tithe" or
        "offering" is payer-entered free text, not a unique identifier —
        two completely unrelated people can easily enter the same one on
        the same day, and reference-based matching would wrongly treat them
        as parts of the same split. Used by "send back to review", which
        must never combine two different people's unrelated gifts into one
        entry just because they typed the same word.

        Checks the real split_of relationship FIRST — see split_siblings()'s
        own docstring for why that is the authoritative source and text
        matching is only ever a fallback for data that predates it.
        """
        real = self._real_split_siblings()
        if real is not None:
            return real
        base = None
        if self.core_ref:
            base = self.core_ref.split("-S")[0]
        q = models.Q(pk__in=[])
        if base:
            q |= models.Q(core_ref=base) | models.Q(core_ref__startswith=f"{base}-S")
        if self.mpesa_ref:
            q |= models.Q(mpesa_ref__iexact=self.mpesa_ref, date=self.date)
        if not base and not self.mpesa_ref:
            return Transaction.objects.none()
        return Transaction.objects.filter(
            q, channel=self.channel, direction=self.direction,
            is_reversal=False, is_reversed=False).exclude(pk=self.pk)

    def _real_split_siblings(self):
        """The split_of-based answer, or None if this row has no such link at
        all (a genuinely unsplit entry, or one created before this field
        existed) — in which case the caller falls back to text inference.
        Returns an actual queryset (possibly empty) once a link is found, so
        an entry that WAS split but no longer has any live siblings still
        correctly reports "none", rather than falling through to a much
        less reliable text-based guess.
        """
        if self.split_of_id:
            return (Transaction.objects.filter(
                        models.Q(pk=self.split_of_id) | models.Q(split_of_id=self.split_of_id))
                    .exclude(pk=self.pk))
        if self.split_children.exists():
            return self.split_children.exclude(pk=self.pk)
        return None

    def split_siblings(self):
        """Other ledger rows that are parts of the SAME split contribution as this one.

        Checks the real `split_of` relationship FIRST (see that field's own
        docstring) — set on every row `split_into()` creates from this phase
        onward, and completely unambiguous: two rows are siblings because the
        database says so, not because they happen to look alike.

        Only for a row that predates this field (no split_of link either way)
        does this fall back to inferring the relationship from shared text —
        the STRONGEST shared identifier available: the bank core_ref base
        (rows X, X-S1, X-S2 …), else the M-Pesa reference, else the plain
        reference paired with the same date — and, critically, only that one
        (a genuine fallback chain, not a union of all three: seeing that
        union produce a real false-positive bug once is exactly why it no
        longer exists). Even the STRONGEST text-based match is still an
        inference, not a certainty — a full production fix for that
        remaining, smaller risk is the split_of field itself: every split
        created from here on is unambiguous, and the population of old,
        pre-existing splits is a one-off backfill, not a design this
        function needs to keep working around forever.

        Returns a queryset EXCLUDING self.
        """
        real = self._real_split_siblings()
        if real is not None:
            return real
        if self.core_ref:
            base = self.core_ref.split("-S")[0]
            q = models.Q(core_ref=base) | models.Q(core_ref__startswith=f"{base}-S")
        elif self.mpesa_ref:
            q = models.Q(mpesa_ref__iexact=self.mpesa_ref, date=self.date)
        elif self.reference:
            q = models.Q(reference__iexact=self.reference, date=self.date)
        else:
            return Transaction.objects.none()
        return Transaction.objects.filter(
            q, channel=self.channel, direction=self.direction,
            is_reversal=False, is_reversed=False).exclude(pk=self.pk)

    @property
    def is_bank_memo(self):
        """True when this BANK row is the memo half of a manually-receipted
        pair: the same money was (or will be) entered as an ENVELOPE
        transaction carrying the income and fund, and ``mark_manual_receipt``
        turned this bank line into a memo (excluded from income, detached from
        its fund). Its cash lives on the envelope row, so in any cash
        aggregation this row must contribute ZERO — counting both halves is
        the double-count. NOTE: ``processed_via_envelope`` rows are NOT memos —
        that flow attaches an envelope record to this bank row without a second
        ledger posting, so the bank row is still the money."""
        return self.channel == self.Channel.BANK and self.manual_receipt

    @property
    def is_cash_neutral(self):
        """Bank-only records and their contras never add a second cash movement.

        Use the explicit reversal record even on historical contras, which
        do not carry their original's memo or banking flags.
        """
        if self.is_bank_memo or self.is_banking:
            return True
        if self.is_reversal and hasattr(self, "reverses"):
            original = self.reverses.original
            return original.is_bank_memo or original.is_banking
        return False

    @property
    def signed_cash_amount(self):
        """A contra keeps the original direction and reverses its cash effect."""
        if self.is_cash_neutral:
            return Decimal(0)
        amount = -self.amount if self.direction == self.Direction.DEBIT else self.amount
        return -amount if self.is_reversal else amount

    @staticmethod
    def signed_cash_case():
        """The SQL twin of ``signed_cash_amount`` for aggregates: a Case
        expression signing each row by its true effect on cash. Defined once so
        the transactions page, exports and cash book can never disagree about
        what a row does to the balance."""
        from django.db.models import Case, DecimalField, F, Q, Value, When
        return Case(
            When(is_banking=True, then=Value(0)),
            When(channel=Transaction.Channel.BANK, manual_receipt=True,
                 then=Value(0)),
            When(Q(reverses__original__is_banking=True)
                 | Q(reverses__original__channel=Transaction.Channel.BANK,
                     reverses__original__manual_receipt=True),
                 is_reversal=True, then=Value(0)),
            When(is_reversal=True, direction=Transaction.Direction.DEBIT, then=F("amount")),
            When(is_reversal=True, then=-F("amount")),
            When(direction=Transaction.Direction.DEBIT, then=-F("amount")),
            default=F("amount"),
            output_field=DecimalField(max_digits=14, decimal_places=2))

    @staticmethod
    def _apply_manual_receipt(t, value):
        """Mutate ``t`` in memory to the marked / un-marked state and return
        the list of changed field names (empty when nothing needed to change).
        Shared by the single-row ``mark_manual_receipt`` and the bulk path so
        the two can never disagree about what "marked" means."""
        changed = []
        if t.manual_receipt != value:
            t.manual_receipt = value
            changed.append("manual_receipt")
        if value:
            # being marked: also pull it out of the sabbath/review queues
            if t.sabbath_confirm_pending:
                t.sabbath_confirm_pending = False
                changed.append("sabbath_confirm_pending")
            if t.allocation_status == Transaction.Status.REVIEW:
                t.allocation_status = Transaction.Status.MANUAL
                changed.append("allocation_status")
        # A receipted BANK credit is the same money as an envelope (which is
        # the income), so it becomes a memo — excluded from income and detached
        # from its fund — so it neither counts as income nor inflates the fund
        # balance. Un-marking re-includes it (it returns to allocation).
        if t.channel == Transaction.Channel.BANK:
            if value:
                if not t.excluded_from_income:
                    t.excluded_from_income = True
                    changed.append("excluded_from_income")
                if t.department_id is not None:
                    t.department = None
                    changed.append("department")
            else:
                if t.excluded_from_income:
                    t.excluded_from_income = False
                    changed.append("excluded_from_income")
        return changed

    @classmethod
    def bulk_mark_manual_receipt(cls, txns, value=True, user=None):
        """Mark many entries as manual receipts in a handful of queries rather
        than one save (and its signal fan-out) per row.

        Equivalent to ``mark_manual_receipt(value, cascade_split=False)`` on
        each entry: same field changes, history rows written, and the general
        ledger brought in step (a bank memo carries no journal, so its prior
        entry is withdrawn in one DELETE instead of per row). Returns the
        number of entries that actually changed."""
        changed_txns, fields = [], set()
        for t in txns:
            changed = cls._apply_manual_receipt(t, value)
            if changed:
                changed_txns.append(t)
                fields.update(changed)
        return cls.bulk_save_changed(
            changed_txns, fields, user=user,
            reason="Marked as manual receipt" if value else "Manual receipt cleared")

    @classmethod
    def bulk_save_changed(cls, changed_txns, fields, user=None, reason=""):
        """Persist in-memory edits to ``fields`` of many transactions at once.

        Stands in for N ``save(update_fields=...)`` calls: one UPDATE batch,
        history rows via ``bulk_update_with_history``, then the effects the
        post_save receivers would have had (ledger repost, pledge re-match,
        aggregate-cache bust) run once for the whole set. Returns the number
        of rows saved."""
        from simple_history.utils import bulk_update_with_history
        changed_txns = list(changed_txns)
        if not changed_txns:
            return 0
        from django.db import transaction
        # Some callers (including held-gift confirmation) have no enclosing
        # transaction. The history, source and journal must commit together.
        with transaction.atomic():
            bulk_update_with_history(
                changed_txns, cls, sorted(fields), default_user=user,
                default_change_reason=reason)
            cls._after_bulk_change(changed_txns, fields)
        return len(changed_txns)

    @staticmethod
    def _after_bulk_change(changed_txns, fields=()):
        """Side effects a per-row save() would have triggered via signals."""
        try:
            from core.perfcache import bump_data_version, cache_ttl
            if cache_ttl() > 0:
                bump_data_version()
        except Exception:  # noqa: BLE001 — cache busting must never fail the save
            from core.utils import log_exception as _lx; _lx("bulk save: cache bump")
        try:
            from ledger.services import posting
            if posting.chart_ready():
                posting.repost_transactions(changed_txns)
        except Exception as exc:
            raise BulkPostingError("Could not post the receipt batch.") from exc
        try:
            from pledges.signals import _MATCH_FIELDS
            if _MATCH_FIELDS & set(fields):
                from django.db import transaction as _tx
                ids = [t.pk for t in changed_txns]

                def _resync():
                    from pledges.models import Pledge
                    # Without any pledges there can be no payments, suggestions
                    # or candidates. Avoid two or more lookups per gift.
                    if not Pledge.objects.exists():
                        return
                    from core.models import SiteConfig
                    from pledges.services.matching import resync_contribution_pledges
                    cfg = SiteConfig.get()
                    # A gift with no fund and no existing pledge link (a bank
                    # memo) has nothing for matching to keep or drop.
                    relevant = (Transaction.objects.filter(pk__in=ids).filter(
                        models.Q(department__isnull=False)
                        | models.Q(pledge_payments__isnull=False)
                        | models.Q(pledge_suggestions__isnull=False)).distinct())
                    for t in relevant:
                        resync_contribution_pledges(t, cfg=cfg)
                _tx.on_commit(_resync)
        except Exception:  # noqa: BLE001
            from core.utils import log_exception as _lx; _lx("bulk save: pledges")

    def mark_manual_receipt(self, value=True, cascade_split=True):
        """Mark this entry as receipted MANUALLY on paper: no system envelope is
        created, and it is kept out of BOTH the review queue and the
        receipt-bank-giving pull so it is never receipted again. A REVIEW credit
        is moved to MANUAL so it leaves the allocation queue.

        Reversible: pass value=False to un-mark it (making it eligible for a
        system receipt again). When `cascade_split` is on, every part of the same
        split contribution is marked/unmarked together (so handling one half of a Combined
        Offering covers the whole contribution). Returns the number of rows changed.
        """
        def _apply(t):
            changed = Transaction._apply_manual_receipt(t, value)
            if changed:
                t.save(update_fields=changed)
                return True
            return False

        n = 1 if _apply(self) else 0
        if cascade_split:
            for sib in self.split_siblings():
                if _apply(sib):
                    n += 1
        return n

    class Meta:
        ordering = ["-date", "-id"]
        # allocation_status and core_ref are not listed here: the field's own
        # db_index / unique already indexes each one, and a second, identical
        # index only made every insert (and so every statement import) slower.
        indexes = [
            models.Index(fields=["date", "department"]),
            # confirmed_credits().filter(date__range=...) — the shape behind
            # almost every collections/income report, the dashboard and every
            # fund balance. It leads with the same three columns as the index
            # it replaced (direction, confirmed, date), so it serves every query
            # that one did; the columns after them are the ones those queries
            # filter on, group by or add up. With them in the index the database
            # answers the sums from the index alone instead of reading each
            # matching transaction row from the table — the dashboard's fund
            # sums took about 40% less time on a mid-size register.
            models.Index(
                fields=["direction", "confirmed", "date", "is_reversal",
                        "is_reversed", "department", "amount", "channel",
                        "manual_receipt", "processed_via_envelope",
                        "excluded_from_income"],
                name="giving_txn_credit_cover_idx"),
            # Per-member giving totals: the member list's total/last-gift
            # columns and the member statement. Same idea as above — the sum is
            # answered from the index rather than from each transaction row
            # (the member list took about a third less time).
            models.Index(
                fields=["member", "confirmed", "direction", "excluded_from_income",
                        "is_reversal", "is_reversed", "amount", "date"],
                name="giving_txn_member_cover_idx"),
        ]

    def split_into(self, parts, user=None, *, allow_single=False):
        """Split this single entry across several funds/groups. `parts` is a list
        of (department, amount, dev_group) tuples whose amounts must sum to this
        entry's amount. The original entry becomes the first part; the remaining
        parts are created as sibling entries. Used when one lump sum (e.g. a 2,000
        bank deposit) is meant for two funds or two development groups."""
        from django.db import transaction
        clean = []
        for department, raw, group in parts:
            if not department or not department.active:
                raise ValueError("Choose an active fund for each part.")
            try:
                amount = Decimal(str(raw))
                if (not amount.is_finite() or amount <= 0 or
                        amount.quantize(Decimal("0.01")) != amount):
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise ValueError("Each part needs a positive amount in whole cents.") from None
            clean.append((department, amount, group))
        if not clean or (len(clean) < 2 and not allow_single):
            raise ValueError("Provide at least two parts to split into.")
        total = sum((a for _, a, _ in clean), Decimal(0))
        # A second request can hold the original amount after the first split
        # has already reduced the parent. Compare against the locked row and
        # preserve any unrelated updates made since the page was loaded.
        expected = (self.amount, self.department_id, self.dev_group_id,
                    self.allocation_status, self.confirmed)
        with transaction.atomic():
            try:
                self.refresh_from_db(from_queryset=Transaction.objects.select_for_update())
            except Transaction.DoesNotExist:
                raise ValueError("This entry no longer exists.") from None
            from core.models import period_locked
            if period_locked(self.date):
                raise ValueError("This entry belongs to a locked period.")
            if self.is_reversed or self.is_reversal:
                raise ValueError("A reversed entry cannot be split.")
            if self.manual_receipt or self.processed_via_envelope or self.is_banking:
                raise ValueError("A receipted entry or banking deposit cannot be split.")
            if expected != (self.amount, self.department_id, self.dev_group_id,
                            self.allocation_status, self.confirmed):
                raise ValueError("This entry changed. Reload it before splitting.")
            if total != self.amount:
                raise ValueError(
                    f"The parts add up to {total:,.2f} but the entry is {self.amount:,.2f}. "
                    "They must be equal.")
            d0, a0, g0 = clean[0]
            self.department = d0
            self.dev_group = g0
            self.amount = a0
            self.allocation_status = Transaction.Status.MANUAL
            self.save()
            out = [self]
            for i, (d, a, g) in enumerate(clean[1:], start=1):
                out.append(Transaction.objects.create(
                    date=self.date, sabbath_week=self.sabbath_week,
                    service_sabbath=self.service_sabbath,
                    sabbath_confirm_pending=self.sabbath_confirm_pending,
                    channel=self.channel, direction=self.direction, amount=a,
                    department=d, dev_group=g, member=self.member,
                    reference=self.reference, payer_name=self.payer_name,
                    payer_phone=self.payer_phone, confirmed=self.confirmed,
                    attributed_via_code=self.attributed_via_code,
                    excluded_from_income=self.excluded_from_income,
                    campaign_id=self.campaign_id, campaign_group=self.campaign_group,
                    mpesa_ref=self.mpesa_ref,
                    statement_import=self.statement_import,
                    bank_account_id=getattr(self, "bank_account_id", None),
                    allocation_status=Transaction.Status.MANUAL,
                    core_ref=(f"{self.core_ref}-S{i}" if self.core_ref else None),
                    split_of=self,
                    raw_narration=f"[Split of #{self.pk}] {self.raw_narration}"[:1000]))
        return out

    def __str__(self):
        return f"{self.date} {self.get_channel_display()} {self.amount}"

    @property
    def display_name(self):
        """Who to show as the giver on the ledger.

        A linked member always wins — STK Push credits often land with a
        purpose code (``DEVGR100``) in ``payer_name`` even when the phone
        matched a real member. A genuine payer name is used only when there
        is no member.
        """
        if self.member_id:
            return self.member.name
        return (self.payer_name or "").strip() or "—"

    @property
    def paid_by_display(self):
        """Secondary 'paid by …' line when the payer differs from the member.

        Only shown for a real person name — never for a narration reference.
        """
        if not self.member_id:
            return ""
        from members.services.matching import is_person_name
        pn = (self.payer_name or "").strip()
        if not pn or not is_person_name(pn):
            return ""
        if pn.upper() == (self.member.name or "").upper():
            return ""
        return pn

    @property
    def is_review(self):
        return self.allocation_status == self.Status.REVIEW


class TransactionReversal(models.Model):
    """Audit record of a transaction reversal (treasury never deletes — it reverses)."""
    original = models.OneToOneField(Transaction, on_delete=models.CASCADE,
                                    related_name="reversal_record")
    contra = models.OneToOneField(Transaction, on_delete=models.CASCADE,
                                   related_name="reverses")
    reason = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Campaign(models.Model):
    """A time-boxed appeal (e.g. Camp Meeting) whose contributions are allocated
    to one department and tagged to a member's group. Used as a FALLBACK after
    the normal allocation rules miss: a credit whose reference contains one of
    the campaign's trigger strings is matched to a campaign member (by phone or
    a unique name) and allocated to the campaign's department. Delete the whole
    campaign when the appeal ends — its member table goes with it and the rows it
    allocated keep their group tag for the record.
    """
    name = models.CharField(max_length=80, unique=True)
    department = models.ForeignKey("departments.Department", on_delete=models.PROTECT,
                                   related_name="campaigns",
                                   help_text="Fund these contributions are allocated to.")
    triggers = models.TextField(blank=True,
        help_text="Words that mark a reference as belonging to this campaign — "
                  "comma- or line-separated (e.g. expense, campexpense). The "
                  "fallback only fires when the reference contains one of these.")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def trigger_list(self):
        import re
        return [t.strip().lower() for t in re.split(r"[,\n;]", self.triggers or "")
                if t.strip()]

    def match_member(self, name, phone):
        """Phone first (if it identifies exactly one member), else a unique name.

        Name matching accepts near forms (titles, middle initials) when they
        resolve to exactly one sheet row — same rule as campaign giving totals.
        """
        from members.models import name_key, names_near_match, normalize_phone
        ph = normalize_phone(phone)
        if ph:
            qs = self.members.filter(phone=ph)
            if qs.count() == 1:
                return qs.first()
        key = name_key(name)
        if key:
            qs = self.members.filter(name_key=key)
            if qs.count() == 1:
                return qs.first()
        if name:
            hits = [m for m in self.members.all() if names_near_match(name, m.name)]
            if len(hits) == 1:
                return hits[0]
        return None

    def subgroup_department(self, group_name):
        """The fund a matched member's contribution belongs to.

        Development campaigns keep the parent Development fund and tag an
        existing ``DevelopmentGroup`` elsewhere (contains match) — they must
        never spawn child Department rows named after group numbers.

        Other campaigns (e.g. Camp Expense) still use / create a child fund
        named after the member's group (e.g. CAMP_1), parented to the
        campaign's department. A blank group falls back to the parent fund.
        """
        from departments.models import Department
        from django.utils.text import slugify
        g = (group_name or "").strip()
        if not g:
            return self.department
        # Development: match existing groups only — never create fund children.
        if (self.department
                and self.department.category == Department.Category.DEVELOPMENT):
            return self.department
        dept = Department.objects.filter(name__iexact=g).first()
        if dept:
            # adopt an orphan fund of the same name under this campaign
            if dept.parent_id is None and dept.pk != self.department_id:
                dept.parent = self.department
                dept.save()
            return dept
        base = (slugify(g) or "campgrp")[:46]
        slug, i = base, 2
        while Department.objects.filter(slug=slug).exists():
            slug = f"{base}-{i}"
            i += 1
        # fund_type / is_trust are inherited from the parent in Department.save()
        return Department.objects.create(
            name=g[:80], slug=slug, parent=self.department,
            category=self.department.category, selectable=True, active=True)

    def __str__(self):
        return self.name


class CampaignMember(models.Model):
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="members")
    name = models.CharField(max_length=120)
    name_key = models.CharField(max_length=120, db_index=True, editable=False)
    phone = models.CharField(max_length=12, blank=True, db_index=True)
    group = models.CharField(max_length=40, blank=True)
    # Personal rallying code: when present in a bank/M-Pesa reference, the gift
    # is attributed to this member and their group — even if someone else paid.
    match_code = models.CharField(
        max_length=16, unique=True, null=True, blank=True, db_index=True,
        help_text="Code supporters put in the bank reference to credit this "
                  "member and their group.")

    def save(self, *args, **kwargs):
        from members.models import name_key as _nk, normalize_phone
        from core.codes import generate_match_code
        self.name = (self.name or "").strip()[:120]
        self.name_key = _nk(self.name)
        # store a normalised 12-digit phone or nothing — never an over-long or
        # malformed value (a numeric cell can arrive as e.g. "2547...0"); matching
        # by phone needs the canonical form anyway, and name matching still works.
        self.phone = (normalize_phone(self.phone) or "")[:12]
        self.group = (self.group or "").strip()[:40]
        if not self.match_code:
            self.match_code = generate_match_code("CM")
            for _ in range(20):
                if not CampaignMember.objects.filter(match_code=self.match_code).exists():
                    break
                self.match_code = generate_match_code("CM")
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = list(set(update_fields) | {"match_code"})
        super().save(*args, **kwargs)

    class Meta:
        indexes = [models.Index(fields=["campaign", "name_key"]),
                   models.Index(fields=["campaign", "phone"])]


class CampaignMessage(models.Model):
    """A record of one bulk message sent to one group of a campaign.

    `SmsLog` already records every individual message, but it records them as
    four hundred unrelated rows with no idea which campaign, which group, or
    which press of the button produced them. So the one question a treasurer
    actually asks — "have we already told Group 2 about this?" — could not be
    answered, and nothing stopped the same message going out twice.

    That is a real harm and not a small one: a congregation receiving the same
    appeal twice reads it as disorganisation at best, and the church pays for
    both. This is the row that makes the send visible afterwards.
    """
    campaign = models.ForeignKey("giving.Campaign", on_delete=models.CASCADE,
                                 related_name="messages")
    group = models.CharField(
        max_length=40, blank=True,
        help_text="The group as written on the sheet. Blank means the members "
                  "with no group recorded.")
    body = models.TextField(
        help_text="The message as composed, with its placeholders still in it — "
                  "so an identical resend can be recognised.")
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(
        default=0, help_text="On the sheet, but with no usable phone number.")
    sent_by = models.ForeignKey("auth.User", null=True, blank=True,
                                on_delete=models.SET_NULL, related_name="+")
    sent_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # How far the send actually got. Written as it goes, not at the end: a
    # large group sent inside a web request can hit the server's timeout
    # part-way through, and if the record were only written afterwards the
    # messages that DID go out would leave no trace at all — the treasurer
    # would see a failed page and have no way to know whether to resend.
    class State(models.TextChoices):
        RUNNING = "RUNNING", "Sending"
        DONE = "DONE", "Finished"
        INTERRUPTED = "INTERRUPTED", "Interrupted part-way"

    state = models.CharField(max_length=12, choices=State.choices,
                             default=State.DONE, db_index=True)
    intended_count = models.PositiveIntegerField(
        default=0, help_text="How many were due to receive it when the send began.")

    class Meta:
        ordering = ["-sent_at"]
        indexes = [models.Index(fields=["campaign", "group", "-sent_at"])]

    def __str__(self):
        return f"{self.campaign.name} · {self.group or 'no group'} · {self.sent_at:%d %b %Y}"

    @property
    def group_label(self):
        return self.group or "No group recorded"

    @property
    def is_incomplete(self):
        """True when the send did not reach everyone it set out to.

        Surfaced on the campaign page, because a half-sent message is the one
        situation where a treasurer genuinely needs to send again — and the one
        where a bare "already sent" note would mislead them into not doing so.
        """
        return (self.state != self.State.DONE
                or (self.intended_count
                    and self.sent_count + self.failed_count < self.intended_count))


class ContributionAttempt(models.Model):
    """One M-Pesa prompt started from a member's personal contribution link.

    A completed prompt becomes a Transaction credited to that member. One that
    was cancelled, timed out, or rejected stays here so a treasurer can see
    who tried to give and follow them up. The public page polls by ``token``;
    Safaricom calls back with ``checkout_request_id``.
    """

    class Status(models.TextChoices):
        SENT = "SENT", "Prompt sent — waiting for PIN"
        SUCCESS = "SUCCESS", "Paid"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled on the phone"
        TIMEOUT = "TIMEOUT", "No response"
        ERROR = "ERROR", "Prompt could not be sent"

    member = models.ForeignKey(
        "members.Member", on_delete=models.PROTECT, related_name="contribution_attempts")
    code = models.CharField(max_length=16, db_index=True,
                            help_text="The member's match code at the time of the prompt.")
    # Who is paying (friend/family). Kept separately from ``member`` — the gift
    # is credited to the member; Co-op Bank's credit has no giver name, so this
    # is what we know about the person who typed the form (StkGiver.Name).
    giver_name = models.CharField(
        max_length=120, blank=True, default="",
        help_text="Name the giver typed on the form. Not verified by M-Pesa.")
    phone = models.CharField(max_length=12)
    amount = models.DecimalField(max_digits=12, decimal_places=2,
                                 validators=[MinValueValidator(Decimal("1"))])
    fund = models.ForeignKey(
        "departments.Department", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+",
        help_text="The fund this gift will be booked to, copied from settings "
                  "when the prompt was sent.")
    status = models.CharField(max_length=10, choices=Status.choices,
                              default=Status.SENT, db_index=True)
    checkout_request_id = models.CharField(max_length=64, blank=True, db_index=True)
    merchant_request_id = models.CharField(max_length=64, blank=True)
    mpesa_receipt = models.CharField(max_length=30, blank=True)
    result_code = models.CharField(max_length=8, blank=True)
    result_desc = models.CharField(max_length=255, blank=True)
    token = models.CharField(max_length=32, unique=True)
    transaction = models.ForeignKey(
        "giving.Transaction", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="contribution_attempts")
    followed_up = models.BooleanField(default=False, db_index=True)
    followed_up_at = models.DateTimeField(null=True, blank=True)
    queried_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.code} {self.amount} {self.status}"

    @property
    def needs_follow_up(self):
        return (not self.followed_up
                and self.status != self.Status.SUCCESS)
