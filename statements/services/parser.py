"""Statement parsing: read .csv/.xlsx/.xls into normalised rows and parse the
three narration shapes seen on the M-Pesa paybill statement.
"""
import csv
import datetime as dt
import io
import re

from dateutil import parser as dateparser

# --- column detection ------------------------------------------------------
# Map a normalised header token to the canonical field we want.
HEADER_HINTS = {
    "date": "date",
    "transactiondate": "date",
    "valuedate": "date",
    "postingdate": "date",
    "completiontime": "date",
    "narration": "narration",
    "description": "narration",
    "details": "narration",
    "particulars": "narration",
    "debit": "debit",
    "debitamount": "debit",
    "withdrawn": "debit",
    "credit": "credit",
    "creditamount": "credit",
    "paidin": "credit",
    "amount": "amount",
    "balance": "balance",
    "runningbalance": "balance",
    "coreref": "core_ref",
    "corereference": "core_ref",
    "transactionref": "core_ref",
    "reference": "core_ref",
    "channelref": "mpesa_ref",
    "mpesaref": "mpesa_ref",
    "receipt": "receipt",
    "receiptno": "receipt",
    "transactionid": "receipt",
}


def _norm_header(h):
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def _map_columns(headers):
    mapping = {}
    for idx, h in enumerate(headers):
        canon = HEADER_HINTS.get(_norm_header(h))
        if canon and canon not in mapping:
            mapping[canon] = idx
    return mapping


# --- narration parsing -----------------------------------------------------
PHONE_SEG = re.compile(r"(2547\d{8}|2541\d{8})")
# An M-Pesa transaction receipt is a 10-character uppercase code with both
# letters and digits (e.g. UER2Q5NF2W, UC7QM8P5XY). It is the only globally
# unique handle on a payment, so we extract it even when it isn't the first
# segment (bank-channel narrations put a 'NNNNNN:MBANKING' marker first and the
# real receipt second). Requiring a digit avoids matching 10-letter words/names.
MPESA_RCPT = re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])([A-Z0-9]{10})\b")


def parse_narration(narration):
    """Return dict(receipt, reference, phone, name, shape) for the three shapes.

    Shape A (standard):  UER..~441211#tithe~254790301470~MPESAC2B_400222~KEVIN OGEGA
    Shape B ("Other"):   UER..~Other~254716804186~Development200
    Shape C (transfer):  AC0C40FD2E26 EDWIN ORIOKI KENYANSA Grp12dev
    """
    text = (narration or "").strip()
    out = {"receipt": "", "reference": "", "phone": "", "name": "", "shape": ""}
    if not text:
        return out

    if "~" in text:
        parts = [p.strip() for p in text.split("~")]
        second = parts[1] if len(parts) > 1 else ""

        # A paybill narration's reference (the free text after '#', e.g.
        # "expenses12", "Development200") is something the PAYER typed to say
        # what the money is for — never the bank's own transaction receipt. But
        # it can accidentally be 10 characters with both a letter and a digit
        # ("expenses12" is exactly that), which is indistinguishable from a
        # genuine receipt by shape alone. Two different payments that happen to
        # share the same typed reference would then get the SAME "receipt",
        # and since a genuine receipt is treated as globally unique for
        # deduplication, the second payment would be wrongly dropped as a
        # duplicate of the first — real money the register would then deny ever
        # arrived. So the reference text is masked out of the search BEFORE
        # looking for a receipt, and only for this specific shape (paybill#ref):
        # the OTHER narration shape below, where the whole second segment is
        # used as-is, is exactly the shape a genuine receipt can live inside
        # (e.g. "UATKR5A7M8 SDAKAHAWAW 25471****36"), so it is never masked.
        search_text = text
        if "#" in second:
            hashref = second.split("#", 1)[1]
            if hashref.strip():
                search_text = search_text.replace(hashref, " ", 1)

        # prefer the genuine 10-char M-Pesa receipt anywhere in the (masked)
        # narration; fall back to the first segment only when there isn't one.
        rc = MPESA_RCPT.search(search_text.upper())
        out["receipt"] = rc.group(1) if rc else parts[0]
        phone_match = PHONE_SEG.search(text)
        if phone_match:
            out["phone"] = phone_match.group(1)

        if "#" in second:
            # Shape A: paybill#reference
            out["reference"] = second.split("#", 1)[1]
            out["shape"] = "standard"
        elif second.lower() == "other":
            out["shape"] = "other"
            # last segment is a free-text hint, keep as candidate reference
            if parts[-1] and not PHONE_SEG.match(parts[-1]):
                out["reference"] = ""  # unknown -> queue; hint stays in raw_narration
        else:
            out["reference"] = second
            out["shape"] = "standard"

        # name = last segment that isn't the phone or a MPESAC2B marker
        for seg in reversed(parts):
            if seg and not PHONE_SEG.match(seg) and not seg.upper().startswith("MPESAC2B"):
                if seg != out["receipt"] and "#" not in seg and seg.lower() != "other":
                    out["name"] = seg
                    break
        return out

    # Shape C: bank transfer / cheque, space-separated, no '~'
    tokens = text.split()
    out["shape"] = "transfer"
    # Only treat a token as a bank receipt when it's a genuine M-Pesa-style
    # receipt (10-char alphanumeric with a letter and a digit). A cheque
    # narration ("CHQ No.000411", "HENRY CHQ No.000412") has NO such receipt —
    # using its first word ("CHQ", "HENRY") as bank_receipt would make every
    # later cheque collide as a false duplicate. Leaving it empty lets dedup
    # fall back to the unique Core Ref, which every such row carries.
    rc = MPESA_RCPT.search(text.upper())
    out["receipt"] = rc.group(1) if rc else ""
    if tokens:
        # trailing token is a candidate reference (e.g. Grp12dev)
        if len(tokens) >= 2:
            out["reference"] = tokens[-1]
            out["name"] = " ".join(tokens[1:-1]) if len(tokens) > 2 else tokens[0]
        else:
            out["name"] = tokens[0]
    return out


