"""A bank re-post of an M-Pesa payment, and its reversal, against a real
December statement. Receipts, references and names are made up; only the
SHAPE of each bank line is kept.

The bank posts a payment under its own reference after the fact, quoting the
M-Pesa receipt in the narration, and takes a wrong one back the same way:

  case A (a payment the C2B channel missed, posted, undone, posted again):
    764131:MBANKING~UKA0000001 …~E CHANNELS~DEBT3  SFIAAAAAAAAAAAAAAAA1  2,000 Dr
    764131:MBANKING~UKA0000001 …~E CHANNELS~ENOV3  SFIAAAAAAAAAAAAAAAA1  2,000 Cr
    764324:MBANKING~UKA0000001 …~E CHANNELS~ENOV3  SFIAAAAAAAAAAAAAAAA2  2,000 Cr

  case B (a C2B gift the bank credited a second time, then took back):
    ULB0000002~441211#tith~2547…~MPESAC2B_400222~GIVER  ULB0000002  100 Cr
    774310:MBANKING~ULB0000002 …~E CHANNELS~ENOV3  SFIBBBBBBBBBBBBBBBB1  100 Cr
    774787:MBANKING~ULB0000002 …~E CHANNELS~DEBT3  SFIBBBBBBBBBBBBBBBB2  100 Dr

Every one of those lines moved money. Keyed on the receipt alone, the second
credit of each case was taken for the first imported twice and dropped, so the
register fell 2,000 and then 100 short of the bank.
"""
import importlib
from types import SimpleNamespace
from decimal import Decimal

from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase

from core.models import SiteConfig
from departments.models import Department
from giving.models import AllocationRule, Transaction
from statements.models import BankAccount, StatementImport
from statements.models_register import StatementLine
from statements.services import register as reg
from statements.services.importer import _reversal_row_pair_list, run_import
from statements.services.parser import read_rows

HDR = ("Posting Date,Value Date,Narration,Channel REF,"
       "Debit Amount,Credit Amount,Running Balance\n")


def line(date, narr, ref, debit, credit, bal):
    return f"{date},{date},{narr},{ref},{debit},{credit},{bal}\n"


def mb(seq, rcpt, code):
    return f"{seq}:MBANKING~{rcpt} 441211#tith           ~E CHANNELS~{code}  "


def c2b(rcpt, name="TEST GIVER"):
    return f"{rcpt}~441211#tithe~254700000001~MPESAC2B_400222~{name}  "


ROWS = [
    line("01-12-2026", c2b("ULA0000009"), "ULA0000009", "0.00", "500.00", "1500.00"),
    line("01-12-2026", mb(764131, "UKA0000001", "DEBT3"), "SFIAAAAAAAAAAAAAAAA1",
         "2000.00", "0.00", "-500.00"),
    line("01-12-2026", mb(764131, "UKA0000001", "ENOV3"), "SFIAAAAAAAAAAAAAAAA1",
         "0.00", "2000.00", "1500.00"),
    line("01-12-2026", c2b("ULA0000010"), "ULA0000010", "0.00", "150.00", "1650.00"),
    line("01-12-2026", mb(764324, "UKA0000001", "ENOV3"), "SFIAAAAAAAAAAAAAAAA2",
         "0.00", "2000.00", "3650.00"),
    line("01-12-2026", c2b("ULA0000011"), "ULA0000011", "0.00", "500.00", "4150.00"),
    line("12-12-2026", c2b("ULB0000002", "NANCY GIVER"), "ULB0000002",
         "0.00", "100.00", "4250.00"),
    line("12-12-2026", c2b("ULB0000003"), "ULB0000003", "0.00", "150.00", "4400.00"),
    line("12-12-2026", mb(774310, "ULB0000002", "ENOV3"), "SFIBBBBBBBBBBBBBBBB1",
         "0.00", "100.00", "4500.00"),
    line("12-12-2026", c2b("ULB0000004"), "ULB0000004", "0.00", "200.00", "4700.00"),
    line("14-12-2026", mb(774787, "ULB0000002", "DEBT3"), "SFIBBBBBBBBBBBBBBBB2",
         "100.00", "0.00", "4600.00"),
]
FILE = (HDR + "".join(ROWS)).encode()


class RepostKeyTests(TestCase):
    def setUp(self):
        self.rows = read_rows(FILE, "s.csv")

    def test_every_line_keys_apart(self):
        keys = [reg.dedup_key(r) for r in self.rows]
        self.assertEqual(len(set(keys)), len(keys))

    def test_ordinary_c2b_line_keeps_its_receipt_key(self):
        self.assertEqual(reg.dedup_key(self.rows[0]), "ULA0000009")

    def test_legacy_key_of_a_repost_is_not_the_bare_receipt(self):
        """import_file accepts a match on the legacy key too; a bare receipt
        there would make the re-post match the member's own C2B line."""
        repost = self.rows[8]
        self.assertNotIn("ULB0000002", reg.dedup_keys(repost))


class RegisterRepostTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="t_repost")
        self.account = BankAccount.objects.create(name="Main",
                                                  account_number="0009")

    def _import(self):
        return reg.import_file(self.account, path_or_bytes=FILE,
                               filename="s.csv", user=self.user)

    def test_every_line_reaches_the_register_and_it_tallies(self):
        imp = self._import()
        self.assertEqual(imp.lines_added, len(ROWS))
        self.assertEqual(imp.duplicates_skipped, 0)
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)

    def test_reimport_adds_nothing(self):
        self._import()
        again = self._import()
        self.assertEqual(again.lines_added, 0)
        self.assertEqual(again.duplicates_skipped, len(ROWS))

    def test_a_register_keyed_the_old_way_heals_on_reimport(self):
        """Lines already held under the receipt-only key: the migration
        re-keys them, and re-importing the month adds just the two lines the
        register dropped, after which it tallies."""
        self._import()
        dropped = StatementLine.objects.filter(
            account=self.account,
            mpesa_ref__in=["SFIAAAAAAAAAAAAAAAA2", "SFIBBBBBBBBBBBBBBBB1"])
        self.assertEqual(dropped.count(), 2)
        dropped.delete()
        for ln in StatementLine.objects.filter(account=self.account):
            rcpt = ln.receipt.upper()
            ln.dedup_key = f"{rcpt}|D" if ln.debit else rcpt
            ln.save(update_fields=["dedup_key"])
        self.assertEqual(reg.drift_breaks(self.account)["count"], 2)

        mig = importlib.import_module(
            "statements.migrations.0018_register_repost_dedup_keys")
        editor = SimpleNamespace(connection=connection)
        mig.forwards(django_apps, editor)

        again = self._import()
        self.assertEqual(again.lines_added, 2)
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)


class RepostPairingTests(TestCase):
    def setUp(self):
        self.rows = read_rows(FILE, "s.csv")

    def _pairs(self):
        return {frozenset(p) for p in _reversal_row_pair_list(self.rows)}

    def test_debit_pairs_with_the_credit_posted_under_its_own_reference(self):
        self.assertIn(frozenset((1, 2)), self._pairs())

    def test_debit_undoes_the_banks_repost_not_the_members_own_gift(self):
        self.assertIn(frozenset((8, 10)), self._pairs())
        self.assertFalse(any(6 in p for p in self._pairs()))


class RepostIncomeTests(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_import_confirmation = False
        cfg.save()
        tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        for ref in ("tithe", "tith"):
            AllocationRule.objects.create(reference=ref, department=tithe,
                                          source="SEED", match_type="EXACT")
        BankAccount.objects.create(name="Main", account_number="0009",
                                   is_default=True)
        self.user = User.objects.create(username="t_repost_inc")
        i = StatementImport.objects.create(uploaded_by=self.user,
                                           filename="s.csv")
        run_import(i, FILE, "s.csv")

    def _active_credits(self, rcpt):
        return Transaction.objects.filter(
            bank_receipt=rcpt, direction=Transaction.Direction.CREDIT,
            is_reversed=False, is_reversal=False)

    def test_each_payment_is_income_once(self):
        self.assertEqual(self._active_credits("UKA0000001").count(), 1)
        self.assertEqual(self._active_credits("ULB0000002").count(), 1)

    def test_the_gift_kept_is_the_members_own_c2b_line(self):
        t = self._active_credits("ULB0000002").get()
        self.assertEqual(t.mpesa_ref.upper(), "ULB0000002")
        self.assertEqual(t.amount, Decimal("100.00"))


NO_CHAN_HDR = ("Posting Date,Value Date,Narration,"
               "Debit Amount,Credit Amount,Running Balance\n")


def _no_channel_layout(rows):
    """The same lines from a layout that does not print the Channel REF."""
    out = []
    for r in rows:
        d, v, narr, _ref, dr, cr, bal = r.rstrip("\n").split(",")
        out.append(f"{d},{v},{narr},{dr},{cr},{bal}\n")
    return (NO_CHAN_HDR + "".join(out)).encode()


class RepostAcrossLayoutsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="t_layouts")
        self.account = BankAccount.objects.create(name="Main",
                                                  account_number="0010")

    def _import(self, data):
        return reg.import_file(self.account, path_or_bytes=data,
                               filename="s.csv", user=self.user)

    def test_same_month_in_the_other_layout_adds_nothing(self):
        self._import(FILE)
        again = self._import(_no_channel_layout(ROWS))
        self.assertEqual(again.lines_added, 0)
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)

    def test_and_the_other_way_round_adds_only_what_that_layout_could_not_hold(self):
        """Without a Channel REF the two re-posts of one receipt cannot be told
        apart, so that layout holds one of each; the full layout adds the
        other two and nothing it already holds."""
        self._import(_no_channel_layout(ROWS))
        again = self._import(FILE)
        self.assertEqual(again.lines_added, 2)
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)


class _Ln:
    def __init__(self, i, amt, bal):
        import datetime as dt
        self.id, self.date, self.occurred_at = i, dt.date(2026, 12, 1), None
        self.signed_amount, self.bank_balance = Decimal(amt), Decimal(bal)


class BankOrderTests(TestCase):
    def test_a_backfilled_line_takes_its_place_in_the_day(self):
        lines = [_Ln(1, 100, 100), _Ln(2, 30, 180), _Ln(3, 50, 150)]
        self.assertEqual([ln.id for ln in reg._in_bank_order(lines, Decimal(0))],
                         [1, 3, 2])

    def test_a_real_gap_keeps_its_place_and_size(self):
        """A 50 credit is missing between the first two lines. Moving the 30
        credit forward would fit one balance but misstate the gap."""
        lines = [_Ln(1, 100, 100), _Ln(2, 20, 170), _Ln(3, -70, 100),
                 _Ln(4, 30, 130)]
        self.assertEqual([ln.id for ln in reg._in_bank_order(lines, Decimal(0))],
                         [1, 2, 3, 4])
