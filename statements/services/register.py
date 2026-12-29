"""The register's own logic: import, running balance, and exception checking.

Reuses `statements.services.parser.read_rows()` — the same parser the ledger
importer uses, so the register reads a bank file exactly as the rest of the app
does. Nothing here posts, allocates, or touches a fund.
"""
import datetime as _dt
import re as _re
from collections import Counter, defaultdict, deque
from decimal import Decimal
from itertools import groupby

from django.db import IntegrityError, connection, models, transaction as db_tx
from django.db.models import Q, Sum
from django.utils import timezone

from statements.models_register import (RegisterException, StatementLine,
                                        StatementRegisterImport)


# ---------------------------------------------------------------------------
# Identity: what makes a bank line, and a transaction, the SAME thing
# ---------------------------------------------------------------------------

_MPESA_RECEIPT_RE = _re.compile(r"^(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10}$")


def _is_mpesa_receipt(v):
    """A genuine 10-char M-Pesa receipt (letters AND digits) — the ONE handle on
    a payment that is unique per transaction, unlike a bank channel/batch ref."""
    return bool(v and _MPESA_RECEIPT_RE.match(v))


# The bank writes one Core Ref two ways. A statement prints CB0400914261119
# (CB, a seven-digit sequence, then YYMMDD); the real-time feed sends the same
# entry's TransactionId as CB0400914_19112026 (DDMMYYYY after an underscore).
# Lines with no M-Pesa receipt (cheques, charges) are identified by that
# reference alone, so unless both spellings are recognised a cheque that
# arrived on the feed is posted a second time by the month's statement.
_STMT_CORE_RE = _re.compile(r"^(CB\d{7})(\d{2})(\d{2})(\d{2})$")
_FEED_CORE_RE = _re.compile(r"^(CB\d{7})_(\d{2})(\d{2})(\d{4})$")


def core_ref_variants(ref):
    """Every spelling of one bank Core Ref: as given, and in the other format."""
    v = (ref or "").strip().upper()
    if not v:
        return []
    out = [v]
    m = _STMT_CORE_RE.match(v)
    if m:
        seq, yy, mm, dd = m.groups()
        out.append(f"{seq}_{dd}{mm}20{yy}")
    m = _FEED_CORE_RE.match(v)
    if m:
        seq, dd, mm, yyyy = m.groups()
        out.append(f"{seq}{yyyy[2:]}{mm}{dd}")
    return out


def core_ref_q(ref, field="core_ref"):
    """Q for a stored Core Ref that is this bank reference, in either spelling,
    bare or with a "-S<n>" storage suffix."""
    q = Q(pk__in=[])
    for v in core_ref_variants(ref):
        q |= Q(**{f"{field}__iexact": v}) | Q(**{f"{field}__istartswith": f"{v}-S"})
    return q


def _receipt_key(row):
    """The identity of a line that carries a genuine M-Pesa receipt, or "".

    Normally that is the receipt alone: it is unique per payment. But the bank
    also posts a payment under its OWN reference after the fact, quoting the
    M-Pesa receipt in the narration — a late credit for a payment the C2B
    channel missed, a second credit for one it did not, and the debit that takes
    a wrong one back:

      UL…JK~441211#tith~2547…~MPESAC2B_400222~NAME     UL…JK        100.00 Cr
      774310:MBANKING~UL…JK 441211#tith~E CHANNELS~ENOV3  SFI47469…  100.00 Cr
      774787:MBANKING~UL…JK 441211#tith~E CHANNELS~DEBT3  SFI4B71A…  100.00 Dr

    All three quote one receipt, and the bank moved money on every one of them.
    Keyed on the receipt alone the second credit looked like the first imported
    twice and was dropped, so the register fell short of the bank by exactly
    that amount from that line on. Such a re-post carries a Channel REF of its
    own (SFI…), distinct from the receipt, which is what tells it apart; it is
    folded into the key. A batch of several payments under one shared Channel
    REF still keys apart, by their distinct receipts.
    """
    rcpt = (row.get("receipt") or "").strip().upper()
    if not _is_mpesa_receipt(rcpt):
        return ""
    chan = (row.get("mpesa_ref") or "").strip().upper()
    if chan and chan != rcpt and not _is_mpesa_receipt(chan):
        return f"{rcpt}~{chan}"
    return rcpt


def dedup_key(row):
    """The bank's own unique identifier for a line.

    **Precedence puts the narration's M-Pesa receipt first.** A single bank
    channel or core-banking reference can legitimately be shared across several
    genuinely-distinct payments — a mobile-banking sweep that batches three
    contributions carries ONE `Channel REF` / `Core Ref` for all three, while
    each payment has its own unique 10-char M-Pesa receipt buried in the
    narration (e.g. UATKR5A7M8, UATKR5A7N9, UATKR5AIDQ under one
    SFI40DCBA1EA1F6DABA9). Keying on the channel/core ref first collapsed those
    three real payments into one and silently dropped two — money the register
    denied ever arrived. So when the parsed narration receipt IS a genuine
    M-Pesa receipt, it is the key.

    **A shared bank reference on charges is disambiguated by amount + narration.**
    A bank also batches several DISTINCT charges under one reference — a single
    journal carrying stamp duty (250), excise (300) and a cheque-book fee (1,500)
    all under Core Ref CB0170485260413 / Channel REF CB0170485_13042026, told
    apart only by their amounts and narrations. Keying on the bare reference
    collapsed those three real charges into one. So for lines with no unique
    M-Pesa receipt, the signed amount and a narration fingerprint are folded into
    the key: a genuine re-import (same reference AND same amount AND same
    narration) still deduplicates, but three different charges under one reference
    stay three lines.

    **A debit carries its direction in the key.** A bank reversing its own
    mistake issues the DEBIT under the SAME reference as the credit it is
    undoing — so the reversal must not deduplicate the original away. Direction
    is part of the key, and because amount is now folded in too, a reversal (same
    reference, opposite direction, matching amount) stays distinct.

    A line with no reference at all — some banks emit a bare "monthly charge" row
    — gets a synthetic key from the date, signed amount and narration, and
    `import_file()` reports the count so a treasurer knows the register is doing
    its best rather than being exact.
    """
    is_debit = bool(row.get("debit"))
    amt = (row.get("credit") or Decimal(0)) - (row.get("debit") or Decimal(0))

    # 1) the unique per-payment M-Pesa receipt from the narration wins outright
    # (with the bank's own posting reference when it re-posted the payment).
    rcpt_key = _receipt_key(row)
    if rcpt_key:
        return (f"{rcpt_key}|D" if is_debit else rcpt_key)[:80]

    # 2) otherwise the bank's channel / core references (or the receipt column),
    # disambiguated by the signed amount and a short narration fingerprint so a
    # batch of distinct charges under ONE reference stays distinct while a true
    # re-import of the same line still collapses.
    narr_fp = _re.sub(r"\s+", " ", (row.get("raw_narration") or "").strip().upper())[:24]
    for key in ("mpesa_ref", "core_ref", "receipt"):
        v = (row.get(key) or "").strip().upper()
        if v:
            base = f"{v}|{amt}|{narr_fp}"
            return (f"{base}|D" if is_debit else base)[:80]

    # 3) no reference at all
    narr = (row.get("raw_narration") or "")[:40]
    return f"SYN|{row['date']:%Y%m%d}|{amt}|{narr}"[:80]