# --- amount / date helpers -------------------------------------------------
def _to_decimal(raw):
    if raw is None:
        return None
    s = re.sub(r"[^\d.\-]", "", str(raw))
    if s in ("", "-", "."):
        return None
    try:
        from decimal import Decimal
        return Decimal(s)
    except Exception:
        return None


# A leading four-digit year makes a date unambiguous: it can only be
# year-month-day. dayfirst must not be applied to it — see _to_date.
_ISO_DATE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})")


def _to_datetime(raw):
    """Return a datetime if the source cell carried a time, else None."""
    if isinstance(raw, dt.datetime):
        return raw
    if not raw:
        return None
    try:
        # Same ISO trap as _to_date: a leading four-digit year is unambiguous,
        # and dayfirst would scramble it. yearfirst tells dateutil so.
        s = str(raw)
        iso = bool(_ISO_DATE.match(s))
        parsed = dateparser.parse(s, dayfirst=not iso, yearfirst=iso)
    except (ValueError, OverflowError):
        return None
    # only treat as a real time if it isn't exactly midnight (date-only sources)
    if parsed and (parsed.hour or parsed.minute or parsed.second):
        return parsed
    return None



def _to_date(raw):
    if isinstance(raw, (dt.date, dt.datetime)):
        return raw.date() if isinstance(raw, dt.datetime) else raw
    if not raw:
        return None

    # ISO first, and NOT via dayfirst. A leading four-digit year makes the rest
    # unambiguous — it can only be year-month-day — but dateutil applies
    # dayfirst to the remaining pair regardless, so "2026-07-01" (1 July) came
    # back as 7 January. Any bank exporting ISO dates was having its statement
    # silently misdated by up to eleven months, in the ledger importer as much
    # as here. dayfirst stays on for everything else, because a Kenyan bank
    # writing "07/01/2026" does mean 7 January.
    m = _ISO_DATE.match(str(raw))
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    try:
        return dateparser.parse(str(raw), dayfirst=True).date()
    except (ValueError, OverflowError):
        return None


# --- readers ---------------------------------------------------------------
def _read_csv(content_bytes):
    text = content_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    return [row for row in reader if any(c.strip() for c in row)]


def _read_xlsx(path):
    import io
    import openpyxl
    src = io.BytesIO(bytes(path)) if isinstance(path, (bytes, bytearray)) else path
    wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
    ws = wb.active
    rows = []
    for r in ws.iter_rows(values_only=True):
        if any(c is not None and str(c).strip() for c in r):
            rows.append(list(r))
    return rows


def _read_xls(path):
    import xlrd
    if isinstance(path, (bytes, bytearray)):
        book = xlrd.open_workbook(file_contents=bytes(path))
    else:
        book = xlrd.open_workbook(path)
    sheet = book.sheet_by_index(0)
    rows = []
    for i in range(sheet.nrows):
        # row_values() loses the date type and returns a serial number.
        # Decode only date cells, using the workbook's 1900 or 1904 epoch.
        rows.append([
            xlrd.xldate_as_datetime(cell.value, book.datemode)
            if cell.ctype == xlrd.XL_CELL_DATE else cell.value
            for cell in sheet.row(i)
        ])
    return rows


def _find_header_row(rows):
    """The statement may have title/preamble rows; find the row that maps best."""
    best_idx, best_map = 0, {}
    for i, row in enumerate(rows[:15]):
        mapping = _map_columns(row)
        if len(mapping) > len(best_map):
            best_idx, best_map = i, mapping
    return best_idx, best_map


