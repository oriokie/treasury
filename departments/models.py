from decimal import Decimal
from django.db import models
from django.utils.text import slugify
from simple_history.models import HistoricalRecords


class ParentAwareDepartmentManager(models.Manager):
    """Always load a department's parent alongside it.

    `Department.__str__` prints "Parent / Child" for a sub-account, so rendering
    a department triggers a fetch of its parent. That is invisible until you
    render a list of them: a fund dropdown calls str() once per option, so a
    register with sub-accounts cost one query per option, on every page carrying
    a fund selector. Selecting the parent here makes the whole app's forms
    correct at once instead of relying on each queryset to remember.

    The cost is a LEFT JOIN on a table with a few dozen rows. `.values()`,
    `.update()` and aggregates ignore select_related, so nothing else changes.
    """

    def get_queryset(self):
        return super().get_queryset().select_related("parent")


class Department(models.Model):
    """A fund the church allocates money to.

    There are only two *fund types*: Trust funds (remitted to the field) and
    Local funds (kept by the church for its departments). `category` is kept as
    a lightweight grouping label for reports.
    """

    class FundType(models.TextChoices):
        TRUST = "TRUST", "Trust fund (remitted to field)"
        LOCAL = "LOCAL", "Local fund (church department)"

    class Category(models.TextChoices):
        OFFERING = "OFFERING", "Offering"
        MINISTRY = "MINISTRY", "Ministry"
        DEVELOPMENT = "DEVELOPMENT", "Development"
        HOLDING = "HOLDING", "Holding"
        TRUST = "TRUST", "Trust"

    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(unique=True, blank=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="subgroups",
        help_text="Optional. Set this to make the fund a sub-account "
                  "(e.g. Youth → Potluck, Choir, Mission).")
    fund_type = models.CharField(
        max_length=8, choices=FundType.choices, default=FundType.LOCAL,
        help_text="Trust funds are remitted to the field; local funds stay with the church.")
    is_trust = models.BooleanField(default=False, editable=False)  # derived from fund_type
    category = models.CharField(
        max_length=12, choices=Category.choices, default=Category.OFFERING)
    opening_balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, help_text="Brought-forward balance.")
    # DEPRECATED: superseded by the year-scoped Budget/BudgetLine model. Kept
    # read-only for backwards compatibility; values are migrated into Budget records.
    annual_budget = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        editable=False)
    contribution_goal = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="Collection goal that groups contribute towards (e.g. a camp expenses goal).")
    year_goal = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="Annual goal for this fund (e.g. the Camp Meeting Expense goal for the year).")
    goal_type = models.CharField(max_length=20, default="NONE", db_index=True,
        choices=[("NONE", "General annual goal"),
                 ("CAMP_EXPENSE", "Camp Meeting Expense goal")],
        help_text="Classifies what this fund's annual goal represents, so reports "
                  "label and pair it correctly regardless of the fund's name.")
    income_account = models.CharField(max_length=20, blank=True,
        choices=[("", "Guess from the fund's name (default)"),
                 ("INC_TITHE", "Tithe"),
                 ("INC_OFFERINGS", "Offerings & general income"),
                 ("INC_DEVELOPMENT", "Development & projects"),
                 ("INC_INTEREST", "Interest & investment income"),
                 ("INC_FUNDRAISING", "Fundraising & camp meeting"),
                 ("INC_DONATIONS", "Donations & gifts in kind"),
                 ("INC_OTHER", "Other income")],
        help_text="Which income account a local (unrestricted) fund's receipts post "
                  "to in the general ledger. Leave blank to classify automatically "
                  "from the fund's name (matches most funds); set this explicitly "
                  "for a fund whose name doesn't clearly say what it is, or after "
                  "renaming a fund, so its income keeps reporting under the same "
                  "account as before.")
    offering_fund = models.ForeignKey("self", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="expense_counterpart",
        help_text="For an expense fund (e.g. Camp Meeting Expense, a Local fund): "
                  "the separate Trust offering fund it is paired with (e.g. Camp "
                  "Meeting Offering). Lets both goals be tracked on one budget page "
                  "without ever merging their totals.")
    offering_goal = models.DecimalField(max_digits=12, decimal_places=2, null=True,
        blank=True,
        help_text="Annual goal for the paired Trust offering fund — tracked "
                  "independently of this fund's expense goal.")
    budget_under = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="budgeted_funds",
        help_text="Optional, for budgeting only. A top-level fund whose plan "
                  "belongs to another fund's budget: its income, expenses and "
                  "balance are counted in that fund on the budget page, budget "
                  "document, budget vs actual, review and estimates. Collections, "
                  "expenses and every other report are unchanged.")
    children_in_expenses = models.BooleanField(
        default=False,
        help_text="For a parent fund: if on, its sub-accounts can be charged "
                  "expenses individually; if off, expenses use the parent fund "
                  "only (sub-accounts are for collections).")
    show_in_expenses = models.BooleanField(
        default=True,
        help_text="Show this fund in the expense department picker. Turn off for "
                  "collection-only funds that are never spent directly.")
    # A "selectable" fund is one the treasurer picks when allocating giving. Split
    # children (e.g. Combined Offering's Trust-50% / Local-50% halves) are NOT
    # selectable on their own — the treasurer chooses the single parent concept
    # ("Combined Offering") and the system divides it. Off only for split halves.
    selectable = models.BooleanField(
        default=True,
        help_text="Show this fund in allocation pickers (review queue, cash entry, "
                  "envelopes). Turn off for the internal halves of a split fund.")

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        CLOSED = "CLOSED", "Closed"
        ARCHIVED = "ARCHIVED", "Archived"

    status = models.CharField(max_length=8, choices=Status.choices,
        default=Status.ACTIVE, db_index=True,
        help_text="Closed/archived accounts stay in historical reports but accept "
                  "no new transactions. An account can only be closed at a zero balance.")
    collection_only = models.BooleanField(
        default=False,
        help_text="A collection account that only receives contributions (e.g. a "
                  "camp fundraising group). It can receive income but is never "
                  "selectable for expenses or payments.")
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["fund_type", "name"]

    # `__str__` needs the parent's name, so every place that renders a
    # Department — above all the fund dropdowns, which call str() once per
    # option — was paying a query per sub-account. Selecting the parent by
    # default turns that into one small self-join on a table of a few dozen
    # rows, and it fixes every such form at once rather than requiring each
    # queryset to remember. Callers that add their own select_related("parent")
    # are unaffected.
    objects = ParentAwareDepartmentManager()

    def __str__(self):
        if self.parent_id:
            return f"{self.parent.name} / {self.name}"
        return self.name

    @property
    def is_subgroup(self):
        return self.parent_id is not None

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:50]
        # a sub-account always shares its parent's fund type
        if self.parent_id and self.parent.fund_type:
            self.fund_type = self.parent.fund_type
        self.is_trust = self.fund_type == self.FundType.TRUST
        # status is authoritative for whether the fund accepts new transactions
        self.active = (self.status == self.Status.ACTIVE)
        # a collection account is never spent directly
        if self.collection_only:
            self.show_in_expenses = False
        super().save(*args, **kwargs)

    @property
    def is_open(self):
        return self.status == self.Status.ACTIVE


