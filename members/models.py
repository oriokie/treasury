import re
from django.db import models
from simple_history.models import HistoricalRecords


def phone_search_variants(raw):
    """Other forms of a typed number worth searching for.

    Numbers are normalised on save, so 0712345678 is stored as 254712345678 —
    and the local form is the one a treasurer is certain to type, from the
    envelope or the screen in front of them. A complete number is normalised;
    a partial one (which ``normalize_phone`` declines, rightly) has its leading
    zero stripped so "0712" still reaches "254712…".
    """
    raw = (raw or "").strip()
    if not raw or not any(c.isdigit() for c in raw):
        return []
    out = []
    full = normalize_phone(raw)
    if full and full != raw:
        out.append(full)
    digits = "".join(c for c in raw if c.isdigit())
    if digits.startswith("0") and len(digits) > 1:
        out.append(digits[1:])
    elif digits and digits not in out and digits != raw:
        out.append(digits)
    return out


def normalize_phone(raw):
    """All Kenyan forms -> '2547XXXXXXXX' / '2541XXXXXXXX'. None if implausible."""
    if not raw:
        return None
    d = re.sub(r"\D", "", str(raw))
    if len(d) == 10 and d.startswith("0"):
        d = "254" + d[1:]
    elif len(d) == 9 and d[0] in "71":
        d = "254" + d
    return d if len(d) == 12 and d.startswith("254") else None


def name_key(raw):
    """Order-insensitive match key: 'RUTH MOMANYI' and 'MOMANYI RUTH' -> same."""
    if not raw:
        return ""
    n = re.sub(r"[^A-Z ]", " ", raw.upper())
    return " ".join(sorted(n.split()))


# Titles / honorifics dropped when comparing "near" names so
# ``ELDER JOHN MOTARI`` matches ``JOHN MOTARI``.
_NAME_TITLE_TOKENS = frozenset({
    "ELDER", "ELD", "PASTOR", "PTR", "PS", "REV", "REVEREND",
    "DR", "MR", "MRS", "MS", "MISS", "PROF", "HON", "SIR",
    "BROTHER", "SISTER", "BRO", "SIS", "EVANGELIST", "EV",
    "DEACON", "DEACONESS", "APOSTLE", "BISHOP",
})


def name_core_tokens(raw):
    """Significant name tokens for near matching.

    Drops titles and single-letter middle initials so ``EVALYNE M UHURU`` and
    ``EVALYNE UHURU`` share the same core set.
    """
    if not raw:
        return frozenset()
    n = re.sub(r"[^A-Z ]", " ", str(raw).upper())
    return frozenset(
        t for t in n.split()
        if t and t not in _NAME_TITLE_TOKENS and len(t) > 1)


def names_near_match(a, b):
    """True when two names are the same person with optional titles/initials.

    Requires at least two significant tokens on each side after stripping
    titles and single-letter initials, and one token set must be a subset of
    the other (so ``JOHN MOTARI`` matches ``ELDER JOHN MOTARI`` but not
    ``JOHN SMITH``).
    """
    ta, tb = name_core_tokens(a), name_core_tokens(b)
    if len(ta) < 2 or len(tb) < 2:
        return bool(ta) and ta == tb
    return ta <= tb or tb <= ta


def mask_phone(raw, visible=3):
    """Mask a phone number for privacy, keeping only the last `visible` digits,
    e.g. '254712345678' -> '*********678'. Used when a departmental leader views
    member/pledge data — they should not see full contact numbers. Returns '' for
    empty input."""
    if not raw:
        return ""
    s = str(raw).strip()
    if len(s) <= visible:
        return "*" * len(s)
    return "*" * (len(s) - visible) + s[-visible:]


