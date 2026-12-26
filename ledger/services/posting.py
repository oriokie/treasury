"""Seed the chart of accounts and post balanced journal entries from the source
documents. The general ledger is a faithful projection of what users record:

  Local receipt      DR Cash            CR Income (by kind)
  Unallocated bank   DR Cash            CR Receipts pending allocation
  Trust receipt      DR Cash            CR Trust funds payable        (a liability)
  Recurrent expense  DR Expense         CR Cash
  Capital expense    DR Fixed assets    CR Cash
  Trust remittance   DR Trust payable   CR Cash
  Opening balances   DR Cash (+assets)  CR Accumulated funds / Trust payable

Inter-fund transfers move equity between two fund tags on the same control
account, with zero net effect on the church. Bank DEBIT transactions are represented by their expense, so
they are not posted twice.
"""
import datetime as dt
import threading
from contextlib import contextmanager
from decimal import Decimal

from django.db import transaction as db_tx

from ledger.models import Account, JournalEntry, JournalLine, JournalEntryArchive


def _stored_cents(value):
    """Return a stored monetary aggregate in cents.

    SQLite may SUM decimal columns using floating point; arithmetic noise
    below the persisted precision is not a real fraction of a cent.
    """
    return (value or Decimal(0)).quantize(Decimal("0.01"))


# ---- Chart of accounts ----------------------------------------------------
CHART = [
    # --- Assets (1xxx) ---
    ("1000", "Cash & bank", "ASSET", "CASH"),
    ("1010", "Petty cash on hand", "ASSET", "PETTY_CASH"),
    ("1020", "Mobile money (M-Pesa)", "ASSET", "MOBILE_MONEY"),
    ("1200", "Staff advances (receivable)", "ASSET", "STAFF_ADVANCES"),
    ("1300", "Prepayments", "ASSET", "PREPAYMENTS"),
    ("1400", "Other receivables", "ASSET", "RECEIVABLES"),
    ("1500", "Fixed assets", "ASSET", "FIXED_ASSETS"),
    ("1550", "Construction in progress", "ASSET", "CWIP"),
    ("1600", "Accumulated depreciation", "ASSET", "ACCUM_DEPRECIATION"),
    # --- Liabilities (2xxx) ---
    ("2000", "Trust funds payable (to field)", "LIABILITY", "TRUST_PAYABLE"),
    ("2100", "Accruals", "LIABILITY", "ACCRUALS"),
    ("2200", "Accounts payable", "LIABILITY", "PAYABLES"),
    ("2300", "Loans payable (to lenders)", "LIABILITY", "LOANS_PAYABLE"),
    ("2400", "Statutory deductions payable (PAYE/NSSF/NHIF)", "LIABILITY", "STATUTORY_PAYABLE"),
    # --- Equity / fund balances (3xxx) ---
    ("3000", "Accumulated fund balances", "EQUITY", "ACCUM_FUNDS"),
    ("3100", "Capital (asset) fund", "EQUITY", "CAPITAL_FUND"),
    ("3200", "Designated / restricted funds", "EQUITY", "DESIGNATED_FUNDS"),
    ("3300", "Asset revaluation reserve", "EQUITY", "ASSET_REVAL_RESERVE"),
    ("3900", "Opening balance equity", "EQUITY", "OPENING_EQUITY"),
    # --- Income (4xxx) ---
    ("4100", "Tithe", "INCOME", "INC_TITHE"),
    ("4200", "Offerings & general income", "INCOME", "INC_OFFERINGS"),
    ("4300", "Development & projects", "INCOME", "INC_DEVELOPMENT"),
    ("4400", "Interest & investment income", "INCOME", "INC_INTEREST"),
    ("4500", "Fundraising & camp meeting", "INCOME", "INC_FUNDRAISING"),
    ("4600", "Donations & gifts in kind", "INCOME", "INC_DONATIONS"),
    ("4700", "Gain on disposal of assets", "INCOME", "ASSET_DISPOSAL_GAIN"),
    ("4900", "Other income", "INCOME", "INC_OTHER"),
    # --- Asset-related expenses at fixed codes below EXPENSE_BASE (5100) so the
    #     dynamic per-category expense allocator never collides with them ---
    ("5000", "Depreciation", "EXPENSE", "DEPRECIATION_EXPENSE"),
    ("5010", "Loss on disposal of assets", "EXPENSE", "ASSET_DISPOSAL_LOSS"),
    ("5020", "Asset impairment", "EXPENSE", "ASSET_IMPAIRMENT"),
]
# expense accounts are generated per Expense.Category as 5xxx
EXPENSE_BASE = 5100


def ensure_chart():
    """Create the chart of accounts if missing. Idempotent.

    Each Expense.Category gets its own permanent account code the first time
    it's seen. That code is assigned as "one past the highest account code
    already on record", never from the category's position in
    Expense.Category.choices — a real production incident showed why:
    inserting SALARIES/LEASE in the middle of the choices list shifted every
    later category's positional index, so UTILITIES (which already had code
    5105 on disk from before the insertion) collided with the newly-computed
    code for SALARIES (also 5105, from ITS new position) — a duplicate-key
    IntegrityError on Account.code that made the ledger un-rebuildable.
    Assigning by "next free code" is immune to list reordering: an existing
    category's code, once assigned, never changes and is never reused."""
    from cashbook.models import Expense
    for code, name, typ, key in CHART:
        Account.objects.get_or_create(
            system_key=key, defaults={"code": code, "name": name, "type": typ})
    _suspense_account()
    existing_codes = set(Account.objects.values_list("code", flat=True))
    next_code = EXPENSE_BASE
    for val, label in Expense.Category.choices:
        key = f"EXP_{val}"
        if Account.objects.filter(system_key=key).exists():
            continue
        while str(next_code) in existing_codes:
            next_code += 1
        Account.objects.get_or_create(
            system_key=key, defaults={"code": str(next_code), "name": label, "type": "EXPENSE"})
        existing_codes.add(str(next_code))
        next_code += 1

    # v3.02 briefly recognised donated assets as income (account 4610). They are
    # now credited to net assets instead (see post_acquisition), so retire that
    # account — but only if nothing was ever posted to it, so no history is lost.
    stale = Account.objects.filter(system_key="DONATED_ASSET_INCOME").first()
    if stale and not JournalLine.objects.filter(account=stale).exists():
        stale.delete()