class DepartmentStatusLog(models.Model):
    """An audit trail of account lifecycle changes (active/closed/archived) and
    consolidations, so every status change is recorded with who and when.

    PROTECT, not CASCADE: this is an audit trail by its own stated purpose — if
    a department were ever deleted after its status log accumulated history
    (only possible once it has no protected financial activity left, since
    Transaction/Expense already use PROTECT), silently cascading this away
    would destroy exactly the record an auditor would want kept."""
    department = models.ForeignKey(Department, on_delete=models.PROTECT,
                                   related_name="status_logs")
    from_status = models.CharField(max_length=8, blank=True)
    to_status = models.CharField(max_length=8)
    note = models.CharField(max_length=200, blank=True)
    changed_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-changed_at", "-id"]

    def __str__(self):
        return f"{self.department.name}: {self.from_status or '—'} → {self.to_status}"


class DevelopmentGroup(models.Model):
    """A church development group (Group 1..N). Giving is tracked against it and
    flows into the Development local fund."""

    number = models.PositiveIntegerField(unique=True)
    name = models.CharField(max_length=80, blank=True)
    target = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    leader_name = models.CharField(max_length=120, blank=True,
        help_text="Group leader, for reconciliation reports.")
    leader_email = models.EmailField(blank=True,
        help_text="If set, the group's contribution report can be emailed here.")
    active = models.BooleanField(default=True)
    # Bank / M-Pesa reference code: credits the Development fund + this group
    # without naming a person (alongside member MB… / pledge PG… / campaign CM…).
    match_code = models.CharField(
        max_length=16, unique=True, null=True, blank=True, db_index=True,
        help_text="Code in a bank reference that auto-allocates to this "
                  "development group (e.g. DEV7K2M).")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["number"]

    def __str__(self):
        return self.name or f"Development Group {self.number}"

    def save(self, *args, **kwargs):
        from core.codes import generate_match_code
        if not self.match_code:
            self.match_code = generate_match_code("DEV")
            for _ in range(20):
                if not DevelopmentGroup.objects.filter(
                        match_code=self.match_code).exclude(pk=self.pk).exists():
                    break
                self.match_code = generate_match_code("DEV")
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = list(
                    set(update_fields) | {"match_code"})
        super().save(*args, **kwargs)

    @property
    def label(self):
        # Show the group's own name (e.g. "DEV_GROUP_12"); fall back to
        # "Group N" only when a group has no name. The name already carries
        # the number in practice, so prefixing "Group 12 – " duplicated it.
        return self.name or f"Group {self.number}"


