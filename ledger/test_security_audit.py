"""Regression: the manual journal entry form must never crash on malformed
input (a line with both a debit and a credit) now that the posting engine
validates and raises on an unbalanced/malformed entry."""
import datetime as dt
from decimal import Decimal
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from ledger.services.posting import ensure_chart, _acct
from ledger.models import Account


def _tr():
    u = User.objects.create_user("tr_ledger_sec", password="x", is_superuser=True)
    u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
    return u


class ManualJournalValidationTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr()
        self.c = Client(); self.c.force_login(self.tr)

    def test_line_with_both_debit_and_credit_rejected_gracefully(self):
        cash = Account.objects.get(system_key="CASH")
        inc = Account.objects.get(system_key="INC_OFFERINGS")
        r = self.c.post("/ledger/journal/new/", {
            "date": "2026-06-01", "memo": "bad line",
            "account": [str(cash.id), str(inc.id)],
            "dept": ["", ""],
            "debit": ["100", "0"],
            "credit": ["100", "100"],   # first line has both debit and credit
        })
        self.assertIn(r.status_code, (200, 302))
        from ledger.models import JournalEntry
        self.assertFalse(JournalEntry.objects.filter(source_type="manual",
                                                      memo="bad line").exists())

    def test_valid_manual_entry_still_posts(self):
        cash = Account.objects.get(system_key="CASH")
        inc = Account.objects.get(system_key="INC_OFFERINGS")
        self.c.post("/ledger/journal/new/", {
            "date": "2026-06-01", "memo": "good entry",
            "account": [str(cash.id), str(inc.id)],
            "dept": ["", ""],
            "debit": ["100", "0"],
            "credit": ["0", "100"],
        })
        from ledger.models import JournalEntry
        je = JournalEntry.objects.filter(source_type="manual", memo="good entry").first()
        self.assertIsNotNone(je)
        self.assertIsNotNone(je.number)


class ManualJournalIntegrityTests(TestCase):
    """An invalid row must reject the entire journal, never just that row."""

    def setUp(self):
        from departments.models import Department
        from ledger.models import JournalEntry
        ensure_chart()
        self.tr = _tr()
        self.c = Client()
        self.c.force_login(self.tr)
        self.cash = _acct("CASH")
        self.inc = _acct("INC_OFFERINGS")
        self.fund = Department.objects.create(name="Journal fund", fund_type="LOCAL")
        self.base = {
            "date": "2026-06-01", "memo": "validation test",
            "account": [str(self.cash.pk), str(self.inc.pk)],
            "dept": [str(self.fund.pk), ""],
            "debit": ["100", "0"], "credit": ["0", "100"],
        }

    def _reject(self, **changes):
        from ledger.models import JournalEntry
        r = self.c.post("/ledger/journal/new/", {**self.base, **changes})
        self.assertRedirects(r, "/ledger/journal/new/", fetch_redirect_response=False)
        self.assertFalse(JournalEntry.objects.filter(source_type="manual").exists())

    def test_invalid_money_rejects_whole_journal(self):
        for value in ("bogus", "NaN", "sNaN", "Infinity", "-100", "0.001",
                      "1000000000000.00", "1e1000"):
            with self.subTest(value=value):
                self._reject(debit=[value, "0"], credit=["0", value])

    def test_invalid_row_is_not_silently_discarded(self):
        self._reject(account=[*self.base["account"], ""],
                     dept=["", "", ""], debit=["100", "0", "10"],
                     credit=["0", "100", "0"])
        self._reject(account=[*self.base["account"], "999999"],
                     dept=["", "", ""], debit=["100", "0", "10"],
                     credit=["0", "100", "0"])
        self._reject(account=[*self.base["account"], str(self.cash.pk)],
                     dept=["", "", ""], debit=["100", "0", "malformed"],
                     credit=["0", "100", "0"])

    def test_malformed_foreign_keys_are_handled(self):
        self._reject(account=["invalid", str(self.inc.pk)])
        self._reject(dept=["invalid", ""])
        self._reject(dept=["999999", ""])

    def test_mismatched_rows_rejected(self):
        self._reject(debit=["100", "0", "20"])
        self._reject(dept=[""])

    def test_balanced_entry_posts_exact_cents_and_fund(self):
        from ledger.models import JournalEntry
        r = self.c.post("/ledger/journal/new/", {
            **self.base, "debit": ["100.01", ""], "credit": ["", "100.01"],
        })
        self.assertRedirects(r, "/ledger/journal/", fetch_redirect_response=False)
        je = JournalEntry.objects.get(source_type="manual")
        dr, cr = je.lines.all()
        self.assertEqual(dr.debit, Decimal("100.01"))
        self.assertEqual(cr.credit, Decimal("100.01"))
        self.assertEqual(dr.department, self.fund)


class PostingIntegrityTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.cash = _acct("CASH")
        self.inc = _acct("INC_OFFERINGS")

    def test_rejects_fractional_cents_before_rounding(self):
        from ledger.services.posting import _entry, UnbalancedEntryError
        from ledger.models import JournalEntry
        with self.assertRaises(UnbalancedEntryError):
            _entry(dt.date(2026, 6, 1), "fractional", "manual", None, [
                (self.cash, Decimal("0.006"), Decimal(0)),
                (self.cash, Decimal("0.006"), Decimal(0)),
                (self.inc, Decimal(0), Decimal("0.012")),
            ])
        self.assertFalse(JournalEntry.objects.filter(source_type="manual").exists())

    def test_line_insert_failure_rolls_back_header(self):
        from unittest.mock import patch
        from ledger.services.posting import _entry
        from ledger.models import JournalEntry, JournalLine, JournalSequence
        with patch.object(JournalLine.objects, "bulk_create", side_effect=RuntimeError("insert failed")):
            with self.assertRaises(RuntimeError):
                _entry(dt.date(2026, 6, 1), "header", "manual", None, [
                    (self.cash, Decimal(1), Decimal(0)),
                    (self.inc, Decimal(0), Decimal(1)),
                ])
        self.assertFalse(JournalEntry.objects.filter(source_type="manual").exists())
        self.assertFalse(JournalSequence.objects.filter(year=2026).exists())

    def test_persisted_cent_aggregates_do_not_trigger_fractional_posting_failure(self):
        from ledger.services.posting import _entry, trial_balance, accounting_equation, post_asset_opening
        from ledger.models import JournalEntry
        # SQLite sums this repeated binary floating-point penny value with
        # tiny numerical noise. The stored monetary lines are exact cents.
        asset = _acct("FIXED_ASSETS")
        _entry(dt.date(dt.date.today().year, 1, 1), "legacy cost", "manual", None,
               [(asset, Decimal("0.10"), Decimal(0))] * 1000
               + [(self.inc, Decimal(0), Decimal("100"))])
        _, totals = trial_balance()
        self.assertEqual(totals["debit"], Decimal("100"))
        self.assertEqual(totals["credit"], Decimal("100"))
        self.assertTrue(accounting_equation()["balanced"])
        # With no asset register rows, the opening adjustment must offset the
        # 100 legacy cost, not attempt to persist a fractional-cent delta.
        post_asset_opening()
        opening = JournalEntry.objects.get(source_type="asset_opening")
        self.assertEqual(opening.lines.get(account=asset).credit, Decimal("100"))

    def test_failed_bulk_pair_repost_rolls_back_all_original_postings(self):
        from unittest.mock import patch
        from departments.models import Department
        from giving.models import Transaction
        from ledger.models import JournalEntry, JournalLine, JournalSequence
        from ledger.services.posting import repost_transactions

        fund = Department.objects.create(name="Pair rollback fund", fund_type="LOCAL")
        receipts = [
            Transaction.objects.create(
                date=dt.date(2026, 6, 1), amount=Decimal("20"),
                channel="CASH", direction="CREDIT", department=fund,
                confirmed=True, allocation_status="MANUAL")
            for _ in range(2)
        ]
        entries = JournalEntry.objects.filter(
            source_type="transaction", source_id__in=[receipt.pk for receipt in receipts])
        before = list(entries.order_by("pk").values_list("pk", "number"))
        before_number = JournalSequence.objects.get(year=2026).last_number
        original_insert = JournalLine.objects.bulk_create
        inserts = 0

        def fail_second_insert(lines, *args, **kwargs):
            nonlocal inserts
            inserts += 1
            if inserts == 2:
                raise RuntimeError("second pair insert failed")
            return original_insert(lines, *args, **kwargs)

        with patch.object(JournalLine.objects, "bulk_create", side_effect=fail_second_insert):
            with self.assertRaisesRegex(RuntimeError, "second pair"):
                repost_transactions(receipts)
        self.assertEqual(inserts, 2)
        # Batch-level rollback preserves every old entry, including the one
        # already replaced before the failure. The outer transaction remains
        # usable, and no voucher number is consumed by the partial repost.
        self.assertEqual(list(entries.order_by("pk").values_list("pk", "number")), before)
        self.assertEqual(JournalLine.objects.filter(entry__in=entries).count(), 4)
        self.assertEqual(JournalSequence.objects.get(year=2026).last_number, before_number)