def dedup_key_legacy(row):
    """The dedup key AS IT WAS before amount+narration were folded in (up to
    v2.68). A register imported under that scheme stored bare-reference keys —
    `SYBINSE…|D` for a debit, `SYBINSE…` for a credit — so when the current
    `dedup_key` began producing `ref|amount|narr|D`, the SAME line no longer
    matched its stored key and re-imported as a duplicate (debits especially,
    since they lean on the reference key rather than a unique M-Pesa receipt).

    `import_file` checks this legacy form too, so a line already in the register
    under the old key is recognised and skipped rather than duplicated. A
    one-off migration also rewrites stored keys to the current form; this helper
    covers the window before/without that migration, and any register still
    carrying old keys.
    """
    is_debit = bool(row.get("debit"))
    # Receipt lines are keyed as `dedup_key` keys them: the legacy form only
    # ever differed for lines keyed on a bank reference. A bare-receipt legacy
    # key would make a bank re-post of a payment look like the payment itself.
    rcpt_key = _receipt_key(row)
    if rcpt_key:
        return (f"{rcpt_key}|D" if is_debit else rcpt_key)[:80]
    for key in ("mpesa_ref", "core_ref", "receipt"):
        v = (row.get(key) or "").strip().upper()
        if v:
            return (f"{v}|D" if is_debit else v)[:80]
    amt = (row.get("credit") or Decimal(0)) - (row.get("debit") or Decimal(0))
    narr = (row.get("raw_narration") or "")[:40]
    return f"SYN|{row['date']:%Y%m%d}|{amt}|{narr}"[:80]


def dedup_keys(row):
    """Every key form a line might be stored under — the current one first, then
    the legacy one. `import_file` treats a line as already present if ANY of
    these matches a stored key, so an upgrade of the key formula never causes a
    re-import to duplicate what is already there."""
    current = dedup_key(row)
    legacy = dedup_key_legacy(row)
    return [current] if current == legacy else [current, legacy]


# ---------------------------------------------------------------------------
# Identity: which ACCOUNT the bank is talking about
# ---------------------------------------------------------------------------

_ACCT_TAIL = 6


def acct_no_q(field, number):
    """A Q matching `field` against a bank account number the way the bank quotes it.

    The number on an inbound event and the number typed into Settings are the
    same account written by two different parties, and they do not always agree
    character for character — a feed drops a leading zero, or quotes the account
    without its branch prefix. Agreeing on the last six digits is the practical
    test, and it is the one the webhook has always used to route an incoming
    event to an account.

    It lives here, as a Q, because two questions have to be answered by the SAME
    rule: "which account did this event arrive on?" (the webhook, routing a
    payment) and "which events are this account's?" (`live_balance_asof`, asking
    what the bank last said the account held). Those two ran on separate rules
    once, and the second one was broken for its whole life — it read a field
    name that does not exist, so it never narrowed by account at all and quoted
    the freshest balance across every account, under whichever account's name it
    had been asked about. One rule, read by both, is why that cannot recur.

    Returns None when there is no number to match on — the caller has to decide
    what "cannot tell" means for the question it is asking, and quietly matching
    everything is not a decision this function should make for it.
    """
    b = (number or "").strip()
    if not b:
        return None
    q = Q(**{field: b})
    if len(b) >= _ACCT_TAIL:
        q |= Q(**{f"{field}__endswith": b[-_ACCT_TAIL:]})
    return q


def bank_account_for_acct_no(acct):
    """The configured BankAccount an inbound event's AcctNo belongs to, or None.

    An exact match always wins. `BankAccount.Meta.ordering` puts the default
    account first, so a single OR'd query would let the default account take an
    event that another account matched in full — the tail rule is a fallback for
    when nothing matches exactly, never a competitor to an exact match.
    """
    from statements.models import BankAccount

    acct = (acct or "").strip()
    q = acct_no_q("account_number", acct)
    if q is None:
        return None
    return (BankAccount.objects.filter(account_number=acct).first()
            or BankAccount.objects.filter(q).first())


_CHEQUE_RE = _re.compile(
    r"\b(?:CHQ|CHEQUE|CHK|CK)\b[.\s#:-]*(?:NO|NUM|NUMBER)?\b[.\s#:-]*0*(\d{3,10})\b",
    _re.I)
_BARE_NUMBER_RE = _re.compile(r"\b0*(\d{5,10})\b")


def cheque_number(line):
    """The cheque number a bank statement's debit narration refers to, or "".

    Banks write it several ways — "CHQ 000456", "CHEQUE NO. 456", "CHQ.456" —
    and pad it with zeros inconsistently between the statement and the cheque
    book. Leading zeros are stripped on both sides so "000456" and "456" are the
    same cheque, which they are.
    """
    text = (line.raw_narration or line.reference or "")
    m = _CHEQUE_RE.search(text)
    if m:
        return m.group(1).lstrip("0") or "0"
    return ""


def _instrument_keys(line):
    """Every payment-register key a statement DEBIT might correspond to.

    Chiefly the cheque number. Falls back to any bare 5-10 digit number in the
    narration, because some banks print the cheque number without saying that is
    what it is — and a number that long, on a debit, is nearly always an
    instrument number rather than an amount or a date.
    """
    out = set()
    n = cheque_number(line)
    if n:
        out.add(n)
        return out
    text = (line.raw_narration or line.reference or "")
    for m in _BARE_NUMBER_RE.finditer(text):
        out.add(m.group(1).lstrip("0") or "0")
    return out


_REVERSAL_WORDS = _re.compile(
    r"\b(REVERSAL|REVERSED|REVERSE|RVSL|RVRSL|CONTRA|"
    r"ERROR\s*CORRECTION|CORRECTION|WRONG\s*(?:CREDIT|DEBIT|POSTING)|"
    r"CANCELLED\s*TRANSACTION)\b", _re.I)


def looks_like_reversal(text):
    """Does this narration say the bank is undoing something?

    A keyword is REQUIRED — an amount-and-direction match alone is not enough to
    pair two entries as a reversal. A church that receives a 5,000 gift on Monday
    and pays a 5,000 supplier on Tuesday has two perfectly real movements, and
    silently erasing both because they happen to cancel out would be far worse
    than leaving a genuine reversal unrecognised.
    """
    return bool(_REVERSAL_WORDS.search(text or ""))