def _trailing_number(name):
    """The trailing integer in a name, e.g. 'Small Group 7' -> 7. None if the
    name has no trailing digits. Shared with envelopes.services.posting,
    which has its own identical copy to avoid a cross-app import for one
    small helper — keep the two in step if this ever changes."""
    import re
    m = re.search(r"(\d+)\s*$", (name or "").strip())
    return int(m.group(1)) if m else None


def budget_owner_map(depts=None):
    """{department_id: id of the fund it is budgeted in}.

    Budgets are made for top-level funds only: a sub-account always counts in
    its parent. A top-level fund with ``budget_under`` set counts in that fund
    instead (one hop; the form refuses chains, and a stray chain stops at the
    first hop rather than looping). Pass ``depts`` (any iterable of
    Departments) to avoid a query."""
    if depts is None:
        depts = Department.objects.all()
    depts = list(depts)
    by_id = {d.id: d for d in depts}
    out = {}
    for d in depts:
        top = d.parent_id or d.id
        t = by_id.get(top)
        out[d.id] = (t.budget_under_id or top) if t is not None else top
    return out


def numbered_subgroup_parent_map():
    """{child_department_id: parent_department} for every *numbered*
    sub-account (Department.parent set AND the child's own name ends in a
    number, e.g. "Small Group 7", "Development Group 12") — deliberately
    NOT every Department.parent child. Trust Fund's and LCB's established,
    individually-named children (Tithe, Camp Meeting, Sabbath School, ...)
    are NOT numbered and are excluded here on purpose: those have always
    been reported individually and church treasurers rely on seeing each by
    name — this rollup only targets the "many numbered subgroups" case (a
    fund set up with a numbered family of sub-accounts, e.g. Small Group
    1..30), where listing every one separately in a summary/export makes it
    unreadable. Used by the envelope Sabbath statement, monthly summary and
    Sabbath Excel export to consolidate numbered subgroups back under their
    parent fund for DISPLAY — actual ledger postings still go to the exact
    subgroup account (see envelopes.services.posting.subgroups_for), so
    accounting stays precise; only these summary views roll up.
    """
    out = {}
    for d in Department.objects.filter(parent__isnull=False, active=True
                                       ).select_related("parent"):
        if _trailing_number(d.name) is not None:
            out[d.id] = d.parent
    return out


def split_component_dept_ids():
    """IDs of departments that are halves of a split offering (collection-only)."""
    from giving.models import SplitComponent
    return set(SplitComponent.objects.values_list("department_id", flat=True))


def total_opening_cash_position():
    """The church's total starting cash position (all funds, trust and local,
    combined) — the sum of every fund's own opening_balance.

    Deliberately does NOT read SiteConfig.opening_bank_balance /
    opening_cash_on_hand / opening_unremitted_trust — those three fields are
    populated only by the legacy-spreadsheet import tool as a labelled
    reference snapshot of what a summary sheet once said, and are left at
    zero for every normal deployment. Used as a component figure elsewhere;
    for "the true cash position as of a date" use current_cash_position()
    below, which is exact by construction rather than approximated from this
    plus income and expense totals (a transfer between funds can otherwise
    throw a hand-built approximation off by a small amount)."""
    return Department.objects.aggregate(
        t=models.Sum("opening_balance"))["t"] or Decimal(0)