_acct_cache = threading.local()


@contextmanager
def account_cache():
    """Memoise `_acct` lookups for the duration of a batch posting.

    A bulk repost resolved the same three or four system accounts once per
    document; the chart of accounts does not change inside one posting pass, so
    one lookup per key is enough. Nesting reuses the outer cache."""
    outer = getattr(_acct_cache, "memo", None)
    if outer is None:
        # A batch may span tenant contexts; every church uses the "default"
        # alias, so a plain key can reuse another church's account ID.
        from tenants.context import ChurchKeyedCache
        _acct_cache.memo = ChurchKeyedCache()
    try:
        yield
    finally:
        if outer is None:
            _acct_cache.memo = None


def _acct(key):
    memo = getattr(_acct_cache, "memo", None)
    if memo is not None and key in memo:
        return memo[key]
    acct = Account.objects.filter(system_key=key).first()
    if memo is not None:
        memo[key] = acct
    return acct


def chart_ready():
    from core.perfcache import scoped_lookup
    return scoped_lookup("ledger.chart_ready", lambda: Account.objects.filter(
        system_key="CASH").exists())


def _income_key_for(dept):
    """Map a local fund to an income account. An explicit override
    (Department.income_account) always wins; otherwise fall back to guessing
    from the fund's name."""
    if getattr(dept, "income_account", ""):
        return dept.income_account
    n = (dept.name or "").lower()
    if "tithe" in n:
        return "INC_TITHE"
    if "develop" in n or "project" in n:
        return "INC_DEVELOPMENT"
    if "offering" in n or "budget" in n or "church" in n or "youth" in n or "sabbath" in n:
        return "INC_OFFERINGS"
    return "INC_OFFERINGS"


class UnbalancedEntryError(Exception):
    """Raised if a journal entry's debits and credits don't sum to the same
    total, or a line carries both a debit and a credit. This should never
    trigger from any current posting path — every one of them builds balanced
    entries by construction — but nothing enforced that at the schema level,
    so this is a defence-in-depth safeguard against a future posting path (or
    a mistake in one) silently corrupting the general ledger."""


def _replace_entries(source_type, source_id=None, *, filter_kwargs=None, exclude_kwargs=None, entries=None):
    """Delete the existing journal entry/entries for a source document so a
    fresh one can be posted — first archiving their current detail (if
    SiteConfig.archive_replaced_ledger_entries is on) so a correction never
    silently erases what the ledger said before it, even though the live
    ledger always reflects only the current, correct posting."""
    if entries is not None:
        qs = entries
    elif filter_kwargs is not None:
        qs = JournalEntry.objects.filter(**filter_kwargs)
    else:
        qs = JournalEntry.objects.filter(source_type=source_type, source_id=source_id)
    if exclude_kwargs is not None:
        qs = qs.exclude(**exclude_kwargs)
    try:
        from core.models import SiteConfig
        archive_on = SiteConfig.get().archive_replaced_ledger_entries
    except Exception:  # noqa: BLE001 — archiving must never block a repost
        archive_on = False
    if archive_on:
        snapshots = []
        for je in qs.prefetch_related("lines__account", "lines__department"):
            try:
                snapshots.append(JournalEntryArchive(
                    date=je.date, memo=je.memo, source_type=je.source_type,
                    source_id=je.source_id, original_entry_id=je.id,
                    original_number=je.number,
                    original_created_at=je.created_at,
                    lines=[{"account_code": ln.account.code, "account_name": ln.account.name,
                            "department_id": ln.department_id,
                            "department_name": ln.department.name if ln.department_id else None,
                            "debit": str(ln.debit), "credit": str(ln.credit)}
                           for ln in je.lines.all()]))
            except Exception:  # noqa: BLE001 — one bad snapshot must not block the repost
                from core.utils import log_exception as _lx; _lx("ledger archive")
        if snapshots:
            try:
                JournalEntryArchive.objects.bulk_create(snapshots, batch_size=200)
            except Exception:  # noqa: BLE001 — archiving must never block a repost
                from core.utils import log_exception as _lx; _lx("ledger archive")
    qs.delete()


def _entry(date, memo, source_type, source_id, lines, *, _savepoint=True):
    """Write a balanced journal header, its number and all lines atomically.

    Direct callers get an isolated savepoint even inside a wider transaction.
    A posting helper that already owns a rollback boundary can omit the
    redundant savepoint. Django still marks its enclosing transaction for
    rollback if a write fails; it cannot commit only the header.
    """
    with db_tx.atomic(savepoint=_savepoint):
        return _write_entry(date, memo, source_type, source_id, lines)


