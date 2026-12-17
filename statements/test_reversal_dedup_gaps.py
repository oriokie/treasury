"""Reversal and duplicate gaps found against a real month's statement.

All rows below are anonymised: names, phones, receipts and references are made
up, and only the SHAPE of each bank line is kept.

1. A mobile-banking batch puts several gifts under one Core Ref; two of them
   can be the same amount. Each has its own M-Pesa receipt, so none of them is
   a duplicate of another.
2. A reversal may quote the M-Pesa receipt of the gift it undoes. A receipt
   match in the OTHER direction is not a duplicate.
3. On the live feed, a reversal may reuse the TransactionId of the entry it
   undoes, with the opposite EventType.
4. A gift reversed in the next month's statement pairs with the earlier
   statement's entry.
5. A reversal that quotes nothing but a keyword pairs only when exactly one
   entry fits.
6. The feed spells a Core Ref CB0000123_19112026; the statement spells the same
   entry CB0000123261119. A cheque that arrived on the feed is not posted again
   by the statement.
"""
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import Client, TestCase

from core.models import SiteConfig
from departments.models import Department
from giving.models import AllocationRule, Transaction
from statements.models import BankAccount, StatementImport
from statements.services.importer import _reversal_row_pairs, run_import
from statements.services.register import core_ref_variants

HDR = ("Posting Date,Value Date,Narration,Channel REF,Core Ref,"
       "Debit Amount,Credit Amount,Running Balance\n")


def gift(date, rcpt, amount, bal, core, ref="tithe", phone="254700000001",
         name="TEST GIVER"):
    return (f"{date},{date},{rcpt}~441211#{ref}~{phone}~MPESAC2B_400222~{name}  ,"
            f"{rcpt},{core},0.00,{amount},{bal}\n")