def current_cash_position(as_of=None):
    """The true, exact total cash & bank position across every fund as of a
    date — the same figure the Statement of Financial Position shows as
    "cash", computed the same way (the sum of every fund's own closing
    balance from reports.services.balances.department_summary), so this can
    never drift from the SOFP the way a hand-rebuilt "opening + income -
    expenses" approximation could (a fund transfer, for instance, is exactly
    accounted for here because department_summary already includes it)."""
    import datetime as _dt
    from decimal import Decimal as _Decimal
    from reports.services import balances
    as_of = as_of or _dt.date.today()
    rows = balances.department_summary(None, as_of)
    return sum((r["closing"] for r in rows), _Decimal(0))


def is_directly_chargeable(dept, components=None):
    """Can an operating expense be charged to THIS fund on its own?

    The one definition of that rule. `expense_departments` builds the picker
    from it and `collection_descendants` builds the balance roll-up from it,
    so the fund a treasurer may choose and the fund whose money is counted as
    spendable can never disagree — the two-copies drift this project keeps
    recording (#137b, #10, the v3.10 net-assets series).

    Pass `components` (the result of `split_component_dept_ids()`) when
    calling this in a loop, so the component set is resolved once.
    """
    comp = split_component_dept_ids() if components is None else components
    if not dept.active or not dept.show_in_expenses:
        return False
    if dept.id in comp or dept.is_trust or dept.collection_only:
        return False
    # a sub-account whose parent keeps spending at the parent level
    if dept.parent_id and not (dept.parent and dept.parent.children_in_expenses):
        return False
    return True


def collection_descendants(dept):
    """Sub-accounts whose money can only ever be spent THROUGH `dept`.

    A child that cannot be charged an expense on its own is collecting on its
    parent's behalf — which is precisely what `children_in_expenses=False`
    says ("expenses use the parent fund only; sub-accounts are for
    collections") and what the `collection_only` flag says explicitly. Its
    receipts are therefore part of what the parent has available to spend, and
    without this the parent reads as overdrawn while the money sits one level
    down.

    Descent STOPS at a child that is itself directly chargeable: that child is
    its own spending unit, so its money is available from itself and its own
    sub-accounts roll into it, not into its grandparent. Counting it here too
    would make the same balance spendable from two places.
    """
    comp = split_component_dept_ids()
    out, seen, stack = [], {dept.id}, [dept]
    while stack:
        node = stack.pop()
        for child in node.subgroups.select_related("parent"):
            if child.id in seen:      # a cycle would otherwise loop forever
                continue
            seen.add(child.id)
            if is_directly_chargeable(child, comp):
                continue
            out.append(child)
            stack.append(child)
    return out


def expense_departments():
    """Departments that may be charged operating expenses. Excludes split-offering
    halves, sub-accounts whose parent keeps expenses at the parent level, funds
    hidden from expenses, and TRUST funds — trust money is restricted: held as a
    liability and only remitted to the field, never spent on operations.
    (Remittance postings are created by the remittance flow, not this picker.)"""
    comp = split_component_dept_ids()
    return [d for d in Department.objects
            .filter(active=True, show_in_expenses=True).select_related("parent")
            if is_directly_chargeable(d, comp)]


def income_departments():
    """Departments that may receive giving directly: excludes split-offering
    halves (those come via the split fund as one component)."""
    comp = split_component_dept_ids()
    return [d for d in Department.objects.filter(active=True) if d.id not in comp]


MONTHS_SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _q2(v):
    return Decimal(v).quantize(Decimal("0.01"))


def spread_evenly(total, months=range(12)):
    """Split ``total`` over the given month indexes (0 = January) in whole
    cents, putting any rounding remainder on the last month, so the parts
    always add back to the total exactly. Returns a 12-item list."""
    months = list(months)
    out = [Decimal(0)] * 12
    if not months:
        return out
    total = Decimal(total or 0)
    share = _q2(total / len(months))
    for m in months:
        out[m] = share
    out[months[-1]] += total - share * len(months)
    return out


