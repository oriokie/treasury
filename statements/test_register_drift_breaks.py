"""The register's "does not tally" warning says WHERE the gap is, not just how
many lines sit after it. Rows are anonymised."""
import csv
import io
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase

from core.roles import TREASURER
from statements.models import BankAccount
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