def read_rows(path_or_bytes, filename):
    name = filename.lower()
    if name.endswith(".csv"):
        if isinstance(path_or_bytes, (bytes, bytearray)):
            raw = _read_csv(bytes(path_or_bytes))
        else:
            with open(path_or_bytes, "rb") as fh:
                raw = _read_csv(fh.read())
    elif name.endswith(".xlsx"):
        raw = _read_xlsx(path_or_bytes)
    elif name.endswith(".xls"):
        raw = _read_xls(path_or_bytes)
    else:
        raise ValueError("Unsupported file type. Use .csv, .xls or .xlsx.")

    if not raw:
        return []

    hdr_idx, mapping = _find_header_row(raw)
    if not mapping:
        raise ValueError("Could not detect statement columns from the header row.")

    parsed = []
    prev_balance = None
    has_debit_col = "debit" in mapping
    has_balance_col = "balance" in mapping

    for row in raw[hdr_idx + 1:]:
        def cell(field):
            i = mapping.get(field)
            return row[i] if i is not None and i < len(row) else None

        narration = str(cell("narration") or "")
        credit = _to_decimal(cell("credit"))
        debit = _to_decimal(cell("debit"))
        amount = _to_decimal(cell("amount"))
        balance = _to_decimal(cell("balance"))

        if credit is None and debit is None and amount is not None:
            # single signed amount column
            if amount < 0:
                debit, amount = abs(amount), None
            else:
                credit = amount

        # --- DERIVE A DEBIT FROM THE RUNNING BALANCE -------------------------
        #
        # Some banks export NO DEBIT COLUMN AT ALL. A real statement in front of
        # me has:  Posting Date | Value Date | Core Ref | Channel REF |
        # Narration | Credit Amount | Running Balance  — and a cheque payment
        # appears as "Credit Amount = 0.00" with the running balance DROPPING by
        # the amount paid.
        #
        # Every one of those rows was being thrown away by the "nothing moved on
        # this row" guard below. On a single month's statement that silently
        # discarded eight cheques worth 3,061,850 — and, because no debit ever
        # reached the ledger, the debit review queue stayed permanently empty and
        # the cheque auto-clearing that has been built and tested all along had
        # nothing whatever to act on. One bug, three symptoms.
        #
        # The balance column is the bank's own arithmetic. Where it disagrees with
        # a zero in the credit column, it is the balance that is telling the truth.
        #
        # Deliberately conservative: this only fills in a movement the file does
        # not otherwise state. A row whose credit column carries a real figure is
        # taken exactly as given, and a file that has a proper debit column is not
        # touched at all.
        if (not has_debit_col and has_balance_col
                and (debit is None or debit == 0)
                and (credit is None or credit == 0)
                and balance is not None and prev_balance is not None):
            delta = balance - prev_balance
            if delta < 0:
                debit = -delta
            elif delta > 0:
                credit = delta

        if balance is not None:
            prev_balance = balance

        if (credit is None or credit == 0) and (debit is None or debit == 0):
            continue  # nothing moved on this row

        date = _to_date(cell("date"))
        if not date:
            continue
        occurred_at = _to_datetime(cell("date"))

        narr = parse_narration(narration)
        # Some channels (STK push, USSD) put a placeholder like "STKPUSH" in the
        # M-Pesa / channel-ref column instead of the real receipt. The genuine
        # receipt (UF...) is the first segment of the narration. When the column
        # value is one of these placeholders, fall back to the narration receipt
        # so dedup keys stay unique and reconciliation ties out.
        _PLACEHOLDER_REFS = {"STKPUSH", "STK", "USSD", "C2B", "MPESAC2B",
                             "PAYBILL", "MULTI", "OTHER", ""}

        def _real(col_value):
            v = (str(col_value).strip() if col_value else "")
            return "" if v.upper() in _PLACEHOLDER_REFS else v

        mref = _real(cell("mpesa_ref")) or narr["receipt"]
        cref = _real(cell("core_ref")) or narr["receipt"]
        # M-Pesa receipts are canonically uppercase. Normalise the dedup keys to
        # uppercase so deduplication is exact regardless of the database's
        # collation (a case-insensitive collation like latin1_swedish_ci would
        # otherwise merge distinct receipts, or fold case unpredictably).
        cref = (cref or "").upper().strip() or None
        mref = (mref or "").upper().strip() or None
        # The narration's M-Pesa receipt is the canonical dedup key. When there
        # isn't one (bank charges, cheques), fall back to a genuine receipt column
        # if the statement has one, else to the (unique) Core Ref.
        rcpt = (narr["receipt"] or _real(cell("receipt")) or "").upper().strip()
        parsed.append({
            "date": date,
            "balance": balance,   # the bank's own running balance after this row
            "occurred_at": occurred_at,
            "credit": credit or None,
            "debit": debit or None,
            "core_ref": cref,
            "mpesa_ref": mref,
            "receipt": rcpt,
            "reference": narr["reference"],
            "phone": narr["phone"],
            "name": narr["name"],
            "raw_narration": str(narration).strip(),
            "shape": narr["shape"],
        })
    return parsed