class MonthlyPlanMixin(models.Model):
    """When in the year a budget line's money is expected, month by month.

    ``monthly`` holds twelve amounts, January first. Lines entered before
    months existed have it empty: they are read as their quarter's three months
    when a quarter is set, otherwise spread evenly over the year, which is what
    every report already assumed for them. ``amount`` always stays the line's
    total for the year, so nothing that reads only the total changes.
    """
    monthly = models.JSONField(
        default=list, blank=True,
        help_text="Twelve amounts, January first. Empty = spread over the year "
                  "(or over its quarter, when one is set).")

    class Meta:
        abstract = True

    def month_amounts(self):
        vals = self.monthly or []
        if len(vals) == 12:
            try:
                return [Decimal(str(v or 0)) for v in vals]
            except Exception:  # noqa: BLE001 - a hand-edited bad value
                pass
        q = getattr(self, "quarter", "") or ""
        if q in ("Q1", "Q2", "Q3", "Q4"):
            start = (int(q[1]) - 1) * 3
            return spread_evenly(self.amount, range(start, start + 3))
        return spread_evenly(self.amount)

    def set_months(self, values):
        """Store twelve monthly amounts and make ``amount`` their total. A
        quarter is kept only while every amount falls inside it."""
        vals = [_q2(v or 0) for v in (list(values) + [0] * 12)[:12]]
        self.monthly = [str(v) for v in vals]
        self.amount = sum(vals, Decimal(0))
        if hasattr(self, "quarter"):
            used = {i // 3 for i, v in enumerate(vals) if v}
            self.quarter = f"Q{used.pop() + 1}" if len(used) == 1 else ""

    @property
    def is_phased(self):
        return len(self.monthly or []) == 12

    @property
    def when_label(self):
        """A short reading of when the money falls: "Mar", "Every month",
        "Q2", "Spread over the year", or the months it touches."""
        vals = self.month_amounts()
        nz = [i for i, v in enumerate(vals) if v]
        if not self.is_phased:
            q = getattr(self, "quarter", "") or ""
            return q if q else "Spread over the year"
        if not nz:
            return "—"
        if len(nz) == 1:
            return MONTHS_SHORT[nz[0]]
        if len(nz) == 12 and len(set(vals)) == 1:
            return "Every month"
        if len(nz) <= 4:
            return ", ".join(MONTHS_SHORT[i] for i in nz)
        return f"{len(nz)} months"


class BudgetAccount(models.Model):
    """A heading for one annual plan. Only its member funds have ledger accounts."""
    year = models.PositiveIntegerField()
    name = models.CharField(max_length=80)
    version = models.PositiveIntegerField(default=1)
    history = HistoricalRecords()

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["year", "name"], name="unique_budget_account_per_year"),
        ]

    def __str__(self):
        return self.name


class Budget(models.Model):
    """A fund's planned budget for a financial year (year-scoped, unlike the legacy
    Department.annual_budget field which it supersedes)."""
    year = models.PositiveIntegerField(db_index=True)
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="budgets")
    account = models.ForeignKey(BudgetAccount, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="budgets")
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    note = models.CharField(max_length=200, blank=True)
    history = HistoricalRecords()

    class Meta:
        unique_together = ("year", "department")
        ordering = ["-year", "department__name"]

    def __str__(self):
        return f"{self.department.name} {self.year}: {self.amount}"

    @property
    def lines_total(self):
        """Planned EXPENSES: the total of the expense breakdown lines. Income
        is kept in its own lines (``income_lines``) and never counted here."""
        from django.db.models import Sum
        return self.lines.aggregate(t=Sum("amount"))["t"] or 0

    @property
    def income_total(self):
        from django.db.models import Sum
        return self.income_lines.aggregate(t=Sum("amount"))["t"] or 0


class BudgetIncomeLine(MonthlyPlanMixin):
    """A line of PROJECTED INCOME in a fund's annual budget: what the fund
    expects to receive, and when (e.g. "Registration 24,000 in January").

    Kept apart from ``BudgetLine`` (planned spending) on purpose, so every
    report that has only ever read ``budget.lines`` as spending keeps doing so.
    """
    budget = models.ForeignKey(Budget, on_delete=models.CASCADE, related_name="income_lines")
    name = models.CharField(max_length=120)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    note = models.CharField(max_length=200, blank=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name}: {self.amount} (income)"