class MemberTag(models.Model):
    """A role or standing a member holds — board member, Sabbath School,
    committee, elder.

    Deliberately separate from ``Member.group``, which is the one ministry a
    member belongs to (Youth, AWM, …) and is single-valued by design. A role is
    not that: a person sits on the board AND the finance committee AND teaches
    Sabbath School, and the church invents its own as it goes. So this is a
    church-defined list with a many-to-many, not another fixed choice field.

    Held on the member rather than on the pledge because it describes the
    person, not the promise — which is what makes "what have the committee
    pledged" answerable, and answerable the same way for anything else the
    church later wants grouped this way.
    """
    name = models.CharField(max_length=60, unique=True)
    description = models.CharField(max_length=160, blank=True)
    active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Household(models.Model):
    """A family whose giving can be shown together (D4).

    Only a grouping: every gift stays credited to the person who gave it, and a
    member's own statement is unchanged by being in a household.
    """
    name = models.CharField(max_length=120)
    created_at = models.DateTimeField(auto_now_add=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class GivingSummaryLog(models.Model):
    """One giving summary sent to one member for one period (D3). Kept so a
    summary is never sent twice for the same period and channel."""

    class Channel(models.TextChoices):
        SMS = "SMS", "SMS"
        EMAIL = "EMAIL", "Email"

    member = models.ForeignKey("members.Member", on_delete=models.CASCADE,
                               related_name="giving_summaries")
    start = models.DateField()
    end = models.DateField()
    channel = models.CharField(max_length=5, choices=Channel.choices)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    ok = models.BooleanField(default=False)
    detail = models.CharField(max_length=200, blank=True, default="")
    sent_by = models.ForeignKey("auth.User", null=True, blank=True,
                                on_delete=models.SET_NULL, related_name="+")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]
        indexes = [models.Index(fields=["start", "end", "channel"])]


class Member(models.Model):
    class Group(models.TextChoices):
        YOUTH = "YOUTH", "Youth"
        AMM = "AMM", "Adventist Men's Ministries"
        AWM = "AWM", "Adventist Women's Ministries"
        AMBASSADORS = "AMBASSADORS", "Ambassadors"
        CHILDREN = "CHILDREN", "Children"

    class Source(models.TextChoices):
        MANUAL = "MANUAL", "Entered manually"
        AUTO_BANK = "AUTO_BANK", "Created from bank statement"

    class MemberType(models.TextChoices):
        MEMBER = "MEMBER", "Church member"
        SS_MEMBER = "SS_MEMBER", "Sabbath School member"

    name = models.CharField(max_length=120)
    name_key = models.CharField(max_length=120, db_index=True, editable=False)
    phone = models.CharField(max_length=12, blank=True, null=True, db_index=True)
    email = models.EmailField(
        blank=True, default="",
        help_text="Optional. Used for giving summaries by email.")
    household = models.ForeignKey(
        "members.Household", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="members",
        help_text="Optional. Members of one household can be shown on one family "
                  "giving statement. Each person's own record is unchanged.")
    group = models.CharField(max_length=12, choices=Group.choices, blank=True, null=True)
    member_type = models.CharField(
        max_length=12, choices=MemberType.choices, blank=True, null=True,
        help_text="Optional: church member or Sabbath School member.")
    tags = models.ManyToManyField(MemberTag, blank=True, related_name="members",
        help_text="Roles this member holds — board, committee, Sabbath School. "
                  "A member may hold several.")
    dev_group = models.ForeignKey(
        "departments.DevelopmentGroup", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="members",
    )
    source = models.CharField(max_length=12, choices=Source.choices, default=Source.MANUAL)
    active = models.BooleanField(default=True)
    # One code for bank / M-Pesa references: gifts carrying this code credit
    # this member and route to Development (+ group cascade). Distinct from
    # per-pledge PG… codes, which target one specific promise and its fund.
    match_code = models.CharField(
        max_length=16, unique=True, null=True, blank=True, db_index=True,
        help_text="Code others put in a bank reference to credit this member "
                  "on the Development fund and their development group.")
    created_at = models.DateTimeField(auto_now_add=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ["name"]
        # name_key and phone are indexed by the fields' own db_index; listing
        # them here as well kept a second, identical index on each.
        indexes = [models.Index(fields=["name"])]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        from core.codes import generate_match_code
        # store names in uppercase for a consistent register across imports,
        # bank statements and envelope entry (collation-independent matching too)
        if self.name:
            self.name = " ".join(self.name.upper().split())
        self.name_key = name_key(self.name)
        self.phone = normalize_phone(self.phone) or self.phone
        if not self.match_code:
            self.match_code = generate_match_code("MB")
            for _ in range(20):
                if not Member.objects.filter(match_code=self.match_code).exists():
                    break
                self.match_code = generate_match_code("MB")
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = list(set(update_fields) | {"match_code"})
        super().save(*args, **kwargs)

    @property
    def receipt_phone(self):
        """The single number to use for receipting/SMS when a member has several.
        Prefers the explicitly-marked primary, then the member's own phone field,
        then the most-recently-added alternate number."""
        primary = self.phones.filter(is_primary=True).first()
        if primary:
            return primary.number
        if self.phone:
            return self.phone
        any_phone = self.phones.order_by("-created_at").first()
        return any_phone.number if any_phone else None

    def add_phone(self, raw, make_primary=False):
        """Record an additional number for this member (deduped, normalised).
        Returns the MemberPhone or None if the number is implausible."""
        num = normalize_phone(raw)
        if not num:
            return None
        mp, created = self.phones.get_or_create(number=num)
        if make_primary or not self.phones.filter(is_primary=True).exists():
            self.phones.update(is_primary=False)
            mp.is_primary = True
            mp.save(update_fields=["is_primary"])
        if not self.phone:
            self.phone = num
            super().save(update_fields=["phone"])
        return mp


class MemberAlias(models.Model):
    """Other known names for a member, so a statement's spelling still matches."""
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="aliases")
    name = models.CharField(max_length=120)
    name_key = models.CharField(max_length=120, db_index=True, editable=False)

    class Meta:
        verbose_name_plural = "member aliases"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name_key = name_key(self.name)
        super().save(*args, **kwargs)


