"""Turn parsed statement rows into Transactions, with dedup and review queueing.

Runs synchronously (fine for the typical weekly/monthly statement). For very
large files this is the function a Celery task would call.
"""
import datetime as dt
import re
from decimal import Decimal

from django.db import transaction as db_tx
from django.db.models import Q
from django.utils import timezone

from core.perfcache import clear_lookups, lookup_scope
from core.utils import sabbath_week_of
from departments.models import Department
from giving.models import Transaction, SplitFund, UnconfiguredSplitError
from giving.services.allocation import allocate
from members.services.matching import match_or_create_member
from statements.models import StatementImport
from statements.services.periods import require_open_periods
from statements.services.parser import read_rows


def _bank_narration_key(text: str) -> str:
    """Identity of the bank's own narration line, ignoring treasurer notes.

    Debit-queue actions (already-accounted, multi-fund split, remittance settle)
    and the STK giver form append ``\\n[...]`` notes onto ``Transaction.raw_narration``.
    Identifier-less re-import must still recognise the bank line underneath, so
    we compare only the first line and collapse whitespace the same way the
    bank register's SYN fingerprint does.
    """
    first = (text or "").split("\n", 1)[0]
    return re.sub(r"\s+", " ", first).strip().upper()


def _identifierless_already(*, date, amount, direction, raw_narration) -> bool:
    """True when an identifier-less bank line is already on the ledger.

    Date + amount + direction narrows to a handful of candidates; narration is
    then matched on the bank's first line so appended treasurer notes do not
    defeat re-import dedup.
    """
    narr_key = _bank_narration_key(raw_narration)
    if not narr_key:
        return False
    candidates = Transaction.objects.filter(
        channel=Transaction.Channel.BANK,
        date=date,
        amount=amount,
        direction=direction,
    ).only("raw_narration")
    return any(_bank_narration_key(t.raw_narration) == narr_key for t in candidates)


def _pin_campaign_dev_group(dev_group, campaign, campaign_group):
    """When a campaign sheet names a group, match an existing DevelopmentGroup.

    Never creates groups. Used after campaign_allocate so Development campaigns
    tag ``Transaction.dev_group`` instead of spawning child Department funds.
    """
    if dev_group is not None or not campaign_group:
        return dev_group
    from departments.services.matching import match_existing_dev_group
    return match_existing_dev_group(campaign_group) or dev_group


def _is_receiptable_fund(dept):
    """True for funds we normally turn into envelope receipts: any Trust fund and
    the Local Church Budget (LCB) family.

    Delegates to `departments.models.receiptable_fund_ids()` — the single
    definition of "Trust + LCB", shared with the transaction list's pending-receipt
    view. This used to match LCB by NAME alone, which meant a church that had
    carefully configured its LCB funds in Settings found that setting ignored
    here, and two screens could disagree about which funds counted.
    """
    if dept is None:
        return False
    from departments.models import receiptable_fund_ids
    return dept.id in receiptable_fund_ids()


def _development_fund():
    """The local Development fund that dev-group giving flows into.

    Matched case-insensitively (legacy data has "DEVELOPMENT", fixtures may have
    "Development") and by category as a fallback — a strict get_or_create on the
    mixed-case name used to attempt a duplicate create, which collided on the
    slugified slug ('development') and made every dev-group row in a statement
    fail with an IntegrityError."""
    dept = (Department.objects.filter(name__iexact="development",
                                      parent__isnull=True).first()
            or Department.objects.filter(name__iexact="development").first()
            or Department.objects.filter(category=Department.Category.DEVELOPMENT,
                                         parent__isnull=True, active=True).first())
    if dept:
        return dept
    return Department.objects.create(
        name="DEVELOPMENT", fund_type=Department.FundType.LOCAL,
        category=Department.Category.DEVELOPMENT)


def _resolve(resolver):
    """Map an allocate() resolver to (Department, DevelopmentGroup|None).

    Never creates DevelopmentGroup rows — unknown numbers leave the gift on
    the parent Development fund (unassigned) for a treasurer to tag.
    """
    if isinstance(resolver, Department):
        return resolver, None
    if isinstance(resolver, str) and resolver.startswith("DEV_GROUP_"):
        from departments.services.matching import match_existing_dev_group
        tail = resolver.rsplit("_", 1)[-1]
        dept = _development_fund()
        if tail.isdigit():
            grp = match_existing_dev_group(int(tail))
            return dept, grp  # None when the group is not set up yet
        return dept, None  # DEV_GROUP_NA: development, group unknown
    return None, None