class BudgetLine(MonthlyPlanMixin):
    """An optional breakdown line within a fund's annual budget. If a category is
    set, the line's actual spend can be measured against it."""
    budget = models.ForeignKey(Budget, on_delete=models.CASCADE, related_name="lines")
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=14, blank=True,
                                help_text="Optional expense category, for line-level actuals.")
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    quarter = models.CharField(
        max_length=2, blank=True,
        choices=[("Q1", "Q1 (Jan–Mar)"), ("Q2", "Q2 (Apr–Jun)"),
                 ("Q3", "Q3 (Jul–Sep)"), ("Q4", "Q4 (Oct–Dec)")],
        help_text="Optional: the quarter the fund expects to spend this line, "
                  "for planning insight. Leave blank for spread across the year.")
    source_fund = models.ForeignKey("Department", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="funded_budget_lines",
        help_text="Where the money comes from. Leave blank to fund it from the "
                  "department's own funds; or choose the Local Church Budget or "
                  "another fund.")
    history = HistoricalRecords()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name}: {self.amount}"

    @property
    def source_label(self):
        if self.source_fund_id is None:
            return self.budget.department.name + " (own funds)"
        return self.source_fund.name

    @property
    def quarter_label(self):
        return dict(self._meta.get_field("quarter").choices).get(self.quarter, "Whole year")

    @property
    def source_kind(self):
        """'OWN', 'LCB' or 'OTHER' — used to summarise funding on the board report."""
        if self.source_fund_id is None:
            return "OWN"
        lcb = lcb_fund()
        if lcb and self.source_fund_id == lcb.id:
            return "LCB"
        return "OTHER"