def _write_entry(date, memo, source_type, source_id, lines):
    """Validate and persist the entry inside _entry's transaction boundary."""
    # Validate the values as they will be persisted. Balancing fractional
    # cents can become unbalanced once the database rounds individual lines;
    # non-finite or over-limit values cannot be stored at all. Existing
    # source amounts can be signed. Their posting helpers flip the sides
    # before writing. The journal stores a magnitude on one side only.
    lines = list(lines)
    field = JournalLine._meta.get_field("debit")
    maximum = Decimal(10) ** (field.max_digits - field.decimal_places)
    cent = Decimal(1).scaleb(-field.decimal_places)
    for ln in lines:
        for amount in ln[1:3]:
            value = Decimal(amount)
            if (not value.is_finite() or value < 0 or value >= maximum
                    or value != value.quantize(cent)):
                raise UnbalancedEntryError(
                    f"Refusing an invalid journal amount ({source_type} #{source_id}): {value}")
        if ln[1] and ln[2]:
            raise UnbalancedEntryError(
                f"Refusing to post a line with both a debit and a credit "
                f"({source_type} #{source_id}): {ln!r}")
    if len(lines) < 2:
        raise UnbalancedEntryError(
            f"Refusing a journal with fewer than two lines ({source_type} #{source_id})")
    total_debit = sum((ln[1] for ln in lines), Decimal(0))
    total_credit = sum((ln[2] for ln in lines), Decimal(0))
    if not total_debit and not total_credit:
        raise UnbalancedEntryError("A journal must move a nonzero amount.")
    if total_debit != total_credit:
        raise UnbalancedEntryError(
            f"Refusing to post an unbalanced entry ({source_type} #{source_id}): "
            f"debits {total_debit} != credits {total_credit}. memo={memo!r}")
    je = JournalEntry.objects.create(date=date, memo=memo[:200],
                                     source_type=source_type, source_id=source_id)
    JournalLine.objects.bulk_create([
        JournalLine(entry=je, account=a, debit=d, credit=c,
                    department=(ln[3] if len(ln) > 3 else None))
        for ln in lines for (a, d, c) in [ln[:3]]])
    return je


def _post_pair(date, memo, stype, sid, debit_acct, credit_acct, amount, dept=None):
    """Post a simple two-line entry; negative amounts flip the sides (reversals).
    Both lines are tagged with the fund the entry concerns."""
    if amount == 0:
        return None
    if not debit_acct or not credit_acct:
        raise UnbalancedEntryError(f"Missing account for {stype} #{sid}. Check the chart of accounts.")
    a = abs(amount)
    if amount > 0:
        lines = [(debit_acct, a, Decimal(0), dept), (credit_acct, Decimal(0), a, dept)]
    else:
        lines = [(credit_acct, a, Decimal(0), dept), (debit_acct, Decimal(0), a, dept)]
    # Every pair posting is already enclosed by its document's @atomic
    # boundary (including the deletion/archiving of the prior posting).
    # Reuse that rollback boundary rather than issuing two more savepoint
    # queries for every receipt in a bulk allocation.
    return _entry(date, memo, stype, sid, lines, _savepoint=False)


# ---- Posting individual documents ----------------------------------------
def _is_trust(dept):
    """Authoritative trust test. Always read the fund_type field, never the
    cacheable is_trust flag, so the ledger classifies a fund exactly as the
    balance engine does and the two can never disagree (which would break the
    reconciliation)."""
    from departments.models import Department
    return dept is not None and dept.fund_type == Department.FundType.TRUST



def _suspense_account():
    """Create the pending-bank liability on new and pre-existing charts.

    A church may already use 2500. Keep every existing code and historical
    posting untouched. Serialize the first use on the cash account because
    system_key itself need not be unique for custom accounts.
    """
    key = "UNALLOCATED_RECEIPTS"
    account = _acct(key)
    if account is not None:
        return account
    with db_tx.atomic():
        Account.objects.select_for_update().get(system_key="CASH")
        current = Account.objects.select_for_update().filter(system_key=key).first()
        if current:
            return current
        used = set(Account.objects.filter(code__startswith="2").values_list("code", flat=True))
        for code in range(2500, 3000):
            if str(code) not in used:
                return Account.objects.create(
                    code=str(code), name="Bank receipts pending allocation",
                    type=Account.Type.LIABILITY, system_key=key)
    raise UnbalancedEntryError("No free liability code for pending bank receipts (2500–2999).")


def _is_loan_receipt(txn):
    """A loan receipt is excluded from income and linked to its loan.

    Resolve the persisted link even when a caller still holds a bank credit
    fetched before the loan event was indexed. Let database errors roll back
    a repost instead of silently recognizing debt as income.
    """
    if not getattr(txn, "excluded_from_income", False):
        return False
    from loans.models import LoanTransaction
    return LoanTransaction.objects.filter(receipt_transaction_id=txn.pk).exists()


@db_tx.atomic
def post_transaction(txn, *, _replaced=False):
    """Income receipt. Skips bank-debit-direction rows (represented by expenses).

    Bank memos (``manual_receipt``) are the statement half of a paper receipt —
    income lives on the envelope counterpart. Any prior journal is withdrawn
    and nothing is re-posted, so bulk mark-processed does not recreate an
    INC_OTHER entry for every memo it creates.
    """
    from giving.models import Transaction
    from .receipts import postable_receipt
    if not _replaced:
        _replace_entries("transaction", txn.pk)
    if not postable_receipt(txn):
        return
    cash = _acct("CASH")
    dept = txn.department
    if _is_loan_receipt(txn):
        # loan money in: a liability, never income (mirrors the trust shape)
        credit = _acct("LOANS_PAYABLE") or _acct("PAYABLES")
    elif _is_trust(dept):
        credit = _acct("TRUST_PAYABLE")
    elif (dept is None and txn.channel == Transaction.Channel.BANK
          and not txn.excluded_from_income and not txn.processed_via_envelope):
        # The financial position carries unassigned bank money as cash and
        # an equal liability. Allocation replaces this pair with the real fund.
        credit = _suspense_account()
    else:
        credit = _acct(_income_key_for(dept)) if dept else _acct("INC_OTHER")
    who = txn.payer_name or txn.reference or "Receipt"
    _post_pair(txn.date, f"Receipt: {who}", "transaction", txn.pk, cash, credit, txn.amount, dept)


def repost_transactions(txns):
    """Bring the ledger in step for many transactions after a bulk update that
    bypassed post_save. Every prior journal entry for the batch goes in ONE
    delete (archived first when that is switched on), then each transaction that
    still owns a journal is posted. Bank memos have no journal of their own, so
    they only get the delete."""
    txns = list(txns)
    if not txns:
        return
    with db_tx.atomic(), account_cache():
        _replace_entries(
            "transaction",
            filter_kwargs={"source_type": "transaction",
                           "source_id__in": [t.pk for t in txns]})
        for t in txns:
            if not getattr(t, "is_bank_memo", False):
                post_transaction(t, _replaced=True)