def _reversal_pairs(lines):
    """Pairs of statement lines where one reverses the other.

    A bank credits the church by mistake and takes it back; or debits in error
    and refunds it. The pair is a NON-EVENT: no money was really received or
    paid, and treating either half as real puts income in the books that never
    existed.

    The rule is the statement importer's (`_reversal_row_pair_list`), so the
    register exempts exactly the lines the importer declined to post: opposite
    direction, equal amount, within a week, and either a shared bank reference
    (Channel REF, Core Ref or receipt) or a narration that says so — the latter
    only when it can mean one entry and no other.
    """
    from statements.services.importer import _reversal_row_pair_list

    rows = [{"date": ln.date, "credit": ln.credit, "debit": ln.debit,
             "mpesa_ref": ln.mpesa_ref, "core_ref": ln.core_ref,
             "receipt": getattr(ln, "receipt", "") or "",
             "raw_narration": ln.raw_narration} for ln in lines]
    return [(lines[i], lines[j]) for i, j in _reversal_row_pair_list(rows)]


def _txn_keys(txn):
    """Every bank identifier a ledger transaction carries. A transaction and a
    statement line are the same event if they share ANY of these — because each
    of them is a value the BANK issued, and the bank does not issue the same
    receipt twice.

    Splits are the fiddly part, and there are two kinds:

      * Split through the UI (`Transaction.split_into`): parts share the
        parent's `mpesa_ref` and carry `REF-S1`-style core_refs, and each part
        points at the parent through `split_of`.
      * Split by the IMPORTER (a split-fund like Combined Offering): parts share
        the parent's `mpesa_ref` and carry `REF-S1` core_refs, but have NO
        `split_of` link — they are siblings created side by side, with no
        parent row at all.

    So both the "-S" suffix and the split_of link are followed. A part can also
    legitimately be zero-valued (a split fund with a 0% component), which is why
    nothing here looks at the amount: a zero-value part still carries the bank's
    reference, and still proves we recorded the line.
    """
    refs = [txn.mpesa_ref, txn.core_ref, txn.bank_receipt]
    parent = getattr(txn, "split_of", None)
    if parent is not None:
        refs += [parent.mpesa_ref, parent.core_ref, parent.bank_receipt]
    return _reference_keys(refs)


def _reference_keys(refs):
    out = set()
    for v in refs:
        v = (v or "").strip().upper()
        if v:
            # a split part carries "XY9-S1"; the bank only ever knew "XY9"
            out.add(v.split("-S")[0])
            out.add(v)
            # a feed-delivered Core Ref is spelled differently from the
            # statement's (see `core_ref_variants`)
            out.update(core_ref_variants(v.split("-S")[0]))
    return out


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def _refs(core_ref, mpesa_ref):
    """The bank references a line carries, as the bank wrote them."""
    return {v.strip().upper() for v in (core_ref, mpesa_ref) if v and v.strip()}


def _index_line(line, refs, receipts=None):
    """Index a held line once for one-to-one matches across export layouts."""
    rcpt = (line.receipt or "").strip().upper()
    if _is_mpesa_receipt(rcpt):
        if receipts is not None:
            own_channel = _receipt_key({"receipt": rcpt, "mpesa_ref": line.mpesa_ref}) != rcpt
            receipts.setdefault((rcpt, line.date, line.signed_amount), []).append(
                (line.id, line.raw_narration, own_channel))
    else:
        for ref in _refs(line.core_ref, line.mpesa_ref):
            refs.setdefault((line.date, line.signed_amount, ref), []).append(
                (line.id, line.raw_narration))


def _import_indexes(account, rows):
    # Exact and legacy keys are unique across ALL dates. Only the fallback
    # narration checks require the original text, and always on the same day.
    held = StatementLine.objects.filter(account=account)
    existing, refs, receipts = {}, {}, {}
    keys, dates = set(), set()
    for row in rows:
        try:
            if isinstance(row.get("date"), _dt.date):
                dates.add(row["date"])
            keys.update(dedup_keys(row))
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
            # The import loop counts malformed rows.
            continue
    keys = list(keys)
    for i in range(0, len(keys), 500):
        existing.update(held.filter(dedup_key__in=keys[i:i + 500]).order_by()
                        .values_list("dedup_key", "id"))
    dates = sorted(dates)
    for i in range(0, len(dates), 500):
        candidates = held.filter(date__in=dates[i:i + 500]).only(
            "date", "credit", "debit", "core_ref", "mpesa_ref", "receipt", "raw_narration")
        for line in candidates.iterator():
            _index_line(line, refs, receipts)
    return existing, refs, receipts


def _same_bank_text(a, b):
    """Could two narrations be one bank line written in two layouts?

    A bank journal can carry two different charges of one amount under one
    reference (excise and another duty, say), told apart only by narration.
    So the narrations must agree: the same cheque number when either names
    one, otherwise one contains the other ("CHQ No.000442" and
    "TREASURER CHQ No.000442")."""
    ca, cb = _CHEQUE_RE.search(a or ""), _CHEQUE_RE.search(b or "")
    if ca or cb:
        return bool(ca and cb and
                    (ca.group(1).lstrip("0") == cb.group(1).lstrip("0")))
    na = _re.sub(r"\s+", " ", (a or "").strip().upper())
    nb = _re.sub(r"\s+", " ", (b or "").strip().upper())
    return na == nb or bool(na and nb and (na in nb or nb in na))


def duplicate_lines(account):
    """Lines the register holds twice: the same bank reference, date and
    amount, brought in by more than one upload.

    One upload holds each bank line once (two identical charges in one file
    are two real charges), so for each reference-date-amount the most any
    single upload holds is the true count. Lines beyond that are duplicates;
    the later-added ones are listed, since they also sit out of order at the
    end of their day.
    """
    lines = StatementLine.objects.filter(account=account)
    return [extra for _, day in groupby(lines.iterator(), key=lambda line: line.date)
            for extra in _duplicates_for_day(list(day))]


def _duplicates_for_day(lines):
    # A duplicate cannot cross a date boundary. Keep only one day's index.
    index = {}
    for line in lines:
        _index_line(line, index)
    # join lines that share any reference on the same date and amount
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for entries in index.values():
        for n, (i, ti) in enumerate(entries):
            find(i)
            for j, tj in entries[n + 1:]:
                if _same_bank_text(ti, tj):
                    parent[find(j)] = find(i)
    groups = {}
    for i in parent:
        groups.setdefault(find(i), []).append(i)
    groups = [g for g in groups.values() if len(g) > 1]
    if not groups:
        return []
    upload = {line.id: line.imported_in_id for line in lines}
    extra = set()
    for g in groups:
        keep = max(Counter(upload[i] for i in g).values())
        extra.update(sorted(g, reverse=True)[:len(g) - keep])
    return sorted((line for line in lines if line.id in extra), key=lambda line: line.id)


@db_tx.atomic
def remove_duplicate_lines(account):
    """Remove the lines `duplicate_lines` finds, and any exceptions raised on
    them. Touches nothing in the ledger: the register is the bank's record."""
    ids = [ln.id for ln in duplicate_lines(account)]
    if not ids:
        return 0
    RegisterException.objects.filter(account=account, line_id__in=ids).delete()
    StatementLine.objects.filter(id__in=ids).delete()
    return len(ids)