class PossibleDuplicate(models.Model):
    """Surfaced when an auto-created member shares a name with an existing one."""
    member = models.OneToOneField(Member, on_delete=models.CASCADE, related_name="duplicate_flag")
    created_at = models.DateTimeField(auto_now_add=True)
    # Filtered on every dashboard and member-list load (resolved=False).
    resolved = models.BooleanField(default=False, db_index=True)

    def __str__(self):
        return f"Possible duplicate: {self.member}"


class MemberMergeLog(models.Model):
    """Audit of a merge: absorb was folded into keep, then deleted.

    True reverse-merge is not supported; this snapshot lets treasurers see
    who was absorbed and how many gifts/pledges moved onto the kept record.
    """
    keep = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="merge_logs_as_keep")
    absorb_id = models.PositiveIntegerField(
        help_text="Primary key of the absorbed (deleted) member.")
    absorb_name = models.CharField(max_length=120)
    absorb_phone = models.CharField(max_length=12, blank=True, default="")
    absorb_match_code = models.CharField(max_length=16, blank=True, default="")
    absorb_name_key = models.CharField(max_length=120, blank=True, default="")
    transactions_moved = models.PositiveIntegerField(default=0)
    pledges_moved = models.PositiveIntegerField(default=0)
    merged_by = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+")
    merged_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-merged_at"]

    def __str__(self):
        return f"Merged {self.absorb_name} → {self.keep_id}"


class MemberPhone(models.Model):
    """An additional phone number for a member who pays from more than one line.
    Exactly one number per member is marked primary and used for receipting."""
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="phones")
    number = models.CharField(max_length=12, db_index=True)
    is_primary = models.BooleanField(default=False)
    label = models.CharField(max_length=40, blank=True, help_text="e.g. 'M-Pesa', 'work'")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("member", "number")]
        ordering = ["-is_primary", "created_at"]

    def __str__(self):
        return f"{self.number}{' (primary)' if self.is_primary else ''}"

    def save(self, *args, **kwargs):
        self.number = normalize_phone(self.number) or self.number
        super().save(*args, **kwargs)