def _expense_account(exp):
    """Debited on approval, credited on return of the same funds."""
    from cashbook.models import Expense
    if exp.category == Expense.Category.REMITTANCE:
        return _acct("TRUST_PAYABLE")
    if exp.category == Expense.Category.LOAN_REPAYMENT:
        return _acct("LOANS_PAYABLE") or _acct("PAYABLES")
    if exp.expenditure_type == Expense.ExpenditureType.CAPITAL:
        # Until linked to a register asset, the voucher is work in progress.
        if exp.capitalized_asset_id:
            return _acct("FIXED_ASSETS")
        return _acct("CWIP") or _acct("FIXED_ASSETS")
    return _acct(f"EXP_{exp.category}") or _acct("EXP_OTHER")


@db_tx.atomic
def post_expense(exp):
    _replace_entries("expense", exp.pk)
    if exp.affects_balance:
        _post_pair(exp.date, f"{exp.get_category_display()}: {exp.description}",
                   "expense", exp.pk, _expense_account(exp), _acct("CASH"),
                   exp.amount, exp.department)


@db_tx.atomic
def post_refund(ref):
    """Return cash on the refund date, crediting the original expense account."""
    _replace_entries("refund", ref.pk)
    exp = ref.expense
    if exp.affects_balance:
        _post_pair(ref.date, f"Refund: {exp.description}", "refund", ref.pk,
                   _acct("CASH"), _expense_account(exp), ref.amount, exp.department)


@db_tx.atomic
def post_transfer(tr):
    """Inter-fund transfer: an equity reclassification between two funds. Net zero
    for the whole church, but moves the fund-balance claim from source to
    destination (tagged by fund so the ledger reconciles to the fund reports)."""
    _replace_entries("transfer", tr.pk)
    accum = _acct("ACCUM_FUNDS")
    if not accum or tr.amount == 0:
        return
    # The entry form requires positive amounts. A signed legacy transfer
    # must still reconcile with its source and destination in fund reports.
    a = abs(tr.amount)
    source, destination = tr.source, tr.destination
    if tr.amount < 0:
        source, destination = destination, source
    _entry(tr.date, f"Transfer {source.name} → {destination.name}",
           "transfer", tr.pk,
           [(accum, a, Decimal(0), source), (accum, Decimal(0), a, destination)])


@db_tx.atomic
def post_opening():
    """A single dated entry establishing brought-forward balances, with one
    cash line and one equity/liability line per fund (fund-tagged)."""
    from departments.models import Department
    _replace_entries(None, filter_kwargs={"source_type": "opening"})
    cash = _acct("CASH"); accum = _acct("ACCUM_FUNDS"); trust = _acct("TRUST_PAYABLE")
    lines = []
    for d in Department.objects.all():
        ob = d.opening_balance or Decimal(0)
        if not ob:
            continue
        equity = trust if _is_trust(d) else accum
        # A deficit is legitimate but debit and credit columns are magnitudes;
        # reverse the posting sides instead of writing a negative amount.
        if ob > 0:
            lines.append((cash, ob, Decimal(0), d))
            lines.append((equity, Decimal(0), ob, d))
        else:
            lines.append((cash, Decimal(0), -ob, d))
            lines.append((equity, -ob, Decimal(0), d))
    if not lines:
        return
    _entry(_asset_opening_date(), "Opening balances brought forward", "opening", None, lines)


def _asset_opening_date():
    """The common cash and asset opening, at the start of the first book year.

    A first year can have only expenses or founding balances. Neither the first
    receipt in January nor a later rebuild can move that opening into year two.
    """
    from cashbook.models import Expense, FundTransfer
    from core.models import YearEndClose
    from giving.models import Transaction
    dates = [model.objects.order_by("date").values_list("date", flat=True).first()
             for model in (Transaction, Expense, FundTransfer)]
    years = [day.year for day in dates if day]
    first_closed = YearEndClose.effective().order_by("year").values_list("year", flat=True).first()
    if first_closed:
        years.append(first_closed)
    return dt.date(min(years, default=dt.date.today().year), 1, 1)


@db_tx.atomic
def post_asset_opening():
    """Establish the fixed-asset control accounts so they equal the register
    (the subsidiary ledger) as at the opening date — 'opening balances only',
    no historical month-by-month reconstruction (EAM §9.6).

    Self-reconciling: it posts the DELTA needed to bring FIXED_ASSETS and
    ACCUM_DEPRECIATION from whatever they already hold (e.g. legacy capital
    expenses) up to the register totals, with the balancing figure to the
    capital fund. After it runs, the control accounts equal the register by
    construction regardless of what else touched them — which is exactly the
    register↔ledger reconciliation guarantee."""
    from django.db.models import Sum
    from core.metrics import metrics
    _replace_entries(None, filter_kwargs={"source_type": "asset_opening"})
    cost_acct = _acct("FIXED_ASSETS"); accdep = _acct("ACCUM_DEPRECIATION")
    capital = _acct("CAPITAL_FUND") or _acct("ACCUM_FUNDS")
    if not (cost_acct and accdep and capital):
        return
    d0 = _asset_opening_date()

    def _bal(acct, through):
        # Only what is already posted AS AT the opening date. The register's
        # cost is temporal on acquisition, so the opening's target is what was
        # owned at d0; netting against later postings (a payment for an asset
        # bought after d0) would cancel out the very entries that are supposed
        # to bring those later assets on. The two halves move together.
        agg = (JournalLine.objects.filter(account=acct, entry__date__lte=through)
               .exclude(entry__source_type="asset_opening")
               .aggregate(d=Sum("debit"), c=Sum("credit")))
        return _stored_cents(agg["d"]) - _stored_cents(agg["c"])

    target_cost = Decimal(metrics.fixed_assets_cost(d0) or 0)
    # accumulated depreciation is brought in as at the day BEFORE the opening
    # date (prior-period end); the first monthly run (the opening month) then
    # adds that month's charge, so opening + runs ties to the register exactly.
    prior = d0 - dt.timedelta(days=1)
    target_accdep = Decimal(metrics.accumulated_depreciation(prior) or 0)
    delta_cost = target_cost - _bal(cost_acct, d0)
    # accumulated depreciation is a credit-balance (contra-asset): balance = credits - debits
    existing_accdep = -_bal(accdep, prior)
    delta_accdep = target_accdep - existing_accdep
    if delta_cost == 0 and delta_accdep == 0:
        return
    lines = []
    if delta_cost:
        lines.append((cost_acct, delta_cost if delta_cost > 0 else Decimal(0),
                      -delta_cost if delta_cost < 0 else Decimal(0), None))
    if delta_accdep:
        lines.append((accdep, -delta_accdep if delta_accdep < 0 else Decimal(0),
                      delta_accdep if delta_accdep > 0 else Decimal(0), None))
    # balancing figure to capital fund (net book value brought in)
    net = delta_cost - delta_accdep
    if net:
        lines.append((capital, -net if net < 0 else Decimal(0),
                      net if net > 0 else Decimal(0), None))
    _entry(d0, "Fixed-asset opening balances (register)", "asset_opening", None, lines)


