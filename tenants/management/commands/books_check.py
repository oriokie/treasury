"""The books before and after a switch: trial balance, fund balances and the
latest bank reconciliation, saved and compared line by line.

    manage.py books_check --save /root/kws-before.json            # before
    manage.py church kws books_check --compare /root/kws-before.json   # after

Runs on the current database, so it works the same in single-church mode
and, through `church <code>`, in multi-church mode. --compare exits with an
error if any figure differs.
"""
import datetime as dt
import json
from decimal import Decimal, InvalidOperation


from django.core.management.base import BaseCommand, CommandError


def _last_month_end(today=None):
    today = today or dt.date.today()
    return today.replace(day=1) - dt.timedelta(days=1)


def snapshot(as_of):
    from departments.models import Department
    from ledger.services.posting import trial_balance
    from reports.services.balances import fund_balance
    from statements.models import BankReconciliation

    rows, totals = trial_balance(end=as_of)
    tb = {f"{r['account'].code} {r['account'].name}": [str(r["debit"]), str(r["credit"])]
          for r in rows}
    funds = {}
    for dept in Department.objects.order_by("pk"):
        funds[f"{dept.pk} {dept.name}"] = str(fund_balance(dept, as_of=as_of))
    rec = (BankReconciliation.objects.filter(statement_date__lte=as_of)
           .order_by("-statement_date", "-pk").first())
    reconciliation = None
    if rec is not None:
        reconciliation = {
            "statement_date": rec.statement_date.isoformat(),
            "bank_balance": str(rec.bank_balance),
            "book_balance": str(rec.book_balance),
            "difference": str(rec.difference),
        }
    return {"as_of": as_of.isoformat(),
            "trial_balance": {"rows": tb, "debit": str(totals["debit"]),
                              "credit": str(totals["credit"])},
            "funds": funds, "reconciliation": reconciliation}


def differences(before, after):
    out = []

    def same_amount(path, a, b):
        # Older snapshots stored SQLite sums with extra trailing zeros.
        # Compare monetary strings exactly, without rounding away any drift.
        if not isinstance(a, str) or not isinstance(b, str):
            return False
        if not (path.startswith(("/trial_balance/", "/funds/")) or path in {
                "/reconciliation/bank_balance", "/reconciliation/book_balance",
                "/reconciliation/difference"}):
            return False
        try:
            left, right = Decimal(a), Decimal(b)
            return left.is_finite() and right.is_finite() and left == right
        except InvalidOperation:
            return False

    def cmp(path, a, b):
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                if k not in a or k not in b:
                    out.append((f"{path}/{k}", a.get(k), b.get(k)))
                else:
                    cmp(f"{path}/{k}", a[k], b[k])
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for i, (old, new) in enumerate(zip(a, b)):
                cmp(f"{path}/{i}", old, new)
        elif a != b and not same_amount(path, a, b):
            out.append((path, a, b))
    cmp("", before, after)
    return out


class Command(BaseCommand):
    help = "Save or compare trial balance, fund balances and the last reconciliation."

    def add_arguments(self, parser):
        parser.add_argument("--as-of", help="YYYY-MM-DD (default: end of last month)")
        parser.add_argument("--save", help="Write the figures to this file.")
        parser.add_argument("--compare", help="Compare with figures saved earlier.")

    def handle(self, *args, **o):
        if o["compare"]:
            with open(o["compare"]) as fh:
                before = json.load(fh)
            as_of = dt.date.fromisoformat(before["as_of"])
        else:
            as_of = dt.date.fromisoformat(o["as_of"]) if o["as_of"] else _last_month_end()
        now = snapshot(as_of)
        if o["save"]:
            with open(o["save"], "w") as fh:
                json.dump(now, fh, indent=2, sort_keys=True)
            self.stdout.write(f"Saved the books as at {as_of} to {o['save']}: "
                              f"{len(now['trial_balance']['rows'])} accounts, "
                              f"{len(now['funds'])} funds.")
        if o["compare"]:
            diffs = differences(before, now)
            if diffs:
                for path, a, b in diffs[:200]:
                    self.stderr.write(f"DIFFERENT {path}: before {a} | now {b}")
                raise CommandError(f"{len(diffs)} figure(s) differ.")
            self.stdout.write(self.style.SUCCESS(
                f"The books match as at {as_of}: trial balance, "
                f"{len(now['funds'])} fund balances and the last reconciliation."))
        if not o["save"] and not o["compare"]:
            self.stdout.write(json.dumps(now, indent=2, sort_keys=True))


