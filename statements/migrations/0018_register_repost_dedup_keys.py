"""Re-key register lines that are a bank's own re-post of an M-Pesa payment.

The register keyed every line carrying an M-Pesa receipt on that receipt
alone. But the bank also posts a payment under its own reference after the
fact (`774310:MBANKING~<receipt> …~E CHANNELS~ENOV3`, Channel REF SFI…), and
takes a wrong one back the same way (`…~DEBT3`). Each of those moves money, yet
keyed on the receipt alone the second credit for one receipt looked like the
first imported twice and was dropped, leaving the register short of the bank.

`dedup_key` now folds such a line's own Channel REF into the key
(`<receipt>~<channel ref>`). This migration rewrites the lines already held, so
a re-import matches them on the new key and adds only the line that was
dropped. Only lines whose Channel REF differs from the receipt and is not
itself a receipt are touched — ordinary C2B lines keep their key.

Batched, non-atomic and resumable, like 0014.
"""
import re

from django.db import migrations, transaction


_MPESA_RECEIPT_RE = re.compile(r"^(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10}$")
BATCH = 500


def _is_mpesa_receipt(v):
    return bool(v and _MPESA_RECEIPT_RE.match(v))


def _new_key(line):
    """statements.services.register.dedup_key for a receipt line, from the
    line's own stored fields; None when the line keeps its key."""
    rcpt = (line.receipt or "").strip().upper()
    chan = (line.mpesa_ref or "").strip().upper()
    if not _is_mpesa_receipt(rcpt) or not chan or chan == rcpt \
            or _is_mpesa_receipt(chan):
        return None
    key = f"{rcpt}~{chan}"
    is_debit = bool(line.debit and line.debit != 0)
    return (f"{key}|D" if is_debit else key)[:80]


def forwards(apps, schema_editor):
    StatementLine = apps.get_model("statements", "StatementLine")
    db = schema_editor.connection.alias
    qs = (StatementLine.objects.using(db)
          .exclude(receipt="").exclude(mpesa_ref="")
          .only("id", "account_id", "receipt", "mpesa_ref", "debit", "dedup_key")
          .order_by("account_id", "id"))
    taken = {}
    batch, updated = [], 0
    for line in qs.iterator(chunk_size=BATCH):
        new_key = _new_key(line)
        if not new_key or new_key == line.dedup_key:
            continue
        keys = taken.get(line.account_id)
        if keys is None:
            keys = taken[line.account_id] = set(
                StatementLine.objects.using(db)
                .filter(account_id=line.account_id)
                .values_list("dedup_key", flat=True))
        if new_key in keys:
            continue
        keys.discard(line.dedup_key)
        keys.add(new_key)
        line.dedup_key = new_key
        batch.append(line)
        if len(batch) >= BATCH:
            updated += _flush(StatementLine, db, batch)
            batch = []
    if batch:
        updated += _flush(StatementLine, db, batch)
    print(f"\n  register_repost_dedup_keys: {updated} line(s) re-keyed\n")


def _flush(StatementLine, db, batch):
    with transaction.atomic(using=db):
        StatementLine.objects.using(db).bulk_update(
            batch, ["dedup_key"], batch_size=200)
    return len(batch)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("statements", "0017_daraja_labels_and_pending_stk_giver")]
    operations = [migrations.RunPython(forwards,
                                   migrations.RunPython.noop)]