class BudgetYear(models.Model):
    """The church's budget for one year as a document: the words around the
    figures, and whether the board has approved it.

    Approving keeps a copy of every fund's figures (``baseline``), so reports
    can show the approved budget beside the budget as later revised, and every
    change after approval needs a reason (``BudgetRevision``).
    """

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        APPROVED = "APPROVED", "Approved by the board"

    year = models.PositiveIntegerField(unique=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    introduction = models.TextField(
        blank=True, help_text="What budgeting is for and why the church has one.")
    objectives = models.TextField(blank=True, help_text="One objective per line.")
    funding_sources = models.TextField(blank=True, help_text="One source per line.")
    committee = models.TextField(
        blank=True, help_text="One member per line, e.g. \"Jane Doe – Secretary\".")
    closing_note = models.TextField(
        blank=True, help_text="How the board will review the budget during the year.")
    approved_on = models.DateField(null=True, blank=True)
    approval_ref = models.CharField(max_length=120, blank=True,
                                    help_text="Board minute or resolution number.")
    approved_by = models.ForeignKey("auth.User", null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")
    baseline = models.JSONField(default=dict, blank=True,
                                help_text="Every fund's figures as approved.")
    review_notes = models.TextField(blank=True,
                                    help_text="Observations added to the budget review.")
    recommendations = models.TextField(blank=True,
                                       help_text="Recommendations in the budget review, one per line.")
    history = HistoricalRecords()

    class Meta:
        ordering = ["-year"]

    def __str__(self):
        return f"Budget {self.year} ({self.get_status_display()})"

    @property
    def is_approved(self):
        return self.status == self.Status.APPROVED

    @staticmethod
    def _lines(text):
        return [ln.strip(" \t-\u2022") for ln in (text or "").splitlines() if ln.strip(" \t-\u2022")]

    @property
    def objectives_list(self):
        return self._lines(self.objectives)

    @property
    def funding_sources_list(self):
        return self._lines(self.funding_sources)

    @property
    def committee_list(self):
        return self._lines(self.committee)

    @property
    def recommendations_list(self):
        return self._lines(self.recommendations)


class BudgetRevision(models.Model):
    """A change to a budget after the board approved it, with the reason."""
    year = models.PositiveIntegerField(db_index=True)
    department = models.ForeignKey(Department, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    change = models.CharField(max_length=300)
    reason = models.CharField(max_length=300)
    income_delta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    expense_delta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    created_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.year}: {self.change}"


def lcb_fund():
    """The Local Church Budget fund (the account LCB money flows through), or None.

    Honours the LCB departments chosen in Settings first (the first configured one
    is treated as the main fund); otherwise falls back to matching by name."""
    try:
        from core.models import SiteConfig
        chosen = SiteConfig.get().lcb_departments.order_by("name").first()
        if chosen:
            return chosen
    except Exception:  # noqa: BLE001 — config/table may not be ready (e.g. migrations)
        pass
    qs = Department.objects.filter(fund_type=Department.FundType.LOCAL)
    return (qs.filter(name__istartswith="LCB ").first()
            or qs.filter(name__icontains="Local Church Budget").exclude(
                subgroups__isnull=False).first()
            or qs.filter(name__icontains="LCB").first())


def lcb_fund_ids():
    """Every fund in the LCB FAMILY: the funds a church has configured in
    Settings under "Local Church Budget (LCB) funds", **plus their subgroups**.

    The configured list is authoritative. Only where a church has configured
    nothing does this fall back to matching on the name — which is a guess, and
    was previously the ONLY thing some callers did, so a church that had
    carefully listed its LCB funds in Settings found that setting quietly
    ignored and its funds matched (or missed) by whether somebody had spelt
    "LCB" into the name.
    """
    try:
        from core.models import SiteConfig
        chosen = set(SiteConfig.get().lcb_departments.values_list("id", flat=True))
    except Exception:  # noqa: BLE001 — config/table may not be ready
        chosen = set()

    if chosen:
        # subgroups belong to their parent's family — LCB money that lands in an
        # LCB subgroup is still LCB money, and a treasurer who listed the parent
        # should not have to list every child
        subs = set(Department.objects
                   .filter(parent_id__in=chosen)
                   .values_list("id", flat=True))
        return chosen | subs

    # legacy fallback: no LCB funds configured, so guess from the name
    from django.db.models import Q
    named = Department.objects.filter(
        Q(name__icontains="LCB") | Q(name__icontains="Local Church Budget")
        | Q(parent__name__icontains="LCB")
        | Q(parent__name__icontains="Local Church Budget"))
    return set(named.values_list("id", flat=True))


def receiptable_fund_ids():
    """The funds a church normally turns into a formal receipt: every TRUST
    fund, plus the whole LCB family.

    This is the single definition of "Trust + LCB" — the same phrase the
    Sabbath-confirm scope setting uses, and now the same code behind it. It
    previously existed only as a private, name-matching helper inside the
    statement importer, so two different screens could (and did) disagree about
    which funds counted.
    """
    trust = set(Department.objects
                .filter(fund_type=Department.FundType.TRUST)
                .values_list("id", flat=True))
    return trust | lcb_fund_ids()


class DepartmentLeadership(models.Model):
    """Links a user (with the Leader role) to a department they lead. A leader
    may lead more than one department; each gets a row. Leaders get a read-only,
    scoped dashboard for exactly the departments listed here (plus those funds'
    own sub-accounts and development groups)."""
    user = models.ForeignKey("auth.User", on_delete=models.CASCADE,
                             related_name="led_departments")
    department = models.ForeignKey(Department, on_delete=models.CASCADE,
                                   related_name="leaders")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "department"],
                                    name="uniq_user_department_lead"),
        ]
        verbose_name_plural = "Department leaderships"

    def __str__(self):
        return f"{self.user} leads {self.department}"


def subtree_ids(root_ids):
    """A fund's id together with every sub-account beneath it, at any depth.

    Church funds are a tree on purpose: CAMP MEETING is the fund, and CAMP_1 …
    CAMP_30 are where the money actually lands. So "was this given to the camp
    meeting fund" can only be answered by the whole subtree — asking about the
    parent alone answers "no" for every gift a member actually made.

    Level by level rather than recursively, so the number of queries is the
    depth of the tree (two or three in practice) and not the number of funds.
    """
    root_ids = [r for r in (root_ids or []) if r]
    if not root_ids:
        return set()
    all_ids = set(root_ids)
    frontier = set(root_ids)
    while frontier:
        children = set(Department.objects.filter(parent_id__in=frontier)
                       .exclude(id__in=all_ids).values_list("id", flat=True))
        if not children:
            break
        all_ids |= children
        frontier = children
    return all_ids


def departments_led_by(user):
    """The set of Department objects a leader may see: the departments they are
    assigned to, plus ALL their sub-accounts at any depth (children, grandchildren
    …). So assigning the parent fund (e.g. CAMP MEETING) automatically gives the
    leader its whole tree (CAMP_1 … CAMP_30). Office staff are not constrained
    here — this only scopes the Leader role. Returns a queryset.
    """
    led_ids = list(DepartmentLeadership.objects.filter(user=user)
                   .values_list("department_id", flat=True))
    if not led_ids:
        return Department.objects.none()
    return Department.objects.filter(id__in=subtree_ids(led_ids)).distinct()