@db_tx.atomic
def import_file(account, *, path_or_bytes, filename, user, notes=""):
    """Read a bank file into the register. Additive and idempotent: a line the
    register already holds is skipped, so re-importing an overlapping period —
    or the same file twice — adds only what is genuinely new.

    This is what makes "import from January every month" a safe, sensible thing
    to do rather than a way to corrupt the record.
    """
    from statements.services.parser import read_rows

    rows = read_rows(path_or_bytes, filename)
    imp = StatementRegisterImport.objects.create(
        account=account, uploaded_by=user, filename=filename[:255],
        rows_read=len(rows), notes=notes)

    # Lines with no M-Pesa receipt (cheques, charges) are keyed on reference +
    # amount + a narration fingerprint, and that key is only as stable as the
    # file. The same cheque exported in another format (another column layout,
    # a narration worded differently, an amount written 100000 instead of
    # 100,000.00) gets a different key and was added a second time — which is
    # how cheques 442-444 came to be in a November register twice. So such a
    # line is also a duplicate when one already held carries the same bank
    # reference on the same date for the same amount, matched one for one so
    # two genuinely separate identical charges still both count.
    existing, ref_index, receipt_index = _import_indexes(account, rows)
    used_ref = set()

    added, dupes, failed = 0, 0, 0
    synthetic = 0
    dates = []
    to_create = []
    seen_this_file = set()

    for row in rows:
        try:
            keys = dedup_keys(row)          # current form, plus legacy if different
            key = keys[0]                   # the CURRENT key is what we store
            if key.startswith("SYN|"):
                synthetic += 1
            # a line already in the register under EITHER key form is a duplicate:
            # this is what stops an upgrade of the key formula re-importing debits
            # that were stored under the old bare-reference key.
            hit = next((existing[k] for k in keys if k in existing), None)
            if hit is not None or key in seen_this_file:
                # an exact match uses up its held line too, so the reference
                # fallback below cannot match it a second time
                if hit is not None:
                    used_ref.add(hit)
                dupes += 1
                continue
            rcpt = (row.get("receipt") or "").strip().upper()
            if _is_mpesa_receipt(rcpt):
                # the same bank line from a layout that does or does not print
                # the Channel REF column keys with or without it; see
                # `_index_line`
                amt = (row.get("credit") or Decimal(0)) - (row.get("debit") or Decimal(0))
                own_chan = _receipt_key(row) != rcpt
                held = [i for i, text, chan in
                        receipt_index.get((rcpt, row["date"], amt), ())
                        if i not in used_ref and chan != own_chan
                        and _same_bank_text(text, row.get("raw_narration"))]
                if held:
                    used_ref.add(held[0])
                    dupes += 1
                    continue
            else:
                amt = (row.get("credit") or Decimal(0)) - (row.get("debit") or Decimal(0))
                held = [i for r in _refs(row.get("core_ref"), row.get("mpesa_ref"))
                        for i, text in ref_index.get((row["date"], amt, r), ())
                        if i not in used_ref
                        and _same_bank_text(text, row.get("raw_narration"))]
                if held:
                    used_ref.add(held[0])
                    dupes += 1
                    continue
            seen_this_file.add(key)
            to_create.append(StatementLine(
                account=account, imported_in=imp,
                date=row["date"], occurred_at=row.get("occurred_at"),
                credit=row.get("credit"), debit=row.get("debit"),
                bank_balance=row.get("balance"),
                core_ref=(row.get("core_ref") or "")[:64],
                mpesa_ref=(row.get("mpesa_ref") or "")[:64],
                receipt=(row.get("receipt") or "")[:64],
                reference=(row.get("reference") or "")[:120],
                payer_name=(row.get("name") or "")[:160],
                payer_phone=(row.get("phone") or "")[:32],
                raw_narration=row.get("raw_narration") or "",
                dedup_key=key))
            dates.append(row["date"])
            added += 1
        except Exception:  # noqa: BLE001 — one bad row must not sink the file
            failed += 1

    StatementLine.objects.bulk_create(to_create, batch_size=500)

    imp.lines_added = added
    imp.duplicates_skipped = dupes
    imp.rows_failed = failed
    if dates:
        imp.period_start, imp.period_end = min(dates), max(dates)
    if synthetic:
        imp.notes = (imp.notes + f"\n{synthetic} line(s) had no bank reference and were "
                     f"keyed on date+amount+narration — two identical such lines on one "
                     f"day would be treated as one.").strip()
    imp.save()
    return imp


# ---------------------------------------------------------------------------
# Running balance
# ---------------------------------------------------------------------------

def running(account, *, start=None, end=None, opening=None):
    """Every line in date order, each with OUR running balance beside the
    bank's own — so the two can be read against each other directly.

    `opening` is the balance carried into `start`. Where the statement itself
    tells us (a `bank_balance` on the line before the window), we use the bank's
    figure and say so, because the bank's assertion beats our arithmetic. Where
    it does not, we sum forward from the first line the register holds.
    """
    if opening is None:
        opening = _opening_before(account, start, end=end)
    rows = list(window_rows(account, start=start, end=end, opening=opening))
    return {"opening": opening, "rows": rows,
            "closing": rows[-1]["running"] if rows else opening}


def _window(account, start, end):
    lines = StatementLine.objects.filter(account=account)
    if start:
        lines = lines.filter(date__gte=start)
    if end:
        lines = lines.filter(date__lte=end)
    return lines


def window_rows(account, *, start, end, opening):
    """Always balance before filtering. A hidden movement still counts."""
    return _running_rows(_window(account, start, end).iterator(chunk_size=500), opening)


def matches_search(line, needle):
    return not needle or any(needle in value.lower() for value in (
        line.raw_narration, line.payer_name, line.dedup_key, line.reference,
        line.core_ref, line.mpesa_ref, line.receipt) if value)


def _running_rows(lines, opening):
    """Stream in bank order. Only an equal-date/time group can be reordered."""
    bal, drift = opening, None
    for _, group in groupby(lines, key=lambda line: (line.date, line.occurred_at)):
        for line in _order_group(list(group), bal, drift):
            bal += line.signed_amount
            difference = None
            if line.bank_balance is not None:
                drift = difference = bal - line.bank_balance
            yield {"line": line, "running": bal, "drift": difference}


def _in_bank_order(lines, opening):
    return [row["line"] for row in _running_rows(lines, opening)]


def _order_group(stored, balance, drift):
    """Place later backfills where they fit, or keep the entire stored order.

    For a line to keep the gap unchanged, its implied opening must equal
    balance - drift. Build queues lazily on the first mismatch. Original
    positions break ties, including lines with no printed balance.
    """
    if len(stored) < 2:
        return stored
    candidates = None
    used = set()
    ordered = []
    cursor = 0
    while cursor < len(stored):
        pos = cursor
        line = stored[pos]
        if (drift is not None and line.bank_balance is not None and
                balance + line.signed_amount - line.bank_balance != drift):
            if candidates is None:
                candidates = defaultdict(deque)
                for i in range(cursor, len(stored)):
                    item = stored[i]
                    if item.bank_balance is not None:
                        candidates[item.bank_balance - item.signed_amount].append(i)
            matches = candidates[balance - drift]
            while matches and matches[0] < cursor:
                matches.popleft()
            if not matches:
                return stored  # a real gap: never guess at its position
            pos = matches.popleft()
            line = stored[pos]
            used.add(pos)
        else:
            cursor += 1
            while cursor in used:
                cursor += 1
        ordered.append(line)
        balance += line.signed_amount
        if line.bank_balance is not None:
            drift = balance - line.bank_balance
    return ordered