def verify_running_balance(rows):
    """Use the statement's own running-balance column as a checksum.

    Two independent checks over the rows in file order:

    1. Chain: for each consecutive pair, balance[n] must equal
       balance[n-1] + credit[n] - debit[n]. A break means a row's amount is
       mis-keyed, a row is out of order, or a row is missing/duplicated between
       those two points.
    2. Net: (last balance - first balance) must equal the sum of all credits
       minus debits across every row. This catches a missing or duplicated row
       even when the per-row chain happens to re-align.

    Returns (status, detail) where status is "OK", "BROKEN", or "NO_BALANCE".
    Tolerates a 1-cent rounding wobble. Pure arithmetic on the parsed rows — it
    does not touch the database, so it validates the FILE, independent of which
    rows were imported, deduped or queued."""
    from decimal import Decimal
    TOL = Decimal("0.01")
    have = [r for r in rows if r.get("balance") is not None]
    if len(have) < 2:
        return "NO_BALANCE", ("The statement has no running-balance column to "
                              "verify against (or too few rows).")
    issues = []
    # 1) chain
    prev = None
    for i, r in enumerate(rows):
        bal = r.get("balance")
        if bal is None:
            continue
        move = (r.get("credit") or Decimal(0)) - (r.get("debit") or Decimal(0))
        if prev is not None:
            expected = prev + move
            if abs(expected - bal) > TOL:
                issues.append(
                    f"Row {i+1} ({r.get('core_ref') or r.get('date')}): balance "
                    f"{bal} but expected {expected} "
                    f"(previous {prev} {'+' if move >= 0 else '-'} {abs(move)}). "
                    f"Off by {bal - expected}.")
                if len(issues) >= 10:
                    issues.append("… more breaks below this point.")
                    break
        prev = bal
    # 2) net movement across the whole file. The first row's balance is the
    # balance AFTER its own movement, so the true opening is that balance minus
    # the first row's credit/debit. Compare (last - opening) to all movements.
    first_move = ((have[0].get("credit") or Decimal(0))
                  - (have[0].get("debit") or Decimal(0)))
    opening = have[0]["balance"] - first_move
    last = have[-1]["balance"]
    net = sum(((r.get("credit") or Decimal(0)) - (r.get("debit") or Decimal(0))
               for r in rows), Decimal(0))
    swing = last - opening
    if abs(swing - net) > TOL:
        issues.append(
            f"Whole-file check: the balance moved {swing} from opening ({opening}) "
            f"to the last row ({last}), but the credits and debits sum to {net} — "
            f"a difference of {swing - net}. This usually means a row is missing "
            f"or duplicated.")
    if issues:
        return "BROKEN", "\n".join(issues)
    return "OK", (f"Verified: every row's running balance is consistent and the "
                  f"file's net movement ({swing}) matches its credits less debits "
                  f"across {len(have)} rows.")


def _row_bank_refs(row):
    """Every bank-issued handle a parsed statement row carries.

    A Cooperative Bank reversal of its own mistake re-uses the *same*
    reference the credit carried — sometimes the Channel REF / M-Pesa
    receipt, sometimes only the Core Ref. Matching on ``mpesa_ref`` alone
    left Core-Ref-only pairs unrecognised, so both halves posted and income
    was overstated by the bank's mistake. Placeholder channel values
    (STKPUSH, …) are already normalised away by the parser.
    """
    refs = set()
    for key in ("mpesa_ref", "core_ref", "receipt"):
        v = (row.get(key) or "").strip().upper()
        if v:
            refs.add(v)
    return refs


def _row_amt(r):
    return (r.get("credit") or Decimal(0)) - (r.get("debit") or Decimal(0))


def reversal_link(a, b):
    """How strongly two parsed rows look like one entry and its reversal.

    Returns "ref" when they share a bank reference, "keyword" when only a
    narration says so, or None when they are not a reversal pair at all.
    Opposite direction, equal amount and at most a week apart are required
    either way.
    """
    from statements.services.register import looks_like_reversal

    amt = _row_amt(a)
    if not amt or amt != -_row_amt(b):
        return None
    if a.get("date") and b.get("date") and abs((a["date"] - b["date"]).days) > 7:
        return None
    a_refs = _row_bank_refs(a)
    if a_refs and (a_refs & _row_bank_refs(b)):
        return "ref"
    if (looks_like_reversal(a.get("raw_narration"))
            or looks_like_reversal(b.get("raw_narration"))):
        return "keyword"
    return None


def _pick_keyword_partner(k_row, candidates):
    """The one row a keyword-only reversal can safely be paired with, or None.

    A narration that says "REVERSAL" but quotes no reference the church has on
    file names an amount and nothing else. With several gifts of that amount in
    the week (a statement can hold dozens of 500s), pairing it with whichever
    came first or last would mark a real member's gift as the bank's mistake.
    So a keyword pairs only when exactly one row fits; if several do, a row that
    also says so is preferred when it alone does; otherwise nothing is paired
    and the line goes to review like any other.
    """
    from statements.services.register import looks_like_reversal

    if len(candidates) == 1:
        return candidates[0]
    saying = [c for c in candidates if looks_like_reversal(c[1].get("raw_narration"))]
    if len(saying) == 1:
        return saying[0]
    return None


_POSTING_NO_RE = re.compile(r"^\d+:")
_POSTING_CODE_RE = re.compile(r"~\s*(?:DEBT|ENOV)\d*\s*$")


def _narration_shape(text):
    """A narration with what differs between an entry and its reversal taken
    out: the leading posting number ("774310:") and the trailing entry code
    ("~ENOV3" credit, "~DEBT3" debit)."""
    t = re.sub(r"\s+", " ", (text or "").strip().upper())
    return _POSTING_CODE_RE.sub("", _POSTING_NO_RE.sub("", t)).strip()


