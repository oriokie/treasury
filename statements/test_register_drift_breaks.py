"""The register's "does not tally" warning says WHERE the gap is, not just how
many lines sit after it. Rows are anonymised."""
import csv
import io
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase

from core.roles import TREASURER
from statements.models import BankAccount
from statements.models_register import StatementLine
from statements.services import register as reg


def _csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Narration", "Credit", "Debit", "Balance"])
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


def g(day, rcpt, amt, bal):
    return [f"2026-11-{day:02d}", f"{rcpt}~441211#tithe~254700000000~MPESAC2B~GIVER",
            str(amt), "", str(bal)]


class DriftBreakTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("t_drift", password="x")
        self.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.account = BankAccount.objects.create(name="Main", account_number="0009")

    def _import(self, rows):
        return reg.import_file(self.account, path_or_bytes=_csv(rows),
                               filename="s.csv", user=self.user)

    def test_one_missing_line_is_one_break_not_every_line_after_it(self):
        # the bank's 3 Nov line (500, balance 2000) never reached the register
        self._import([g(1, "UKD0000001", 1000, 1000), g(2, "UKD0000002", 500, 1500),
                      g(4, "UKD0000004", 200, 2200), g(5, "UKD0000005", 300, 2500),
                      g(6, "UKD0000006", 100, 2600)])
        self.assertEqual(len(reg.balance_drift(self.account)), 3)
        b = reg.drift_breaks(self.account)
        self.assertEqual(b["count"], 1)
        self.assertEqual(b["breaks"][0]["amount"], Decimal("500"))
        self.assertTrue(b["breaks"][0]["short"])
        self.assertEqual(b["breaks"][0]["line"].receipt, "UKD0000004")
        self.assertEqual(b["breaks"][0]["after"].receipt, "UKD0000002")

    def test_a_tallying_register_has_no_breaks(self):
        self._import([g(1, "UKD0000001", 1000, 1000), g(2, "UKD0000002", 500, 1500)])
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)

    def test_page_names_the_gap(self):
        self._import([g(1, "UKD0000001", 1000, 1000), g(2, "UKD0000002", 500, 1500),
                      g(4, "UKD0000004", 200, 2200)])
        self.client.force_login(self.user)
        r = self.client.get(f"/bank-register/?account={self.account.id}&start=&end=")
        self.assertContains(r, "does not tally with the bank")
        self.assertContains(r, "now")
        self.assertContains(r, "short of the bank")

    def test_a_gap_that_closes_is_reported_as_tallying_again(self):
        # 3 Nov missing (500), then the bank's balance on 5 Nov already
        # excludes it again (the 500 came back out) — the register tallies
        self._import([g(1, "UKD0000001", 1000, 1000), g(2, "UKD0000002", 500, 1500),
                      g(4, "UKD0000004", 200, 2200), g(5, "UKD0000005", 300, 2000)])
        b = reg.drift_breaks(self.account)
        self.assertEqual(b["count"], 2)
        self.assertTrue(b["breaks"][1]["tallies"])
        self.assertEqual(b["final_drift"], Decimal("0"))


HDR2 = ("Posting Date,Value Date,Narration,Channel REF,Core Ref,"
        "Debit Amount,Credit Amount,Running Balance\n")


def row(day, narr, chan, core, debit, credit, bal):
    return (f'{day:02d}-11-2026,{day:02d}-11-2026,{narr},{chan},{core},'
            f'"{debit}","{credit}","{bal}"\n')


class ChequeUploadedTwiceTests(TestCase):
    """An early-month statement, then the full month in another layout: the
    cheque's narration differs, so its reference key differs, and it used to
    be added again — KES 1,261,005 of cheques counted twice in the November
    register. Rows anonymised."""

    def setUp(self):
        self.user = User.objects.create_user("t_dup", password="x")
        self.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.account = BankAccount.objects.create(name="Main", account_number="0010")

    def _up(self, body):
        return reg.import_file(self.account, path_or_bytes=(HDR2 + body).encode(),
                               filename="s.csv", user=self.user)

    PART = (row(1, "UKP0000001~441211#tithe~254700000001~MPESAC2B_400222~A", "UKP0000001",
                "CB0000001261101", "0.00", "1000.00", "201000.00")
            + row(2, "CHQ No.000442", "SYBTEST0001", "CB0000002261102",
                  "100000.00", "0.00", "101000.00"))
    FULL = (row(1, "UKP0000001~441211#tithe~254700000001~MPESAC2B_400222~A", "UKP0000001",
                "CB0000001261101", "0.00", "1,000.00", "201,000.00")
            + row(2, "TREASURER CHQ No.000442", "SYBTEST0001", "CB0000002261102",
                  "100,000.00", "0.00", "101,000.00")
            + row(2, "UKP0000003~441211#tithe~254700000003~MPESAC2B_400222~C", "UKP0000003",
                  "CB0000003261102", "0.00", "500.00", "101,500.00"))

    def test_the_cheque_is_not_added_again_from_the_second_upload(self):
        self._up(self.PART)
        imp = self._up(self.FULL)
        self.assertEqual(imp.lines_added, 1)
        self.assertEqual(imp.duplicates_skipped, 2)
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)

    def test_two_identical_charges_in_one_file_still_both_count(self):
        body = (row(3, "EXCISE DUTY", "J1", "CB0000009261103", "300.00", "0.00", "700.00")
                + row(3, "EXCISE DUTY ", "J1", "CB0000009261103", "300.00", "0.00", "400.00"))
        reg.import_file(self.account, path_or_bytes=(HDR2 + "".join(
            [row(3, "OPEN", "", "", "0.00", "1000.00", "1000.00")]) + body).encode(),
            filename="a.csv", user=self.user)
        again = self._up(body)
        self.assertEqual(again.lines_added, 0)

    def test_existing_duplicates_are_listed_and_removed(self):
        self._up(self.PART)
        # the state the live register is in: the cheque added again by an
        # upload made before this fix
        first = StatementLine.objects.get(core_ref="CB0000002261102")
        StatementLine.objects.create(
            account=self.account, imported_in=None, date=first.date,
            debit=first.debit, bank_balance=first.bank_balance,
            core_ref=first.core_ref, mpesa_ref=first.mpesa_ref,
            raw_narration="TREASURER CHQ No.000442", dedup_key="OTHER-FORMAT-KEY")
        self.assertEqual(reg.drift_breaks(self.account)["count"], 1)
        dups = reg.duplicate_lines(self.account)
        self.assertEqual([d.raw_narration for d in dups], ["TREASURER CHQ No.000442"])
        self.client.force_login(self.user)
        page = self.client.get(f"/bank-register/?account={self.account.id}&start=&end=")
        self.assertContains(page, "in the register twice")
        self.client.post("/bank-register/", {"account": self.account.id,
                                             "action": "remove_duplicates"})
        self.assertEqual(StatementLine.objects.filter(core_ref="CB0000002261102").count(), 1)
        self.assertEqual(reg.drift_breaks(self.account)["count"], 0)
        self.assertEqual(reg.duplicate_lines(self.account), [])

    def test_a_different_charge_under_the_same_reference_is_still_added(self):
        one = row(3, "EXCISE DUTY", "J1", "CB0000009261103", "300.00", "0.00", "700.00")
        other = row(3, "OTHER DUTY", "J1", "CB0000009261103", "300.00", "0.00", "400.00")
        self._up(one)
        again = self._up(one + other)
        self.assertEqual(again.lines_added, 1)
        self.assertEqual(reg.duplicate_lines(self.account), [])