def _opening_before(account, start, *, end=None):
    """What the account held immediately before `start`.

    Three sources, in order of how much they deserve to be believed:

    1. **The bank's own running balance on the last line before `start`.** The
       bank has told us; nothing we compute beats that.

    2. **The bank's own balance on the FIRST line the register holds, minus that
       line's own movement.** Even when the register starts mid-history, the very
       first line's balance column tells us what the account held immediately
       before it — so the opening is derivable, without anyone typing anything.
       This is the case that made a register starting in July show balances out
       by whatever was already in the account: it summed forward from zero
       instead of asking the bank.

    3. **`BankAccount.register_opening_balance`** — a figure a treasurer states,
       for statements that carry no balance column at all. Last, because a typed
       number is the only one of the three that can be wrong.
    """
    lines = StatementLine.objects.filter(account=account).only(
        "date", "bank_balance", "credit", "debit")
    # The register can start in January. Its first running balance must
    # never be used to infer a position on a December statement.
    if end:
        lines = lines.filter(date__lte=end)

    if start:
        prior = (lines.filter(date__lt=start)
                 .order_by("-date", "-occurred_at", "-id").first())
        if prior is not None and prior.bank_balance is not None:
            return prior.bank_balance   # (1) the bank told us

    # (2) derive from the first line the register holds — the bank told us there too
    first = lines.order_by("date", "occurred_at", "id").first()
    base = Decimal(0)
    base_date = None
    if first is not None and first.bank_balance is not None:
        base = first.bank_balance - first.signed_amount
        base_date = first.date
    elif (account.register_opening_balance is not None
          and (not end or not account.register_opening_date or account.register_opening_date <= end)):
        # (3) the treasurer stated it
        base = account.register_opening_balance
        base_date = account.register_opening_date or (first.date if first else None)

    if not start or base_date is None:
        return base

    # accumulate everything between the base point and the window we are showing
    between = lines.filter(date__gte=base_date, date__lt=start)
    agg = between.aggregate(c=Sum("credit"), d=Sum("debit"))
    return base + (agg["c"] or Decimal(0)) - (agg["d"] or Decimal(0))


def balance_drift(account):
    """Where our arithmetic and the bank's own stated balance diverge.

    A non-zero drift on a line means: summing every line the register holds up
    to that point does not reach the balance the bank printed on that same line.
    That means the register is MISSING a line the bank included — the clearest
    possible signal that a statement period was never imported.
    """
    r = running(account)
    return [row for row in r["rows"]
            if row["drift"] is not None and row["drift"] != 0]


def drift_breaks(account, limit=10):
    """Where the register's running balance first parts from the bank's, and
    by how much — one entry per gap rather than one per line.

    `balance_drift` lists every line whose running balance disagrees with the
    bank's. A single missing line makes every line after it disagree, so a
    register missing one KES 500 gift at the start of the month reports
    "1,536 lines" — which says nothing about where to look. A break is a line
    whose drift differs from the drift on the last line the bank printed a
    balance for: the gap sits between those two lines, and the change is its
    size.

    ``change`` is ours minus the bank's. Negative: the bank shows more money
    than the register adds up to (a credit the register lacks, or a debit it
    holds twice). Positive: the register adds up to more (a credit held twice,
    or a debit it lacks). A break followed by an equal and opposite one on the
    same day is usually lines of one day held in a different order.
    """
    rows = window_rows(account, start=None, end=None,
                       opening=_opening_before(account, None))
    return _drift_summary(rows, limit)[0]


def _drift_summary(rows, limit=10):
    count = affected = 0
    breaks = []
    prev_drift = Decimal(0)
    prev_line = None
    for row in rows:
        d = row["drift"]
        if d is None:
            continue
        if d:
            affected += 1
        if d != prev_drift:
            count += 1
        if d != prev_drift and len(breaks) < limit:
            breaks.append({
                "line": row["line"],
                "after": prev_line,
                "change": d - prev_drift,
                "amount": abs(d - prev_drift),
                "short": (d - prev_drift) < 0,
                "drift": d,
                # where the register stands after this point, which is not the
                # change when a gap narrows or closes
                "now_amount": abs(d),
                "now_short": d < 0,
                "tallies": d == 0,
            })
        prev_drift = d
        prev_line = row["line"]
    return {"count": count, "breaks": breaks, "final_drift": prev_drift}, affected


# ---------------------------------------------------------------------------
# Exceptions — where the bank's record and ours disagree
# ---------------------------------------------------------------------------

def coverage(account):
    """The date range the register actually holds lines for.

    Everything outside it is a blank the register cannot speak to — see
    `recheck()`, which will not assert a discrepancy about a period it has no
    bank data for.
    """
    agg = StatementLine.objects.filter(account=account).aggregate(
        s=models.Min("date"), e=models.Max("date"))
    return {"start": agg["s"], "end": agg["e"]}