def _ref_pair_rank(rows, i, j):
    """Sort key for two rows that share a reference: lower is the likelier
    reversal pair. Most references in common first; then the same narration
    once the posting number and entry code are set aside (a bank re-post is
    undone by a debit worded like it, not by the member's own C2B line); then
    the nearest in date, then in the file."""
    a, b = rows[i], rows[j]
    shared = len(_row_bank_refs(a) & _row_bank_refs(b))
    same_shape = _narration_shape(a.get("raw_narration")) == \
        _narration_shape(b.get("raw_narration"))
    days = (abs((a["date"] - b["date"]).days)
            if a.get("date") and b.get("date") else 0)
    return (-shared, not same_shape, days, abs(i - j))


def _reversal_row_pair_list(rows):
    """(i, j) index pairs of rows that form a reversal pair — the bank's own
    error, undone. The register's `_reversal_pairs` asks this same function.

    Two passes. First, rows that share a bank reference (Channel REF, Core Ref
    or receipt): the bank telling us precisely which entry it is undoing.
    Then rows whose narration says it is a reversal but quotes nothing we can
    match: those pair only when the match is unambiguous (see
    `_pick_keyword_partner`).

    A keyword OR a shared reference is required. A church that receives a 5,000
    gift on Monday and pays a 5,000 supplier on Tuesday has two perfectly real
    movements, and silently erasing both because they cancel out would be far
    worse than leaving a genuine reversal unrecognised.
    """
    from statements.services.register import looks_like_reversal

    buckets = {}
    for i, r in enumerate(rows):
        amt = _row_amt(r)
        if amt:
            buckets.setdefault(abs(amt), []).append(i)

    pairs, used = [], set()
    # pass 1: a shared bank reference. One receipt can sit on several lines —
    # the member's own C2B credit, a bank re-post of it, and the debit taking
    # the re-post back — so every candidate pair is weighed and the closest
    # taken first (see `_ref_pair_rank`), rather than whichever came first.
    linked = []
    # Equal-value gifts are common. Only an opposite movement carrying a
    # shared reference can pass this first test. Keep original indices for
    # the ranking, even when a pair shares several identifiers.
    by_ref = {}
    for j, row in enumerate(rows):
        amount = _row_amt(row)
        if not amount:
            continue
        refs = _row_bank_refs(row)
        candidates = set()
        for ref in refs:
            candidates.update(by_ref.get((-amount, ref), ()))
            by_ref.setdefault((amount, ref), []).append(j)
        for i in candidates:
            if reversal_link(rows[i], row) == "ref":
                linked.append((_ref_pair_rank(rows, i, j), i, j))
    for _rank, i, j in sorted(linked):
        if i in used or j in used:
            continue
        pairs.append((i, j))
        used.update((i, j))
    # pass 2: a narration that says so, only when unambiguous
    for idxs in buckets.values():
        for k in idxs:
            if k in used or not looks_like_reversal(rows[k].get("raw_narration")):
                continue
            cands = [(j, rows[j]) for j in idxs
                     if j != k and j not in used
                     and reversal_link(rows[k], rows[j]) is not None]
            hit = _pick_keyword_partner(rows[k], cands)
            if hit is not None:
                pairs.append((k, hit[0]))
                used.update((k, hit[0]))
    return pairs


def _reversal_row_pairs(rows):
    """Indices of parsed rows that are either half of a reversal pair."""
    out = set()
    for i, j in _reversal_row_pair_list(rows):
        out.update((i, j))
    return out


def pick_reversal_counterpart(incoming, earlier_rows):
    """Index into ``earlier_rows`` of the entry ``incoming`` reverses, or None.

    Used where one new line has to be matched against entries already on the
    books (the live feed, and a statement whose reversal falls in a later
    month than the entry it undoes). Same rule as `_reversal_row_pair_list`:
    a shared reference wins, the first one listed (callers list most recent
    first); a keyword-only match counts only when it is unambiguous.
    """
    keyword = []
    for idx, row in enumerate(earlier_rows):
        link = reversal_link(incoming, row)
        if link == "ref":
            return idx
        if link == "keyword":
            keyword.append((idx, row))
    hit = _pick_keyword_partner(incoming, keyword)
    return hit[0] if hit is not None else None


def run_import(import_obj: StatementImport, path_or_bytes, filename, bank_account=None,
               force_sabbath=None):
    """Import a statement file. See `_run_import` for what happens to each line.

    The work runs inside three batch-scoped memos, so the small reference tables
    every line consults are read once per file rather than once per line. Each
    one sees changes made during the import (see core.perfcache.lookup_scope),
    and they open the same way whether the import runs from the upload page or
    from the background job runner, which has no request around it:
      * SiteConfig.get() — the request memo the middleware opens for a page;
      * ledger system accounts — posting.account_cache();
      * pledge codes, scheme rules, closed Sabbaths — perfcache.lookup_scope().
    """
    from core.models import siteconfig_scope
    from ledger.services.posting import account_cache
    with siteconfig_scope(), account_cache(), lookup_scope():
        return _run_import(import_obj, path_or_bytes, filename,
                           bank_account=bank_account, force_sabbath=force_sabbath)