@db_tx.atomic
def post_depreciation_run(run):
    """Book a monthly depreciation run: Dr depreciation expense (by fund) /
    Cr accumulated depreciation. Idempotent — re-posting replaces the prior
    entry. Refuses a run whose period is closed."""
    _replace_entries("asset_depr", run.id)
    dep_exp = _acct("DEPRECIATION_EXPENSE"); accdep = _acct("ACCUM_DEPRECIATION")
    if not (dep_exp and accdep):
        return
    lines = []
    for line in run.lines.select_related("department").all():
        if not line.amount:
            continue
        lines.append((dep_exp, line.amount, Decimal(0), line.department))
        lines.append((accdep, Decimal(0), line.amount, line.department))
    if not lines:
        return
    entry = _entry(run.run_date, f"Depreciation {run.year}-{run.month:02d}",
                   "asset_depr", run.id, lines)
    return entry


@db_tx.atomic
def post_disposal(asset):
    """Book an asset disposal in the general ledger. The cash proceeds are
    already recorded as a fund receipt (an excluded-from-income Transaction, so
    fund balances stay correct); this journal RECLASSIFIES that receipt: it
    removes the asset's cost and accumulated depreciation from the control
    accounts and recognises the balancing gain/(loss). Idempotent per asset.

        Dr  <proceeds income account>   proceeds     (reverses the receipt's income leg)
        Dr  Accumulated depreciation    accdep@disposal
            Cr  Fixed assets             cost
            Cr  Gain on disposal      OR Dr Loss on disposal   (balancing)

    Net effect: cash stays (from the receipt), the proceeds income leg nets to
    zero, the asset leaves the control accounts, and only the true gain/(loss)
    reaches the income/expense line.
    """
    _replace_entries("asset_disposal", asset.pk)
    if not (asset.disposed and asset.disposed_on):
        return None
    cost_acct = _acct("FIXED_ASSETS"); accdep_acct = _acct("ACCUM_DEPRECIATION")
    gain_acct = _acct("ASSET_DISPOSAL_GAIN"); loss_acct = _acct("ASSET_DISPOSAL_LOSS")
    if not (cost_acct and accdep_acct):
        raise UnbalancedEntryError("Missing asset control account for disposal.")
    cost = Decimal(asset.cost or 0)
    accdep = Decimal(asset.accumulated_depreciation(asset.disposed_on) or 0)
    fund = asset.disposal_fund
    # Ledger proceeds mirror the receipt: only counted when a fund was nominated
    # (that is exactly when the proceeds Transaction was created).
    proceeds = Decimal(asset.disposal_proceeds or 0) if fund else Decimal(0)
    nbv = cost - accdep
    gain = proceeds - nbv
    own = asset.department
    lines = []
    if proceeds:
        # the account the receipt credited (mirror post_transaction)
        if _is_trust(fund):
            rcv = _acct("TRUST_PAYABLE")
        else:
            rcv = _acct(_income_key_for(fund)) if fund else _acct("INC_OTHER")
        if rcv:
            lines.append((rcv, proceeds, Decimal(0), fund))
    if accdep:
        lines.append((accdep_acct, accdep, Decimal(0), own))
    lines.append((cost_acct, Decimal(0), cost, own))
    if gain > 0 and gain_acct:
        lines.append((gain_acct, Decimal(0), gain, fund or own))
    elif gain < 0 and loss_acct:
        lines.append((loss_acct, -gain, Decimal(0), fund or own))
    return _entry(asset.disposed_on, f"Disposal: {asset.name}"[:200],
                  "asset_disposal", asset.pk, lines)


@db_tx.atomic
def post_asset_transfer(tr):
    """Move an asset's carrying value between funds.

    Changing the fund that owns an asset moves value from one fund's net assets
    to another's; nothing enters or leaves the church, so this is a pure
    reallocation of equity at the asset's net book value on the transfer date:

        Dr  <net assets, from fund>   net book value
            Cr  <net assets, to fund>  net book value

    Because both legs are equity and they are equal, the fixed-asset control
    accounts are untouched and the register↔ledger reconciliation is unaffected.
    Only an APPROVED transfer that actually changes fund posts. Idempotent.
    """
    _replace_entries("asset_transfer", tr.pk)
    if tr.status != tr.Status.APPROVED or not tr.changes_fund:
        return None
    # One side may have no fund: an asset with no owning fund still carries its
    # value in the general capital fund, so moving it into (or out of) a fund is
    # a real reallocation. Both legs are equity, so it stays balanced either way.
    if not (tr.from_fund_id or tr.to_fund_id):
        return None
    if tr.asset.disposed and tr.asset.disposed_on == tr.date:
        # An approved move happened before this same-day disposal. Rebuild
        # needs the carrying amount immediately before derecognition.
        amount = tr.asset.cost - tr.asset.accumulated_depreciation(tr.date)
    else:
        amount = Decimal(tr.asset.net_book_value(tr.date) or 0)
    if not amount:
        return None

    def _equity(fund):
        return _acct("DESIGNATED_FUNDS" if _is_trust(fund) else "CAPITAL_FUND") \
            or _acct("ACCUM_FUNDS")

    src, dst = _equity(tr.from_fund), _equity(tr.to_fund)
    if not (src and dst):
        raise UnbalancedEntryError("Missing equity account for asset transfer.")
    return _entry(tr.date, f"Asset transfer: {tr.asset.name}"[:200],
                  "asset_transfer", tr.pk,
                  [(src, amount, Decimal(0), tr.from_fund),
                   (dst, Decimal(0), amount, tr.to_fund)])