@db_tx.atomic
def recheck(account, *, start=None, end=None):
    """Compare the register against the ledger and record the exceptions.

    **Bounded to the period the register actually covers.** This matters more
    than it sounds. If the register holds only July, it knows nothing about
    June — so comparing our June ledger against it would flag every June
    transaction as "missing from the bank", when in truth the bank simply has
    not been asked. That is not a discrepancy; it is an absence of evidence, and
    reporting it as one would bury the handful of real exceptions under hundreds
    of false ones, which is precisely how a discrepancy report gets ignored.

    So: outside the register's own date range, this check says nothing. Import
    the missing period and it will.

    Matching is by BANK REFERENCE only (M-Pesa receipt / core banking ref /
    bank receipt). Amount-and-date matching is deliberately NOT attempted: two
    members giving the same amount on the same day is completely ordinary, and
    a guess there would manufacture exactly the false reconciliation this check
    exists to prevent. A line the bank never gave a reference to simply cannot
    be matched with confidence, and saying so is more useful than pretending.

    Idempotent. An exception already RESOLVED or IGNORED stays that way: it is
    only touched to update `last_seen`. An exception that has since been
    explained by a newly-imported transaction is closed automatically.
    """
    from giving.models import Transaction

    covered = coverage(account)
    if covered["start"] is None:
        # an empty register can tell us nothing about anything
        return {"matched": 0, "opened": 0, "auto_closed": 0,
                "open": RegisterException.objects.filter(
                    account=account, status=RegisterException.Status.OPEN).count(),
                "covered_from": None, "covered_to": None}

    # never REPORT outside what the register actually holds
    start = max(start, covered["start"]) if start else covered["start"]
    end = min(end, covered["end"]) if end else covered["end"]

    # --- the match index: EVERY transaction carrying a bank reference --------
    #
    # No channel filter. No account filter. No date filter. No amount filter.
    #
    # The question this side answers is narrow: "did we ever record this bank
    # line?" The only thing that can answer it is whether the bank's own
    # reference appears anywhere in our ledger. Everything else —
    # channel, bank_account, amount, excluded_from_income, is_reversed — is a
    # classification WE made after the fact, and every one of them turned out to
    # be capable of hiding a transaction that plainly carried the reference:
    #
    #   * Marking a gift as a manual receipt sets excluded_from_income and
    #     detaches it from its fund (giving.models.mark_manual_receipt). It is
    #     still the same bank line.
    #   * A split part can be zero-valued, and the importer creates split parts
    #     without a split_of link — they share the parent's mpesa_ref and carry
    #     "REF-S1" core_refs.
    #   * A transaction may carry no bank_account at all (a webhook entry), or
    #     one that was tagged later.
    #
    # A bank reference is unique forever and was issued by the BANK. If it is in
    # the ledger, we recorded that line — whatever we subsequently did to the
    # row. Reported: "I can get the references under M-Pesa ref in the
    # transactions. Yet being detected as missing." Exactly so, and this is why.
    #
    # The account and channel filters still belong on the OTHER direction below,
    # where the question really is about our own bank entries.
    ledger_keys = set()
    refs = (Transaction.objects
            .exclude(Q(mpesa_ref="") & Q(core_ref__isnull=True)
                     & Q(bank_receipt__isnull=True))
            .order_by().values_list("mpesa_ref", "core_ref", "bank_receipt",
                                    "split_of__mpesa_ref", "split_of__core_ref",
                                    "split_of__bank_receipt"))
    for values in refs.iterator():
        ledger_keys.update(_reference_keys(values))

    # The payments register: every cheque/EFT the church has issued, by its
    # number. This is what a statement DEBIT is matched against — a cheque
    # leaving the bank should correspond to a cheque we wrote.
    from cashbook.models import PaymentInstrument
    payment_keys = set()
    for num in (PaymentInstrument.objects
                .exclude(instrument_number="")
                .values_list("instrument_number", flat=True)):
        n = (num or "").strip().lstrip("0")
        if n:
            payment_keys.add(n)

    # every reference the register holds for this account, ever — same reasoning
    register_keys = set()
    all_lines = StatementLine.objects.filter(account=account)
    lines = list(all_lines.filter(date__range=(start, end)).only(
        "date", "credit", "debit", "mpesa_ref", "core_ref", "receipt",
        "raw_narration", "reference"))
    for line in lines:
        register_keys.update(v.upper() for v in
                             (line.mpesa_ref, line.core_ref, line.receipt) if v)
    if start > covered["start"] or end < covered["end"]:
        outside = all_lines.exclude(date__range=(start, end)).order_by()
        for refs in outside.values_list("mpesa_ref", "core_ref", "receipt").iterator():
            register_keys.update(v.upper() for v in refs if v)

    # What we REPORT on. Here the account and channel filters do belong: the
    # question is "which of OUR bank entries, on THIS account, has the bank
    # never mentioned?"
    account_txns = Transaction.objects.filter(
        channel=Transaction.Channel.BANK, is_reversal=False, is_reversed=False
    ).filter(Q(bank_account=account) | Q(bank_account__isnull=True))

    txns = (account_txns.filter(date__range=(start, end)).select_related("split_of")
            .only("date", "direction", "amount", "reference", "mpesa_ref", "core_ref",
                  "bank_receipt", "split_of__mpesa_ref", "split_of__core_ref",
                  "split_of__bank_receipt"))
    changes = _ExceptionChanges(account)
    found = 0

    # A reversed pair is a NON-EVENT — the bank made an entry in error and undid
    # it. Neither half should be chased: there is nothing for our books to have
    # recorded, because nothing really happened. They stay in the register (the
    # bank did send them, and the register's whole contract is to say what the
    # bank said) and they net out in the running balance, exactly as they do on
    # the real statement.
    reversed_ids = set()
    for a, b in _reversal_pairs(lines):
        reversed_ids.add(a.pk)
        reversed_ids.add(b.pk)

    # --- side 1: on the statement, not in our books -------------------------
    for ln in lines:
        if ln.pk in reversed_ids:
            changes.matched(RegisterException.Kind.MISSING_IN_LEDGER, ln.pk)
            continue
        keys = {k.upper() for k in (ln.mpesa_ref, ln.core_ref, ln.receipt) if k}
        matched = not ledger_keys.isdisjoint(keys)

        # A DEBIT usually carries no bank reference at all. M-Pesa gives every
        # CREDIT a receipt code, which is why the credit side worked from the
        # start — but the debits a church actually makes are cheques, standing
        # orders and bank charges, and the statement identifies those by a cheque
        # number in the narration, or by nothing whatever.
        #
        # So the whole debit side was falling through the "no reference, cannot
        # say" branch below and never being checked at all. That is the reported
        # bug, and it mattered: the credits are gifts arriving, which are pleasant
        # to get wrong; the debits are money LEAVING, which is not.
        if not matched and ln.debit:
            inst_keys = _instrument_keys(ln)
            if inst_keys & payment_keys:
                matched = True

        if matched:
            changes.matched(RegisterException.Kind.MISSING_IN_LEDGER, ln.pk)
            found += 1
            continue

        if not keys and not ln.debit:
            # A CREDIT with no reference: we genuinely cannot say. It could be a
            # cash deposit somebody made at the counter. Saying nothing is more
            # honest than guessing.
            continue

        # A DEBIT reaches here whether or not it had a reference — and it is
        # flagged either way. Money left the account and our books do not know
        # about it; that is exactly what a treasurer needs to see, and staying
        # silent because the bank did not print a reference would hide the most
        # important thing this check can tell them.
        detail = (ln.raw_narration or ln.reference or "")[:255]
        if ln.debit and not keys:
            detail = (detail + "  [no bank reference — match this by hand]")[:255]
        changes.missing(
            RegisterException.Kind.MISSING_IN_LEDGER, ln.pk,
            date=ln.date, amount=ln.signed_amount,
            ref=(sorted(keys)[0] if keys else (cheque_number(ln) or "")),
            detail=detail)

    # --- side 2: in our books, not on the statement -------------------------
    for t in txns.iterator():
        keys = _txn_keys(t)
        if not keys:
            # a bank-channel transaction with NO bank reference cannot be
            # checked against the bank at all. That is itself worth knowing,
            # but it is not a discrepancy — see `unverifiable()`.
            continue
        if keys & register_keys:
            changes.matched(RegisterException.Kind.MISSING_IN_BANK, t.pk)
            continue
        amount = t.amount if t.direction == "CREDIT" else -t.amount
        changes.missing(
            RegisterException.Kind.MISSING_IN_BANK, t.pk,
            date=t.date, amount=amount, ref=sorted(keys)[0],
            detail=(t.reference or "")[:255])

    opened, closed = changes.apply()
    open_now = RegisterException.objects.filter(
        account=account, status=RegisterException.Status.OPEN).count()
    return {"matched": found, "opened": opened, "auto_closed": closed,
            "open": open_now, "covered_from": start, "covered_to": end}