def _run_import(import_obj, path_or_bytes, filename, bank_account=None,
                force_sabbath=None):
    import_obj.status = StatementImport.Status.PROCESSING
    import_obj.save(update_fields=["status"])

    try:
        rows = read_rows(path_or_bytes, filename)
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        import_obj.status = StatementImport.Status.FAILED
        import_obj.error_detail = str(exc)
        import_obj.save()
        return import_obj

    import_obj.total_rows = len(rows)
    import_obj.save(update_fields=["total_rows"])

    imported = dup = queued = failed = reversals_skipped = reversals_linked = 0
    row_errors = []
    unconfigured_split_ids = set()
    # core_ref is UNIQUE on Transaction, but a bank can share one core_ref across
    # several distinct receipts in one batch (see the dedup note below). These
    # track the bare core_refs already used within THIS file so later rows in the
    # same batch get a "-S" suffix instead of colliding.
    from collections import defaultdict
    _core_refs_this_file = set()
    _core_ref_seq = defaultdict(lambda: 1)
    _line_keys_this_file = set()
    _receipts_this_file = set()
    from core.models import SiteConfig
    from statements.models import BankAccount

    # A bank entry made in ERROR and then undone is a NON-EVENT. The bank credits
    # the church by mistake and takes it back; nothing was really received.
    #
    # This was being posted as REAL: the credit became income allocated to a fund,
    # and the reversing debit was posted separately — so a church's books showed a
    # gift it never received, and its income was overstated by the amount of the
    # bank's own mistake.
    #
    # Transaction has carried `is_reversed` / `is_reversal` all along, and every
    # report already excludes both (`TransactionQuerySet.active`,
    # `.confirmed_credits`). Nothing was setting them from a statement. Now the
    # importer pairs the rows up front and marks them, so the cash movement is
    # still recorded honestly — the money did leave and come back — while the
    # income never appears at all.
    reversal_rows = _reversal_row_pairs(rows)
    # rows of this file by amount, for the cross-statement reversal lookback
    _rows_by_amount = {}
    for _i, _r in enumerate(rows):
        if _i not in reversal_rows and _row_amt(_r):
            _rows_by_amount.setdefault(abs(_row_amt(_r)), []).append(_i)
    cfg = SiteConfig.get()
    require_confirm = cfg.require_import_confirmation
    bank_account = bank_account or import_obj.bank_account or BankAccount.get_default()
    if bank_account and import_obj.bank_account_id != getattr(bank_account, "id", None):
        import_obj.bank_account = bank_account
        import_obj.save(update_fields=["bank_account"])

    for _row_index, row in enumerate(rows):
        if _row_index in reversal_rows:
            # the bank's own mistake, undone — no money was really received or
            # paid, so nothing is posted. It IS still on the bank register, which
            # records what the bank said rather than what was true.
            reversals_skipped += 1
            continue
        core_ref = (row["core_ref"] or "").strip() or None
        receipt = (row["receipt"] or "").strip() or None

        # The register's dedup_key is the single source of truth for "is this the
        # SAME bank line?". It already handles the two ways a bank shares one
        # reference across distinct movements: a mobile-banking sweep batching
        # several payments (told apart by their unique M-Pesa receipts), and a
        # journal batching several charges under one reference (told apart by
        # amount + narration — stamp duty 250, excise 300, cheque-book 1,500 all
        # under CB0170485260413). Deduping on that key, rather than on the bare
        # core_ref, is what stops those distinct lines collapsing into one and
        # silently dropping money.
        from statements.services.register import (dedup_key, _is_mpesa_receipt,
                                                  core_ref_q)
        _up = lambda v: (v or "").strip().upper() or None
        line_key = dedup_key(row)

        if line_key in _line_keys_this_file:
            dup += 1
            continue

        # already imported in a PRIOR run? A line is the same as one already on
        # the books when it carries the same unique identifier. Check, in order:
        #   - a genuine M-Pesa receipt (globally unique) on bank_receipt;
        #   - a non-M-Pesa receipt column value on bank_receipt;
        #   - the core_ref base PLUS the signed amount — this is what tells a
        #     re-imported charge (same ref, same amount) apart from a sibling
        #     charge in the same batch (same ref, different amount).
        _amt = (row.get("credit") or Decimal(0)) - (row.get("debit") or Decimal(0))
        already = False
        rcpt_up = _up(receipt)
        mref_up = _up(row.get("mpesa_ref"))
        # A mpesa_ref is a SHARED channel-batch ref (not a per-payment id) when
        # the narration carries its OWN distinct unique receipt — that is exactly
        # the SFI40… case, where mpesa_ref repeats across the batch. In that case
        # we must not dedup on mpesa_ref. Otherwise mpesa_ref is the payment's own
        # receipt and a repeat of it (anywhere) is a duplicate.
        mref_is_shared = bool(mref_up and rcpt_up and mref_up != rcpt_up
                              and _is_mpesa_receipt(rcpt_up))
        # Every match is in the SAME direction: a bank reversing a gift can quote
        # the gift's own receipt on the reversing debit, and that debit is a new
        # line, not a repeat of the credit.
        _dir = (Transaction.Direction.DEBIT if _amt < 0
                else Transaction.Direction.CREDIT)
        rcpt_is_mpesa = _is_mpesa_receipt(rcpt_up)
        if rcpt_up:
            already = Transaction.objects.filter(
                bank_receipt=rcpt_up, direction=_dir).exists()
        if not already and rcpt_up and rcpt_is_mpesa:
            already = Transaction.objects.filter(
                mpesa_ref__iexact=rcpt_up, direction=_dir).exists()
        if not already and mref_up and not mref_is_shared:
            already = (Transaction.objects.filter(
                           bank_receipt=mref_up, direction=_dir).exists()
                       or Transaction.objects.filter(
                           mpesa_ref__iexact=mref_up, direction=_dir).exists())
        if not already and core_ref:
            # Same Core Ref (in either the statement's or the feed's spelling),
            # amount and direction. But a mobile-banking batch puts several
            # gifts under ONE Core Ref, and two of them can be the same amount
            # (three KES 200 gifts on one batch is a real case). Each still has
            # its own M-Pesa receipt, so an entry carrying a DIFFERENT receipt
            # is a sibling in the batch, not this line imported before.
            for other in Transaction.objects.filter(
                    core_ref_q(core_ref), amount=abs(_amt), direction=_dir,
            ).values_list("bank_receipt", flat=True):
                other = (other or "").strip().upper()
                if (rcpt_is_mpesa and _is_mpesa_receipt(other)
                        and other != rcpt_up):
                    continue
                already = True
                break
        # A line the bank gives NO unique handle at all — no M-Pesa receipt, no
        # channel ref, no Core Ref. Bare cheque and monthly-charge DEBITs on a
        # bank that leaves those columns blank are the common case, and with
        # nothing above to match on they re-imported on every upload, duplicating
        # the debit each time. Fall back to the same identity the bank register
        # uses for such lines — date, signed amount and (bank) narration — so a
        # true re-import collapses while two genuinely different charges (which
        # differ in amount or narration) stay distinct. Narration is matched on
        # the bank's first line only: debit-queue / STK notes appended after
        # import must not defeat the match on the next upload.
        if not already and not rcpt_up and not mref_up and not core_ref:
            already = _identifierless_already(
                date=row["date"],
                amount=abs(_amt),
                direction=(Transaction.Direction.DEBIT if _amt < 0
                           else Transaction.Direction.CREDIT),
                raw_narration=row["raw_narration"],
            )
        if already:
            dup += 1
            continue
        _line_keys_this_file.add(line_key)

        # Does this line undo an entry already on the books from an EARLIER
        # statement? A credit on 30 November reversed on 1 December lands in two
        # files, so the in-file pairing above never sees both halves. The live
        # feed has always looked back for this; the file import now asks the
        # same question the same way (`ingest._reversal_counterpart`), using the
        # bank's bare Core Ref before any storage suffix. Rows of THIS file are
        # excluded: they were already weighed by the in-file pairing.
        from statements.services.ingest import _reversal_counterpart
        reversal_of = _reversal_counterpart(
            date=row["date"], amount=abs(_amt), direction=_dir,
            mpesa_ref=mref_up, raw_narration=row["raw_narration"],
            bank_account=bank_account, core_ref=core_ref, receipt=rcpt_up,
            exclude_import=import_obj,
            pending_rows=[rows[j] for j in _rows_by_amount.get(abs(_amt), ())
                          if j != _row_index])

        # core_ref and bank_receipt are UNIQUE columns. When a batch shares one
        # core_ref across several distinct lines, only the first stores it bare;
        # the rest are suffixed ("-S1", "-S2"), the same convention _txn_keys()
        # follows so the register still reconciles to the ledger on the shared
        # reference.
        if core_ref and (
                core_ref in _core_refs_this_file
                or Transaction.objects.filter(
                    Q(core_ref=core_ref) | Q(core_ref__startswith=f"{core_ref}-S")
                ).exists()):
            base = core_ref
            core_ref = f"{base}-S{_core_ref_seq[base]}"
            _core_ref_seq[base] += 1
        elif core_ref:
            _core_refs_this_file.add(core_ref)

        # bank_receipt is also UNIQUE. A non-M-Pesa receipt column value can also
        # repeat across a batch; drop it rather than collide (the suffixed
        # core_ref and the register key still identify the line).
        if receipt and _up(receipt) in _receipts_this_file:
            receipt = None
        elif receipt and Transaction.objects.filter(bank_receipt=_up(receipt)).exists():
            receipt = None
        elif receipt:
            _receipts_this_file.add(_up(receipt))

        try:
            with db_tx.atomic():
                # Do this after duplicate detection and before any allocation,
                # including loans. A reversal also changes the earlier entry.
                require_open_periods(row["date"], reversal_of.date if reversal_of else None)
                is_credit = bool(row["credit"])
                amount = row["credit"] if is_credit else row["debit"]
                direction = (Transaction.Direction.CREDIT if is_credit
                             else Transaction.Direction.DEBIT)

                member = None
                dept = None
                dev_group = None
                split_fund = None
                campaign = None
                campaign_group = ""
                status = Transaction.Status.REVIEW
                attributed_via_code = False

                loan_hit = None
                if is_credit and reversal_of is None:
                    # Loan narrations are recognised BEFORE ordinary allocation
                    # ('LOAN DEV' is a liability, never development income) and
                    # never create a church Member — a lender is its own entity.
                    from loans.services.narration import detect_loan
                    lp = detect_loan(row["reference"])
                    if lp is not None and lp.kind == "RECEIPT":
                        if lp.fund_id:
                            from loans.services.loans import intake_bank_receipt
                            intake_bank_receipt(
                                lp, date=row["date"], amount=amount,
                                reference=row["reference"], phone=row["phone"],
                                name=row["name"], raw_narration=row["raw_narration"],
                                core_ref=core_ref, bank_receipt=receipt,
                                mpesa_ref=(row.get("mpesa_ref") or "")[:30],
                                bank_account=bank_account,
                                statement_import=import_obj)
                            imported += 1
                            continue
                        # clearly a loan but the fund is unknown: never guess —
                        # to the review queue, where "Record as loan receipt"
                        # completes it. Skip member creation for the same reason.
                        loan_hit = lp
                # Benevolent scheme money is recognised here, alongside loans, for
                # the same reason: a narration rule knows which FUND the money
                # belongs to, which ordinary allocation would have to guess at. What
                # it does NOT know is which member — and that is deliberately a
                # separate question, answered after the money is safely banked (see
                # the intake call below). Getting the fund right is what keeps the
                # ledger correct; getting the member right is what keeps the member's
                # statement correct, and the first must never wait on the second.
                ben_scheme = None
                if is_credit and loan_hit is None and reversal_of is None:
                    try:
                        from benevolent.services.allocation import detect_scheme
                        ben_scheme, _bk, _bs = detect_scheme(row["reference"])
                    except Exception:  # noqa: BLE001 — never break an import
                        ben_scheme = None

                if is_credit and loan_hit is None and reversal_of is None:
                    from members.services.matching import is_person_name
                    row_name = row["name"] or ""
                    if row_name and not is_person_name(row_name):
                        row_name = ""
                        row["name"] = ""
                    member, _ = match_or_create_member(row_name, row["phone"])
                    resolver, alloc_status = allocate(row["reference"], row["date"])
                    if isinstance(resolver, SplitFund):
                        split_fund = resolver
                        status = (Transaction.Status.AUTO if alloc_status == "AUTO"
                                  else Transaction.Status.LEARNED)
                    else:
                        dept, dev_group = _resolve(resolver)
                        status = ((Transaction.Status.AUTO if alloc_status == "AUTO"
                                   else Transaction.Status.LEARNED)
                                  if dept is not None else Transaction.Status.REVIEW)
                        # DEV_GROUP_NA means "clearly development, but which
                        # group is unknown from the reference text alone" —
                        # a configured campaign's member table (the same
                        # fallback that already resolves things like Camp
                        # Expense) may still be able to pin down the exact
                        # group from the payer's name/phone, so it gets a
                        # chance here too, instead of only when dept is None.
                        dev_group_unknown = (resolver == "DEV_GROUP_NA")
                        if dept is None or dev_group_unknown:
                            from giving.services.allocation import campaign_allocate
                            campaign, campaign_group, cdept, cstatus = campaign_allocate(
                                row["reference"], row["name"], row["phone"])
                            if cdept is not None and (dept is None or cstatus == "AUTO"):
                                dept = cdept
                                status = (Transaction.Status.AUTO if cstatus == "AUTO"
                                          else Transaction.Status.REVIEW)
                            dev_group = _pin_campaign_dev_group(
                                dev_group, campaign, campaign_group)

                    # Match codes (PG / MB / CM / DEV): credit the intended member and
                    # their development group even when someone else paid.
                    from pledges.services.attribution import apply_code_to_import
                    (member, dept, dev_group, campaign, campaign_group, status,
                     attributed_via_code) = apply_code_to_import(
                        reference=row["reference"], member=member, dept=dept,
                        dev_group=dev_group, campaign=campaign,
                        campaign_group=campaign_group, status=status,
                        Transaction=Transaction)
                    # Codes may have set campaign_group without a group FK yet.
                    dev_group = _pin_campaign_dev_group(
                        dev_group, campaign, campaign_group)

                    # detect_scheme's own "sole owner of this fund" fallback
                    # (see benevolent.services.allocation.detect_scheme) never
                    # got a real chance above — it needs the FUND, which
                    # ordinary allocation has only just now worked out. A
                    # church typing "MSAMARIA" as an ordinary fund reference
                    # (giving.AllocationRule, never a benevolent
                    # ContributionRule) got the fund right, but the money
                    # silently never reached the benevolent intake queue: no
                    # ContributionRule pattern matched, and the sole-scheme
                    # fallback was structurally unreachable with fund=None on
                    # the only attempt. Retried here, now the fund is known.
                    if ben_scheme is None and dept is not None:
                        try:
                            ben_scheme, _bk2, _bs2 = detect_scheme(
                                row["reference"], fund=dept)
                        except Exception:  # noqa: BLE001 — never break an import
                            pass
                else:
                    status = Transaction.Status.REVIEW
                    attributed_via_code = False

                if ben_scheme is not None and ben_scheme.fund_id:
                    # the fund is known with certainty, so the receipt is allocated
                    # and the ledger is right immediately. WHOSE money it is goes to
                    # the benevolent intake queue below — an unattributed receipt is
                    # still a banked receipt.
                    dept = ben_scheme.fund
                    dev_group = None
                    split_fund = None
                    status = Transaction.Status.AUTO

                split_parts = None
                unconfigured_split = False
                if split_fund is not None:
                    try:
                        split_parts = split_fund.allocation_parts(amount)
                    except UnconfiguredSplitError as exc:
                        # Nothing configured is not malformed percentages. Keep
                        # the original credit and its identity in the review
                        # queue until the split is actually configured.
                        unconfigured_split = True
                        row_errors.append(f"{core_ref or receipt}: {exc.messages[0]} "
                                          "The full credit was kept in review.")
                        split_fund = None
                        dept = dev_group = campaign = None
                        campaign_group = ""
                        status = Transaction.Status.REVIEW

                # When import confirmation is required, auto/learned allocations are
                # held unconfirmed (they don't affect balances until a treasurer
                # confirms them). Review items are unaffected — they go to the queue.
                confirmed = True
                if (require_confirm and status in (Transaction.Status.AUTO,
                                                   Transaction.Status.LEARNED)):
                    confirmed = False

                from core.models import service_sabbath_for, SiteConfig
                from core.utils import sabbath_of as _sof, sabbath_week_of as _swk
                _today = dt.date.today()
                if force_sabbath:
                    # Treasurer explicitly chose the Sabbath these entries belong
                    # to (e.g. a late import). It takes precedence and there is
                    # nothing to confirm — they have already decided.
                    svc_sab = _sof(force_sabbath)
                    sab_pending = False
                else:
                    natural_sab = _sof(row["date"])
                    svc_sab = service_sabbath_for(row["date"], as_of=_today)
                    # Held for confirmation when the gift's natural Sabbath had already
                    # passed by import day and so was rolled forward — the treasurer
                    # confirms it really belongs to the next Sabbath (or pulls it back).
                    rolled = bool(is_credit and svc_sab and natural_sab
                                  and svc_sab != natural_sab and natural_sab <= _today)
                    # Only the funds we normally receipt (Trust + LCB) need confirming,
                    # unless the setting says all. A split fund always has a trust half,
                    # so it qualifies. Items outside scope just post by date silently.
                    _scope = SiteConfig.get().sabbath_confirm_scope
                    if rolled and _scope == SiteConfig.SabbathConfirmScope.RECEIPTABLE:
                        in_scope = bool(split_fund is not None or _is_receiptable_fund(dept))
                    else:
                        in_scope = True
                    sab_pending = rolled and in_scope
                common = dict(
                    date=row["date"], sabbath_week=_swk(svc_sab),
                    service_sabbath=svc_sab, sabbath_confirm_pending=sab_pending,
                    channel=Transaction.Channel.BANK, direction=direction,
                    member=member, reference=(row["reference"] or "")[:60],
                    payer_name=(row["name"] or "")[:120],
                    payer_phone=(row["phone"] or "")[:12],
                    mpesa_ref=(row.get("mpesa_ref") or "")[:30],
                    statement_import=import_obj, allocation_status=status,
                    bank_account=bank_account, confirmed=confirmed,
                    campaign=campaign, campaign_group=(campaign_group or ""),
                    attributed_via_code=attributed_via_code,
                    # One half of the bank undoing itself across two statements:
                    # recorded (the money moved) but never income. Both halves
                    # are marked reversed, as the live feed does, so each signs
                    # by its own direction and the pair nets to nothing.
                    is_reversed=reversal_of is not None,
                    reversed_at=(timezone.now() if reversal_of is not None
                                 else None),
                    raw_narration=row["raw_narration"])

                if split_parts is not None:
                    for i, (pdept, pamt) in enumerate(split_parts):
                        Transaction.objects.create(
                            amount=pamt, department=pdept,
                            core_ref=core_ref if i == 0 else
                                     (f"{core_ref}-S{i}" if core_ref else None),
                            bank_receipt=receipt if i == 0 else None,
                            **common)
                else:
                    txn = Transaction.objects.create(
                        amount=amount, department=dept, dev_group=dev_group,
                        core_ref=core_ref, bank_receipt=receipt, **common)
                    if unconfigured_split:
                        unconfigured_split_ids.add(txn.pk)
                    if reversal_of is not None:
                        # the earlier half: saving it withdraws its journal
                        # entry through the ledger's post_save (see ingest.py)
                        reversal_of.is_reversed = True
                        reversal_of.reversed_at = timezone.now()
                        reversal_of.save(update_fields=["is_reversed",
                                                        "reversed_at"])
                        reversals_linked += 1

                    if ben_scheme is not None and txn.confirmed:
                        # The money is banked and in the ledger. NOW work out whose
                        # it is — and if that fails, it fails into a queue, not into
                        # a hole. Never allowed to break an import: a matching
                        # failure must not cost the church its bank statement.
                        try:
                            from benevolent.services.engine import intake as ben_intake
                            ben_intake(txn, scheme=ben_scheme)
                        except Exception as _e:  # noqa: BLE001
                            row_errors.append(
                                f"{core_ref or receipt}: receipted, but benevolent "
                                f"allocation failed ({type(_e).__name__}). The money is "
                                f"in the fund; attach it to a member by hand.")

                if reversal_of is not None:
                    pass   # counted in reversals_linked, not as income or review
                elif status == Transaction.Status.REVIEW:
                    queued += 1
                else:
                    imported += 1
        except Exception as exc:  # noqa: BLE001
            # The line's transaction rolled back. Anything the batch lookup
            # memo learned inside it may name rows that no longer exist.
            clear_lookups()
            failed += 1
            row_errors.append(f"{core_ref or receipt or row.get('date')}: "
                              f"{type(exc).__name__}: {str(exc)[:120]}")

    if reversals_linked:
        row_errors.insert(0, (
            f"{reversals_linked} line(s) reverse an entry from an earlier "
            f"statement. Both halves are recorded and marked reversed, so "
            f"neither counts as income."))
    if row_errors:
        import_obj.error_detail = ((import_obj.error_detail or "") +
                                   "\n".join(row_errors[:25]))[:4000]
    # checksum the file against its own running balance, so the treasurer knows
    # immediately whether every row imported once with no gaps or duplicates
    bstatus, bdetail = verify_running_balance(rows)
    import_obj.balance_check = bstatus
    import_obj.balance_detail = bdetail[:4000]
    # capture the statement's own opening/closing running balance and date span,
    # for the bank reconciliation report
    with_bal = [r for r in rows if r.get("balance") is not None]
    if with_bal:
        first = with_bal[0]
        first_move = ((first.get("credit") or Decimal(0))
                      - (first.get("debit") or Decimal(0)))
        import_obj.stmt_opening_balance = first["balance"] - first_move
        import_obj.stmt_closing_balance = with_bal[-1]["balance"]
    dated = [r["date"] for r in rows if r.get("date")]
    if dated:
        import_obj.stmt_first_date = min(dated)
        import_obj.stmt_last_date = max(dated)
    import_obj.imported = imported
    import_obj.duplicates_skipped = dup
    import_obj.queued_for_review = queued
    import_obj.failed = failed
    import_obj.reversals_skipped = reversals_skipped
    import_obj.status = StatementImport.Status.DONE
    import_obj.save()

    # Clear the cheques the bank has now shown as debited.
    #
    # `clear_for_bank_debit` / `suggest_instrument_for_debit` have existed, been
    # tested, and been wired into the debit review queue all along — but the queue
    # was permanently empty, because a bank exporting no debit column had every
    # debit row silently discarded by the parser. The machinery had nothing to act
    # on. It does now.
    #
    # A cheque NUMBER match is exact and needs no confirmation; anything less than
    # that is left for the debit queue and a person. Best-effort: a failure here
    # must never lose an import that has already posted.
    try:
        from cashbook.services.payments import auto_clear_cheques_for_debits
        debits = list(Transaction.objects.filter(
            statement_import=import_obj, direction=Transaction.Direction.DEBIT,
            is_reversed=False))
        if debits:
            auto_clear_cheques_for_debits(debits, import_obj.uploaded_by)
    except Exception:  # noqa: BLE001
        from core.utils import log_exception
        log_exception("statements/services/importer.py: auto-clear cheques")

    # offer/apply pledge matches for the confirmed contributions just imported
    # (respects SiteConfig.pledge_match_mode; best-effort, never breaks import)
    try:
        from pledges.services.matching import handle_new_contribution
        # excluded_from_income skips loan receipts — loan money must never be
        # matched against a member's giving pledge
        for t in Transaction.objects.filter(statement_import=import_obj,
                                             direction=Transaction.Direction.CREDIT,
                                             confirmed=True,
                                             is_reversed=False,
                                             excluded_from_income=False):
            if t.pk not in unconfigured_split_ids:
                handle_new_contribution(t)
    except Exception:
        pass
    return import_obj