class FundLeader(models.Model):
    """A contact for a fund / development-group leader — name, phone and
    optional email — used from Funds & setup to SMS period balances and email
    fund statements. Distinct from ``DepartmentLeadership``, which gates the
    logged-in Leader portal."""
    name = models.CharField(max_length=120)
    phone = models.CharField(
        max_length=20, blank=True,
        help_text="Kenyan mobile (07… / 01… / 254…). Required to send SMS.")
    email = models.EmailField(
        blank=True,
        help_text="Optional. Required to email statements.")
    active = models.BooleanField(default=True)
    notes = models.CharField(max_length=255, blank=True)
    departments = models.ManyToManyField(
        Department, blank=True, related_name="fund_leader_contacts",
        help_text="Funds whose opening / receipts / expenses / closing are "
                  "sent to this leader. Sub-accounts of a linked fund are "
                  "emailed as separate statements.")
    groups = models.ManyToManyField(
        DevelopmentGroup, blank=True, related_name="fund_leader_contacts",
        help_text="Optional development group(s) this leader is responsible for.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        from members.models import normalize_phone
        if self.name:
            self.name = " ".join(self.name.split())
        if self.phone:
            self.phone = normalize_phone(self.phone) or self.phone.strip()
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    @property
    def has_valid_phone(self):
        from members.models import normalize_phone
        return bool(normalize_phone(self.phone))

    @property
    def has_valid_email(self):
        if not self.email:
            return False
        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError
        try:
            validate_email(self.email)
            return True
        except ValidationError:
            return False


class BudgetProposal(models.Model):
    """A leader's proposed budget for one fund and year (recommendation C2).

    Drafted and submitted by a leader, approved or returned by a treasurer.
    Approving writes the figures into ``Budget`` and its ``BudgetLine`` rows;
    the proposal itself is kept, so every approved version (and the revisions
    that replaced it, marked superseded) can be read later.
    """

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
        RETURNED = "RETURNED", "Returned for changes"
        APPROVED = "APPROVED", "Approved"
        SUPERSEDED = "SUPERSEDED", "Approved, later revised"
        WITHDRAWN = "WITHDRAWN", "Withdrawn"

    EDITABLE = (Status.DRAFT, Status.RETURNED)

    department = models.ForeignKey(Department, on_delete=models.CASCADE,
                                   related_name="budget_proposals")
    year = models.PositiveIntegerField(db_index=True)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT,
                              db_index=True)
    note = models.TextField(blank=True, help_text="Anything the treasurer should know.")
    created_by = models.ForeignKey("auth.User", on_delete=models.PROTECT,
                                   related_name="budget_proposals")
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey("auth.User", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    replaced_total = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="The fund's budget for the year just before this proposal was "
                  "approved, for comparison.")
    history = HistoricalRecords()

    class Meta:
        ordering = ["-year", "department__name", "-version"]

    def __str__(self):
        return f"{self.department.name} {self.year} v{self.version} ({self.get_status_display()})"

    @property
    def total(self):
        """Planned spending in the proposal (income lines are not spending)."""
        return sum((ln.amount for ln in self.lines.all() if ln.kind != "INCOME"), Decimal(0))

    @property
    def income_total(self):
        return sum((ln.amount for ln in self.lines.all() if ln.kind == "INCOME"), Decimal(0))

    @property
    def editable(self):
        return self.status in self.EDITABLE


class BudgetProposalLine(MonthlyPlanMixin):
    KIND_CHOICES = [("EXPENSE", "Expense"), ("INCOME", "Income")]
    proposal = models.ForeignKey(BudgetProposal, on_delete=models.CASCADE, related_name="lines")
    kind = models.CharField(max_length=7, choices=KIND_CHOICES, default="EXPENSE")
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=14, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    quarter = models.CharField(max_length=2, blank=True)
    note = models.CharField(max_length=200, blank=True)
    #: Carried from the budget line it started from (Local Church Budget or
    #: another fund), so approving keeps the line's funding as it was.
    source_fund = models.ForeignKey("Department", null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name}: {self.amount}"