class _ExceptionChanges:
    """One read of existing decisions per check, then bounded writes.

    A check on a reconciled account should issue no writes. Manually closed
    exceptions can be seen again, but must never be reopened or overwritten.
    """

    def __init__(self, account):
        self.account = account
        self.existing = {}
        self.close, self.seen, self.new = [], [], []
        existing = RegisterException.objects.filter(account=account).order_by()
        for pk, kind, line, txn, status in existing.values_list(
                "pk", "kind", "line_id", "transaction_id", "status").iterator():
            source = line if kind == RegisterException.Kind.MISSING_IN_LEDGER else txn
            self.existing[kind, source] = (pk, status)

    def matched(self, kind, source):
        held = self.existing.get((kind, source))
        if held and held[1] == RegisterException.Status.OPEN:
            self.close.append(held[0])

    def missing(self, kind, source, **fields):
        held = self.existing.get((kind, source))
        if held:
            self.seen.append(held[0])
            return
        key = "line_id" if kind == RegisterException.Kind.MISSING_IN_LEDGER else "transaction_id"
        self.new.append(RegisterException(account=self.account, kind=kind,
                                          **{key: source}, **fields))

    def _create(self):
        from simple_history.utils import bulk_create_with_history

        if not self.new:
            return 0
        if connection.features.can_return_rows_from_bulk_insert:
            try:
                with db_tx.atomic():
                    bulk_create_with_history(self.new, RegisterException, batch_size=250)
                return len(self.new)
            except IntegrityError:
                # Another check may have created one of these in the meantime.
                # Roll back the whole insert (including history) and retry below.
                pass
        opened = 0
        for exc in self.new:
            obj, created = RegisterException.objects.get_or_create(
                account=self.account, kind=exc.kind, line_id=exc.line_id,
                transaction_id=exc.transaction_id,
                defaults=dict(date=exc.date, amount=exc.amount, ref=exc.ref, detail=exc.detail))
            if created:
                opened += 1
            else:
                self.seen.append(obj.pk)
        return opened

    def apply(self):
        opened = self._create()
        now = timezone.now()
        held = RegisterException.objects.filter(account=self.account)
        for i in range(0, len(self.seen), 500):
            held.filter(pk__in=self.seen[i:i + 500]).update(last_seen=now)
        closed = 0
        for i in range(0, len(self.close), 500):
            closed += held.filter(pk__in=self.close[i:i + 500],
                                  status=RegisterException.Status.OPEN).update(
                status=RegisterException.Status.RESOLVED, resolved_at=now,
                resolution="Matched automatically on a later re-check — the other side "
                           "of this entry has since been recorded.")
        return opened, closed


def unverifiable(account, *, start=None, end=None):
    """Bank-channel transactions carrying NO bank reference at all.

    Not a discrepancy — we cannot say the bank disagrees, only that we have no
    way to ask. Almost always a hand-entered transaction. Surfaced separately
    because calling it an exception would be an accusation the evidence does
    not support, and burying it would hide the one thing a treasurer can
    actually act on: give it a reference, or check it was really a bank
    payment.
    """
    from giving.models import Transaction
    # bounded to the register's coverage for the same reason recheck() is: a
    # bank transaction from a period we hold no statement for is not
    # "unverifiable", it is simply unasked
    covered = coverage(account)
    if covered["start"] is None:
        return Transaction.objects.none()
    start = max(start, covered["start"]) if start else covered["start"]
    end = min(end, covered["end"]) if end else covered["end"]
    qs = Transaction.objects.filter(
        channel=Transaction.Channel.BANK, is_reversal=False, is_reversed=False,
        date__gte=start, date__lte=end
    ).filter(
        Q(bank_account=account) | Q(bank_account__isnull=True),
        Q(mpesa_ref="") | Q(mpesa_ref__isnull=True),
        Q(core_ref="") | Q(core_ref__isnull=True),
        Q(bank_receipt="") | Q(bank_receipt__isnull=True))
    return qs.select_related("department", "member").order_by("-date", "-pk")


@db_tx.atomic
def resolve(exception, *, user, resolution, ignore=False):
    exception.status = (RegisterException.Status.IGNORED if ignore
                        else RegisterException.Status.RESOLVED)
    exception.resolved_by = user
    exception.resolved_at = timezone.now()
    exception.resolution = resolution[:255]
    exception.save(update_fields=["status", "resolved_by", "resolved_at", "resolution"])
    return exception


@db_tx.atomic
def purge_import(imp, *, user):
    """Undo a register upload made the same day — a wrong file, the wrong
    account. Removes every StatementLine the import added and closes any
    exceptions that referenced those lines (a MISSING_IN_LEDGER exception whose
    bank line no longer exists would otherwise dangle open forever).

    Only the LINES this upload actually added are removed: a line that was a
    duplicate skipped by this import (already present from an earlier one) is
    left, because it does not belong to this import. The register is the bank's
    own record and purely additive, so this asserts nothing about the money and
    touches no ledger transaction, expense or envelope — unlike the ledger's own
    statement purge.
    """
    from django.core.exceptions import ValidationError
    if imp.is_purged:
        raise ValidationError("This upload has already been purged.")
    if not imp.can_purge:
        raise ValidationError(
            "A register upload can only be purged on the day it was made — after "
            "that, reconciliation and exception work may rely on its lines, and "
            "re-importing brings back anything still on the statement.")

    lines = StatementLine.objects.filter(imported_in=imp)
    line_ids = list(lines.values_list("id", flat=True))

    # close (delete) exceptions attached to these lines — their bank line is
    # about to vanish, so an open exception pointing at it is meaningless. A
    # MISSING_IN_BANK exception (which points at a Transaction, not a line) is
    # untouched: it is about our books, which this purge does not alter.
    exc_removed = RegisterException.objects.filter(
        account=imp.account, line_id__in=line_ids).delete()[0] if line_ids else 0

    removed = lines.count()
    lines.delete()

    imp.purged_at = timezone.now()
    imp.purged_by = user
    imp.save(update_fields=["purged_at", "purged_by"])
    return {"lines_removed": removed, "exceptions_removed": exc_removed}


def exception_counts(account):
    return RegisterException.objects.filter(
        account=account, status=RegisterException.Status.OPEN).aggregate(
            open_exceptions=models.Count("pk"),
            missing_in_ledger=models.Count("pk", filter=Q(
                kind=RegisterException.Kind.MISSING_IN_LEDGER)),
            missing_in_bank=models.Count("pk", filter=Q(
                kind=RegisterException.Kind.MISSING_IN_BANK)))