def latest_cleared_balance(limit=200, as_of=None):
    """Most recent cleared bank balance reported by the real-time CBS feed, or
    None. Returns dict(balance: Decimal, at, account, currency). Used so the bank
    position can compare against live data, not only an imported statement."""
    import json
    from decimal import Decimal, InvalidOperation
    from statements.models import BankEvent

    def _find(obj, key):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k.lower() == key.lower() and v not in (None, ""):
                    return v
                found = _find(v, key)
                if found not in (None, ""):
                    return found
        elif isinstance(obj, list):
            for it in obj:
                found = _find(it, key)
                if found not in (None, ""):
                    return found
        return None

    events = BankEvent.objects.order_by("-received_at", "-pk")
    if as_of is not None:
        # Bound before slicing. Older events predate the structured balance
        # columns and have only a local receive date to go by.
        from django.db.models.functions import Coalesce, TruncDate
        events = (events.annotate(effective_day=Coalesce("balance_at", TruncDate("received_at")))
                  .filter(effective_day__lte=as_of)
                  .order_by("-effective_day", "-received_at", "-pk"))
    for e in events[:limit]:
        try:
            data = json.loads(e.payload) if e.payload else {}
        except (ValueError, TypeError):
            data = {}
        cb = e.cleared_balance if e.cleared_balance is not None else _find(data, "ClearedBalance")
        if cb in (None, ""):
            continue
        try:
            bal = Decimal(str(cb).replace(",", ""))
        except (InvalidOperation, ValueError):
            continue
        return {"balance": bal, "at": e.received_at,
                "account": e.acct_no or _find(data, "AccountNo") or "",
                "currency": e.currency or _find(data, "Currency") or ""}
    return None