@db_tx.atomic
def post_acquisition(acq):
    """Book an asset acquisition.

    Only a DONATION posts a journal of its own, because it is the only source
    that brings value in without cash moving. A donated asset is not income —
    it is an increase in the church's net assets, so the credit goes to fund
    equity (EAM §9.4):

        Dr  Fixed assets                          fair value
            Cr  Designated / restricted funds     fair value   (restricted fund)
            Cr  Capital (asset) fund              fair value   (otherwise)

    Restricted follows the system's existing rule — trust money is restricted,
    local funds are not — and the fund is carried on the line either way, so the
    donation stays attributable to it.

    A purchase or self-construction is paid through an Expense, which already
    posts the cash side (to Fixed assets once linked to the asset, or to CWIP
    while unlinked) — posting again here would double-count it. Opening balances
    are brought on by the asset opening entry. Idempotent per acquisition.
    """
    _replace_entries("asset_acq", acq.pk)
    if not acq.posts_own_journal:
        return None
    amount = Decimal(acq.amount or 0)
    if not amount:
        return None
    cost_acct = _acct("FIXED_ASSETS")
    fund = acq.fund or acq.asset.department
    equity_key = "DESIGNATED_FUNDS" if _is_trust(fund) else "CAPITAL_FUND"
    equity = _acct(equity_key) or _acct("ACCUM_FUNDS")
    if not (cost_acct and equity):
        raise UnbalancedEntryError("Missing asset or equity account for donation.")
    who = acq.donor_name or acq.asset.name
    return _entry(acq.date, f"Donated asset: {who}"[:200], "asset_acq", acq.pk,
                  [(cost_acct, amount, Decimal(0), fund),
                   (equity, Decimal(0), amount, fund)])


@db_tx.atomic
def rebuild():
    """Regenerate open periods. Preserve manual entries and all locked vouchers."""
    from .rebuild_scope import RebuildScope
    from giving.models import Transaction
    from cashbook.models import Expense, FundTransfer, ExpenseRefund
    ensure_chart()
    # A rebuild replaces postings just as a correction does. Keep manual
    # adjustments and retain each superseded voucher when archiving is on.
    scope = RebuildScope()
    _replace_entries(None, entries=scope.replaceable())
    rebuild_opening = scope.opening_is_open(_asset_opening_date())
    if rebuild_opening:
        post_opening()
    credits = Transaction.objects.filter(direction=Transaction.Direction.CREDIT, confirmed=True)
    for t in scope.sources(credits, "transaction"):
        post_transaction(t)
    vouchers = Expense.objects.filter(status__in=[Expense.Status.APPROVED, Expense.Status.PAID])
    for e in scope.sources(vouchers, "expense"):
        post_expense(e)
    for r in scope.sources(ExpenseRefund.objects.select_related("expense"), "refund"):
        post_refund(r)
    for tr in scope.sources(FundTransfer.objects.all(), "transfer"):
        post_transfer(tr)
    from assets.models import Acquisition, AssetTransfer
    # Donated assets bring value in without cash; post them before the opening so
    # its delta nets them (exactly as it nets capital expenses).
    for acq in scope.sources(Acquisition.objects.select_related("asset", "fund"), "asset_acq"):
        post_acquisition(acq)
    # Inter-fund asset moves are equity-only, so they neither disturb the control
    # accounts nor the reconciliation.
    transfers = (AssetTransfer.objects.filter(status=AssetTransfer.Status.APPROVED)
                 .select_related("asset", "from_fund", "to_fund"))
    for tr in scope.sources(transfers, "asset_transfer"):
        post_asset_transfer(tr)
    from assets.models import FixedAsset, DepreciationRun
    # Disposals remove assets that were live at the opening date at their disposal
    # date, so the register (temporal) and ledger agree before and after disposal.
    disposals = FixedAsset.objects.filter(disposed=True, disposed_on__isnull=False)
    for a in scope.sources(disposals, "asset_disposal", "disposed_on"):
        post_disposal(a)
    runs = DepreciationRun.objects.select_for_update().exclude(status=DepreciationRun.Status.DRAFT)
    for run in scope.sources(runs, "asset_depr", "run_date"):
        # Deleting the prior journal cleared the run's SET_NULL reference.
        # Link the replacement without changing the approval or posting time.
        entry = post_depreciation_run(run)
        if run.total_charge and entry is None:
            raise UnbalancedEntryError(f"Missing journal for depreciation run #{run.pk}")
        if entry is not None:
            run.journal = entry
            run.save(update_fields=["journal"])
    # The opening cost target already excludes assets disposed of on day
    # one. Include their credits in the comparison or their cost disappears
    # twice. Depreciation uses the preceding day on both sides instead.
    if rebuild_opening:
        post_asset_opening()
    return JournalEntry.objects.count()


def _lines_through(end):
    """The inclusive book date is shared by both sides of a reconciliation."""
    qs = JournalLine.objects.all()
    return qs.filter(entry__date__lte=end) if end else qs