class _Base(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.bank_feed_enabled = True
        cfg.bank_feed_auth_mode = SiteConfig.BankFeedAuth.TOKEN
        cfg.bank_feed_token = "t"
        cfg.require_import_confirmation = False
        cfg.save()
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        AllocationRule.objects.create(reference="tithe", department=self.tithe,
                                      source="SEED", match_type="EXACT")
        self.account = BankAccount.objects.create(
            name="Main", account_number="01100000000000", is_default=True)
        self.user = User.objects.create(username="treasurer")

    def imp(self, body):
        i = StatementImport.objects.create(uploaded_by=self.user, filename="s.csv")
        run_import(i, (HDR + body).encode(), "s.csv")
        i.refresh_from_db()
        return i

    def post(self, **over):
        p = {"AcctNo": "01100000000000", "Currency": "KES",
             "PostingDate": "2026-11-30", "ValueDate": "2026-11-30",
             "TransactionDate": "2026-11-30"}
        p.update(over)
        r = Client().post("/api/bank/cbs-events/", data=json.dumps(p),
                          content_type="application/json",
                          HTTP_AUTHORIZATION="Bearer t")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["Message"]

    def credits(self):
        return Transaction.objects.filter(direction=Transaction.Direction.CREDIT)


class BatchedGiftsTests(_Base):
    BATCH = (
        "30-11-2026,30-11-2026,762592:MBANKING~UKT0000001 441211#AYPF_G3 25~E CHANNELS~ENOV3  ,SFI00TESTBATCH01,S00000001261130,0.00,200.00,1200.00\n"
        "30-11-2026,30-11-2026,762592:MBANKING~UKT0000002 441211#AYPF_G5 07~E CHANNELS~ENOV3  ,SFI00TESTBATCH01,S00000001261130,0.00,200.00,1400.00\n"
        "30-11-2026,30-11-2026,762592:MBANKING~UKT0000003 441211#AYPFCM 25~E CHANNELS~ENOV3  ,SFI00TESTBATCH01,S00000001261130,0.00,200.00,1600.00\n"
        "30-11-2026,30-11-2026,762592:MBANKING~UKT0000004 441211#AYPF_G4 25~E CHANNELS~ENOV3  ,SFI00TESTBATCH01,S00000001261130,0.00,500.00,2100.00\n")

    def test_every_gift_in_a_shared_core_ref_batch_is_kept(self):
        i = self.imp(self.BATCH)
        self.assertEqual(i.duplicates_skipped, 0)
        self.assertEqual(self.credits().count(), 4)
        self.assertEqual(self.credits().aggregate(s=Sum("amount"))["s"],
                         Decimal("1100"))

    def test_reimporting_the_batch_adds_nothing(self):
        self.imp(self.BATCH)
        again = self.imp(self.BATCH)
        self.assertEqual(again.duplicates_skipped, 4)
        self.assertEqual(self.credits().count(), 4)


class FeedReversalTests(_Base):
    def _gift(self, txn_id="CB0000001_30112026", rcpt="UKF0000001"):
        self.post(TransactionId=txn_id, EventType="CREDIT", Amount="500",
                  PaymentRef="p1",
                  Narration=f"{rcpt}~441211#tithe~254700000001~MPESAC2B_400222~TEST GIVER")

    def test_reversal_quoting_the_gifts_receipt_is_paired_not_dropped(self):
        self._gift()
        msg = self.post(TransactionId="CB0000002_01122026", EventType="DEBIT",
                        Amount="500", PaymentRef="p2", TransactionDate="2026-12-01",
                        Narration="UKF0000001~441211#tithe~254700000001~MPESAC2B_400222~TEST GIVER")
        self.assertNotEqual(msg, "Already received.")
        self.assertEqual(Transaction.objects.count(), 2)
        self.assertEqual(Transaction.objects.filter(is_reversed=True).count(), 2)

    def test_reversal_reusing_the_transaction_id_is_accepted_and_paired(self):
        self._gift()
        msg = self.post(TransactionId="CB0000001_30112026", EventType="DEBIT",
                        Amount="500", PaymentRef="p2",
                        Narration="REVERSAL WRONG CREDIT")
        self.assertNotEqual(msg, "Already received.")
        self.assertEqual(Transaction.objects.filter(is_reversed=True).count(), 2)
        # and the reversal itself is deduplicated on redelivery
        again = self.post(TransactionId="CB0000001_30112026", EventType="DEBIT",
                          Amount="500", PaymentRef="p2",
                          Narration="REVERSAL WRONG CREDIT")
        self.assertEqual(again, "Already received.")
        self.assertEqual(Transaction.objects.count(), 2)

    def test_a_redelivered_credit_is_still_a_duplicate(self):
        self._gift()
        self.assertEqual(self.post(
            TransactionId="CB0000001_30112026", EventType="CREDIT", Amount="500",
            PaymentRef="p1",
            Narration="UKF0000001~441211#tithe~254700000001~MPESAC2B_400222~TEST GIVER"),
            "Already received.")
        self.assertEqual(Transaction.objects.count(), 1)

    def test_keyword_only_reversal_with_several_candidates_pairs_nothing(self):
        for n in range(3):
            self._gift(txn_id=f"CB000001{n}_30112026", rcpt=f"UKF000010{n}")
        self.post(TransactionId="CB0000099_01122026", EventType="DEBIT",
                  Amount="500", PaymentRef="px", TransactionDate="2026-12-01",
                  Narration="REVERSAL OF WRONG CREDIT")
        self.assertFalse(Transaction.objects.filter(is_reversed=True).exists())

    def test_keyword_only_reversal_with_one_candidate_still_pairs(self):
        self._gift()
        self.post(TransactionId="CB0000099_01122026", EventType="DEBIT",
                  Amount="500", PaymentRef="px", TransactionDate="2026-12-01",
                  Narration="REVERSAL OF WRONG CREDIT")
        self.assertEqual(Transaction.objects.filter(is_reversed=True).count(), 2)


class StatementReversalTests(_Base):
    NOV = gift("30-11-2026", "UKS0000001", "500.00", "1500.00", "CB0000001261130")
    DEC = ("01-12-2026,01-12-2026,REVERSAL UKS0000001  ,UKS0000001,"
           "CB0000002261201,500.00,0.00,1000.00\n")

    def test_reversal_in_the_next_months_statement_pairs_with_the_gift(self):
        self.imp(self.NOV)
        dec = self.imp(self.DEC)
        self.assertEqual(dec.duplicates_skipped, 0)
        self.assertEqual(Transaction.objects.count(), 2)
        self.assertEqual(Transaction.objects.filter(is_reversed=True).count(), 2)
        debit = Transaction.objects.get(direction=Transaction.Direction.DEBIT)
        self.assertIsNone(debit.department)
        # reimporting December adds nothing and unpairs nothing
        again = self.imp(self.DEC)
        self.assertEqual(again.duplicates_skipped, 1)
        self.assertEqual(Transaction.objects.count(), 2)

    def test_same_file_keyword_reversal_is_not_guessed_between_gifts(self):
        body = (gift("28-11-2026", "UKS0000011", "500.00", "1500.00", "CB0000011261128",
                     phone="254700000011", name="GIVER A")
                + gift("28-11-2026", "UKS0000012", "500.00", "2000.00", "CB0000012261128",
                       phone="254700000012", name="GIVER B")
                + "29-11-2026,29-11-2026,REVERSAL OF WRONG CREDIT  ,X1,"
                  "CB0000013261129,500.00,0.00,1500.00\n")
        i = self.imp(body)
        self.assertEqual(i.reversals_skipped, 0)
        self.assertEqual(Transaction.objects.count(), 3)
        self.assertFalse(Transaction.objects.filter(is_reversed=True).exists())

    def test_shared_reference_wins_over_an_earlier_keyword_match(self):
        rows = [
            {"date": None, "credit": Decimal("500"), "debit": None,
             "mpesa_ref": "UKS0000021", "core_ref": "CB1", "receipt": "UKS0000021",
             "raw_narration": "gift one"},
            {"date": None, "credit": Decimal("500"), "debit": None,
             "mpesa_ref": "UKS0000022", "core_ref": "CB2", "receipt": "UKS0000022",
             "raw_narration": "gift two"},
            {"date": None, "credit": None, "debit": Decimal("500"),
             "mpesa_ref": "UKS0000022", "core_ref": "CB3", "receipt": "",
             "raw_narration": "REVERSAL"},
        ]
        self.assertEqual(_reversal_row_pairs(rows), {1, 2})


class FeedAndStatementChequeTests(_Base):
    CHQ = ('19-11-2026,19-11-2026,CHQ No.000999  ,SYBLCYIN000020261119000999,'
           'CB0000123261119,"12,345.00",0.00,1000.00\n')

    def _feed_cheque(self):
        return self.post(TransactionId="CB0000123_19112026", EventType="DEBIT",
                         Amount="12345", PaymentRef="19112026_1",
                         TransactionDate="2026-11-19", Narration="CHQ No.000999")

    def test_core_ref_spellings(self):
        self.assertIn("CB0000123_19112026", core_ref_variants("CB0000123261119"))
        self.assertIn("CB0000123261119", core_ref_variants("CB0000123_19112026"))
        self.assertEqual(core_ref_variants("S00000001261130"), ["S00000001261130"])

    def test_cheque_from_the_feed_is_not_posted_again_by_the_statement(self):
        self._feed_cheque()
        i = self.imp(self.CHQ)
        self.assertEqual(i.duplicates_skipped, 1)
        self.assertEqual(Transaction.objects.count(), 1)

    def test_cheque_from_the_statement_is_not_posted_again_by_the_feed(self):
        self.imp(self.CHQ)
        self._feed_cheque()
        self.assertEqual(Transaction.objects.count(), 1)


class ReviewFollowUpTests(_Base):
    def test_lookback_counts_this_files_gifts_when_judging_ambiguity(self):
        self.imp(gift("25-11-2026", "UKR0000001", "500.00", "1500.00",
                      "CB0000031261125", phone="254700000031", name="GIVER A"))
        dec = (gift("27-11-2026", "UKR0000002", "500.00", "2000.00", "CB0000032261127",
                    phone="254700000032", name="GIVER B")
               + gift("27-11-2026", "UKR0000003", "500.00", "2500.00", "CB0000033261127",
                      phone="254700000033", name="GIVER C")
               + "28-11-2026,28-11-2026,REVERSAL OF WRONG CREDIT  ,X9,"
                 "CB0000034261128,500.00,0.00,2000.00\n")
        self.imp(dec)
        self.assertFalse(Transaction.objects.filter(is_reversed=True).exists())

    def test_feed_does_not_repost_a_reversal_the_statement_already_recorded(self):
        self.imp(gift("30-11-2026", "UKR0000010", "500.00", "1500.00", "CB0000040261130"))
        self.imp("01-12-2026,01-12-2026,REVERSAL UKR0000010  ,UKR0000010,"
                 "CB0000041261201,500.00,0.00,1000.00\n")
        self.assertEqual(Transaction.objects.filter(is_reversed=True).count(), 2)
        self.post(TransactionId="CB0000041_01122026", EventType="DEBIT", Amount="500",
                  PaymentRef="p", TransactionDate="2026-12-01",
                  Narration="REVERSAL UKR0000010")
        self.assertEqual(Transaction.objects.count(), 2)