def summary(account, *, start=None, end=None):
    """Show period totals and check the entire account in one ordered pass.

    Only retain duplicates and the first few gaps. No cross-request cache:
    new uploads, purges and edits to the opening must be visible immediately.
    """
    duplicates = []
    credits = debits = Decimal(0)
    count = 0
    first = last = None
    needs_opening = False

    def checked_lines():
        nonlocal first, last, count, credits, debits, needs_opening
        lines = StatementLine.objects.filter(account=account).only(
            "imported_in_id", "date", "occurred_at", "credit", "debit",
            "bank_balance", "core_ref", "mpesa_ref", "receipt", "raw_narration")
        for index, (date, group) in enumerate(groupby(lines.iterator(), key=lambda line: line.date)):
            day = list(group)
            if index == 0 and (end is None or date <= end):
                needs_opening = (day[0].bank_balance is None and
                                 account.register_opening_balance is None)
            if (start is None or date >= start) and (end is None or date <= end):
                first, last = first or date, date
                count += len(day)
                credits += sum(line.credit for line in day if line.credit)
                debits += sum(line.debit for line in day if line.debit)
            duplicates.extend(_duplicates_for_day(day))
            yield from day

    rows = _running_rows(checked_lines(), _opening_before(account, None))
    gaps, affected = _drift_summary(rows)
    return {
        "lines": count, "credits": credits, "debits": debits, "balance": credits - debits,
        "first_date": first, "last_date": last, "needs_opening": needs_opening,
        **exception_counts(account),
        "drift_count": affected, "drift_breaks": gaps, "duplicates": duplicates,
    }


def balance_asof(on, account=None):
    """What the bank itself said the account held, as at `on`.

    Read from the register — the bank's own running-balance column on the last
    line dated on or before `on` — rather than from anything the church has
    computed. When a treasurer asks what was in the account at a month end, the
    answer they want is the bank's, and the register is where the bank's answer
    is kept.

    Returns a dict, always, so a caller can tell the three cases apart without
    guessing from a None:

      * ``balance`` — the figure, or None if the register cannot answer
      * ``as_at``   — the date of the line it came from, which is NOT `on`
                      unless a line happens to fall exactly there
      * ``stale_days`` — how far before `on` that line sits. A balance from
                      three weeks earlier is still the bank's last word, but a
                      treasurer reading a month-end report needs to know it is
                      three weeks old rather than being shown it as though it
                      were the closing position.
      * ``account`` — which account answered

    The register may simply have nothing: an account whose statements carry no
    balance column, or one nobody has imported yet. That is reported rather than
    papered over, because a fabricated bank balance is worse than none — it
    would reconcile against itself and hide the very gap it was invented to fill.
    """
    import datetime as _dt
    from statements.models import BankAccount, StatementLine

    if account is None:
        account = (BankAccount.objects.filter(is_default=True).first()
                   or BankAccount.objects.first())
    if account is None or on is None:
        return {"balance": None, "as_at": None, "stale_days": None,
                "account": account, "reason": "No bank account is set up."}

    line = (StatementLine.objects
            .filter(account=account, date__lte=on, bank_balance__isnull=False)
            .order_by("-date", "-occurred_at", "-id").first())
    if line is None:
        return {"balance": None, "as_at": None, "stale_days": None,
                "account": account,
                "reason": ("The bank register holds no balance on or before "
                           f"{on:%d %b %Y} — either no statement has been "
                           "imported that far back, or this account's "
                           "statements carry no running-balance column.")}
    return {"balance": line.bank_balance, "as_at": line.date,
            "stale_days": (on - line.date).days, "account": account,
            "reason": ""}


def live_balance_asof(on, account=None):
    """What the bank last told us it held, on or before `on`.

    Taken from the events the bank pushes in real time. Every one of them
    carries the account's balance at that moment, so this is the freshest figure
    the church has — usually fresher than the register, which waits on somebody
    importing a statement.

    Returns the same shape as `balance_asof`, plus `cleared`, because booked and
    cleared answer different questions: booked is what the bank has posted,
    cleared is what could be spent today. A report that silently picked one
    would be choosing for the reader.
    """
    from statements.models import BankAccount, BankEvent

    if account is None:
        account = (BankAccount.objects.filter(is_default=True).first()
                   or BankAccount.objects.first())
    if on is None:
        return {"balance": None, "cleared": None, "as_at": None,
                "stale_days": None, "account": account,
                "reason": "No date given."}

    events = BankEvent.objects.filter(balance_at__lte=on,
                                      booked_balance__isnull=False)

    # Narrowing to THIS account's events, which is the whole point and was the
    # bug: this read `account.number`, a field BankAccount has never had (it is
    # `account_number`), so the number it produced was always "" and the filter
    # it guarded never once ran. Every caller got the freshest balance on the
    # feed regardless of which account it asked about — a church with a
    # Development account busier than its Current account saw Development's
    # balance reported as Current's, both on the Bank Position report and
    # pre-filled into a new reconciliation as the figure to reconcile to.
    #
    # Switching the filter on changes what every existing caller sees, so the two
    # cases are treated differently on purpose:
    #
    #  * ONE account configured (the common case). Nothing is narrowed. There is
    #    nowhere else the money could be, so every balance the feed has pushed is
    #    this account's whatever the event happens to quote — and events often
    #    quote a number that Settings does not hold at all, because nobody typed
    #    the account number in. Narrowing here would turn a correct figure into
    #    "no live balance", which is a worse answer, not a safer one.
    #  * SEVERAL accounts configured. An event must be attributed before its
    #    balance can be quoted, so the account number is required and the filter
    #    is strict. An account the feed has said nothing about reports nothing
    #    (below) rather than borrowing its neighbour's figure, because a wrong
    #    balance under the right account's name is exactly what this bug was.
    # "Is there another account its balances could be confused with?" — not
    # "how many rows are in the table". An archived account is not a candidate
    # for the feed's next balance, so a church that closed one and never typed
    # a number into the survivor is still the single-account case and must keep
    # getting its figure; counting rows would have quietly turned that into
    # "no live balance".
    several = (BankAccount.objects.filter(active=True)
               .exclude(pk=account.pk).exists()) if account is not None else False
    if account is not None and several:
        number = (account.account_number or "").strip()
        if not number:
            return {"balance": None, "cleared": None, "as_at": None,
                    "stale_days": None, "account": account,
                    "reason": (f"{account} has no account number set, and there "
                               "is more than one account, so the bank's balances "
                               "cannot be told apart. Set the account number in "
                               "Settings.")}
        events = events.filter(acct_no_q("acct_no", number))
    evt = events.order_by("-balance_at", "-received_at").first()
    if evt is None:
        return {"balance": None, "cleared": None, "as_at": None,
                "stale_days": None, "account": account,
                "reason": ("The bank has pushed no balance for "
                           f"{account} on or before {on:%d %b %Y}."
                           if account is not None else
                           "The bank has pushed no balance on or before "
                           f"{on:%d %b %Y}.")}
    return {"balance": evt.booked_balance, "cleared": evt.cleared_balance,
            "as_at": evt.balance_at,
            "stale_days": (on - evt.balance_at).days,
            "account": account, "reason": ""}