def fund_balance_from_ledger(dept, end=None):
    """The fund's balance computed purely from the general ledger, on the same
    basis as the fund reports (so the two tie out exactly — the proof the ledger
    is a complete, authoritative system of record).

    Trust fund: net of its trust-funds-payable lines (collected less remitted).
    Local fund: its net claim on cash (opening + receipts − all payments) plus the
    equity effect of any inter-fund transfers.
    """
    from django.db.models import Sum
    if _is_trust(dept):
        agg = (_lines_through(end).filter(department=dept, account__system_key="TRUST_PAYABLE")
               .aggregate(d=Sum("debit"), c=Sum("credit")))
        return _stored_cents(agg["c"]) - _stored_cents(agg["d"])
    cash = (_lines_through(end).filter(department=dept, account__system_key="CASH")
            .aggregate(d=Sum("debit"), c=Sum("credit")))
    cash_net = _stored_cents(cash["d"]) - _stored_cents(cash["c"])
    tr = (_lines_through(end).filter(department=dept, account__system_key="ACCUM_FUNDS",
                                     entry__source_type="transfer")
          .aggregate(d=Sum("debit"), c=Sum("credit")))
    transfer_net = _stored_cents(tr["c"]) - _stored_cents(tr["d"])
    return cash_net + transfer_net


def fund_balances_from_ledger_bulk(dept_ids, end=None):
    """Same computation as fund_balance_from_ledger(), for many departments at
    once. Used by the Health Check / reconciliation report, which need every
    fund's ledger balance together — calling the single-department version in
    a loop turned that into 2 queries per fund (roughly 100+ for a real
    church's fund list) plus one implicit transaction each; this does the
    same computation with a small, constant number of grouped-aggregate
    queries. Returns {department_id: balance}. Never used for posting, only
    for read-only comparison/reporting, so there is no accounting-integrity
    risk in the different code path."""
    from django.db.models import Sum
    from departments.models import Department
    dept_ids = list(dept_ids)
    if not dept_ids:
        return {}
    trust_ids = set(Department.objects.filter(
        id__in=dept_ids, fund_type=Department.FundType.TRUST).values_list("id", flat=True))
    local_ids = [d for d in dept_ids if d not in trust_ids]

    out = {did: Decimal(0) for did in dept_ids}
    if trust_ids:
        rows = (_lines_through(end).filter(department_id__in=trust_ids,
                    account__system_key="TRUST_PAYABLE")
                .values("department_id").annotate(d=Sum("debit"), c=Sum("credit")))
        for r in rows:
            out[r["department_id"]] = _stored_cents(r["c"]) - _stored_cents(r["d"])
    if local_ids:
        cash_rows = (_lines_through(end).filter(department_id__in=local_ids,
                        account__system_key="CASH")
                     .values("department_id").annotate(d=Sum("debit"), c=Sum("credit")))
        cash_map = {r["department_id"]: _stored_cents(r["d"]) - _stored_cents(r["c"])
                    for r in cash_rows}
        tr_rows = (_lines_through(end).filter(department_id__in=local_ids,
                        account__system_key="ACCUM_FUNDS", entry__source_type="transfer")
                   .values("department_id").annotate(d=Sum("debit"), c=Sum("credit")))
        tr_map = {r["department_id"]: _stored_cents(r["c"]) - _stored_cents(r["d"])
                  for r in tr_rows}
        for did in local_ids:
            out[did] = cash_map.get(did, Decimal(0)) + tr_map.get(did, Decimal(0))
    return out


def accounting_equation(end=None):
    """Entity-level Assets = Liabilities + Equity (+ retained income − expense)."""
    from django.db.models import Sum
    def _net(types, credit_normal):
        agg = (_lines_through(end).filter(account__type__in=types)
               .aggregate(d=Sum("debit"), c=Sum("credit")))
        d, c = _stored_cents(agg["d"]), _stored_cents(agg["c"])
        return (c - d) if credit_normal else (d - c)
    assets = _net(["ASSET"], False)
    liabilities = _net(["LIABILITY"], True)
    equity = _net(["EQUITY"], True)
    income = _net(["INCOME"], True)
    expense = _net(["EXPENSE"], False)
    funds = equity + income - expense          # equity incl. undistributed surplus
    return {"assets": assets, "liabilities": liabilities, "equity": equity,
            "income": income, "expense": expense, "funds": funds,
            "net": assets - liabilities,
            "balanced": assets == liabilities + funds}


# ---- Reporting helpers ----------------------------------------------------
def trial_balance(start=None, end=None):
    """Return (rows, totals). Each row: account, debit, credit (net per account)."""
    from django.db.models import Sum, Q
    f = Q()
    if start:
        f &= Q(entry__date__gte=start)
    if end:
        f &= Q(entry__date__lte=end)
    agg = {r["account"]: r for r in JournalLine.objects.filter(f).values("account")
           .annotate(d=Sum("debit"), c=Sum("credit"))}
    rows, td, tc = [], Decimal(0), Decimal(0)
    for acct in Account.objects.order_by("code"):
        a = agg.get(acct.id)
        if not a:
            continue
        net = _stored_cents(a["d"]) - _stored_cents(a["c"])
        debit = net if net > 0 else Decimal(0)
        credit = -net if net < 0 else Decimal(0)
        if debit == 0 and credit == 0:
            continue
        rows.append({"account": acct, "debit": debit, "credit": credit})
        td += debit; tc += credit
    return rows, {"debit": td, "credit": tc}


def ledger_for(account, start=None, end=None):
    """Account activity in the selected period, including brought-forward balance."""
    from django.db.models import Q, Sum, Count
    f = Q(account=account)
    rows, bal = [], Decimal(0)
    sign = 1 if account.is_debit_normal else -1
    if start:
        # The date filter limits displayed activity, not the running balance.
        prior = JournalLine.objects.filter(f, entry__date__lt=start).aggregate(
            d=Sum("debit"), c=Sum("credit"), n=Count("id"))
        bal = sign * (_stored_cents(prior["d"]) - _stored_cents(prior["c"]))
        if prior["n"]:
            rows.append({"date": start, "memo": "Opening balance brought forward",
                         "number": None, "debit": Decimal(0), "credit": Decimal(0),
                         "balance": bal})
        f &= Q(entry__date__gte=start)
    if end:
        f &= Q(entry__date__lte=end)
    lines = (JournalLine.objects.filter(f).select_related("entry")
             .order_by("entry__date", "entry__id", "id"))
    for ln in lines:
        bal += sign * (ln.debit - ln.credit)
        rows.append({"date": ln.entry.date, "memo": ln.entry.memo,
                     "number": ln.entry.number,
                     "debit": ln.debit, "credit": ln.credit, "balance": bal})
    return rows


def fund_variance_detail(dept, end=None):
    """Explain why a fund's engine balance differs from its ledger balance.

    The engine balance is computed from current source records (transactions,
    expenses) as they are *now*; the ledger balance is what was actually posted.
    A difference usually means a record was changed after it was posted — most
    often re-allocated to a different fund, edited, reversed, or excluded — and
    the ledger wasn't rebuilt. This walks both sides and flags the specific
    records whose engine contribution to THIS fund doesn't match what the ledger
    holds for it. Returns a list of issue dicts; the signed amounts sum to the
    fund's variance (engine − ledger) so the drill-down can show what's explained.
    """
    from giving.models import Transaction
    from cashbook.models import Expense

    issues = []
    sources = Transaction.objects.all()
    expenses = Expense.objects.all()
    if end:
        sources = sources.filter(date__lte=end)
        expenses = expenses.filter(date__lte=end)

    # ---- transactions: compare engine contribution vs ledger posting ----
    # What the ledger currently holds per transaction, for THIS fund.
    ledger_txn = {}
    if _is_trust(dept):
        rows = (_lines_through(end).filter(department=dept,
                entry__source_type="transaction",
                account__system_key="TRUST_PAYABLE")
                .values("entry__source_id", "debit", "credit"))
        for r in rows:
            sid = r["entry__source_id"]
            ledger_txn[sid] = ledger_txn.get(sid, Decimal(0)) \
                + (r["credit"] or Decimal(0)) - (r["debit"] or Decimal(0))
    else:
        rows = (_lines_through(end).filter(department=dept,
                entry__source_type="transaction", account__system_key="CASH")
                .values("entry__source_id", "debit", "credit"))
        for r in rows:
            sid = r["entry__source_id"]
            ledger_txn[sid] = ledger_txn.get(sid, Decimal(0)) \
                + (r["debit"] or Decimal(0)) - (r["credit"] or Decimal(0))

    # every transaction currently allocated to this fund (engine's view)
    seen = set()
    for t in sources.filter(department=dept, direction=Transaction.Direction.CREDIT):
        seen.add(t.pk)
        excluded = t.excluded_from_income and not _is_loan_receipt(t)
        engine_amt = (Decimal(0) if (t.is_reversal or t.is_reversed
                                     or excluded or not t.confirmed)
                      else t.amount)
        ledger_amt = ledger_txn.get(t.pk, Decimal(0))
        if engine_amt != ledger_amt:
            issues.append({
                "kind": "transaction", "id": t.pk, "date": t.date,
                "desc": (t.payer_name or (t.member.name if t.member_id else "")
                         or t.reference or "transaction"),
                "amount": engine_amt - ledger_amt,
                "reason": _txn_reason(t, engine_amt, ledger_amt),
                "ref": t.mpesa_ref or t.core_ref or t.reference or "",
                "url": f"/transactions/{t.pk}/edit/"})

    # transactions the LEDGER still has under this fund but the engine no longer
    # does (re-allocated away, deleted, or now excluded)
    for src_id, ledger_amt in ledger_txn.items():
        if src_id in seen or ledger_amt == 0:
            continue
        t = sources.filter(pk=src_id).first()
        if t and t.department_id == dept.id:
            continue
        moved_to = (t.department.name if t and t.department_id else "—") if t else "(deleted)"
        issues.append({
            "kind": "transaction", "id": src_id,
            "date": t.date if t else None,
            "desc": (t.payer_name if t else "removed transaction") or "transaction",
            "amount": Decimal(0) - ledger_amt,
            "reason": f"Ledger still credits this fund but the contribution is now under "
                      f"{moved_to} — rebuild the ledger to re-post it",
            "ref": (t.mpesa_ref or t.core_ref if t else "") or "",
            "url": f"/transactions/{src_id}/edit/" if t else ""})

    # ---- expenses: engine vs ledger ----
    ledger_exp = {}
    erows = (_lines_through(end).filter(department=dept,
             entry__source_type="expense", account__system_key="CASH")
             .values("entry__source_id", "debit", "credit"))
    for r in erows:
        sid = r["entry__source_id"]
        ledger_exp[sid] = ledger_exp.get(sid, Decimal(0)) \
            + (r["credit"] or Decimal(0)) - (r["debit"] or Decimal(0))
    seen_e = set()
    for x in expenses.filter(department=dept):
        seen_e.add(x.pk)
        engine_amt = (x.amount if x.status in (Expense.Status.APPROVED,
                                               Expense.Status.PAID) else Decimal(0))
        ledger_amt = ledger_exp.get(x.pk, Decimal(0))
        if engine_amt != ledger_amt:
            issues.append({
                "kind": "expense", "id": x.pk, "date": x.date,
                "desc": x.description, "amount": ledger_amt - engine_amt,
                "reason": ("Not posted to the ledger" if ledger_amt == 0
                           else "Ledger amount differs from the current expense"),
                "ref": x.voucher_no or "", "url": "/expenses/"})

    issues.sort(key=lambda i: (i["date"] or dt.date.min), reverse=True)
    return issues


def _txn_reason(t, engine_amt, ledger_amt):
    if ledger_amt == 0 and engine_amt != 0:
        return "Counted by the fund but not posted to the ledger (rebuild needed)"
    if engine_amt == 0 and ledger_amt != 0:
        if t.excluded_from_income:
            return "Now excluded from income but still in the ledger"
        if t.is_reversed:
            return "Reversed but still in the ledger"
        if not t.confirmed:
            return "Not yet confirmed but already in the ledger"
        return "In the ledger but no longer counted by the fund"
    return "Amount in the ledger differs from the current transaction"
