"""Bank loan receipts follow the confirmation policy and the loan reversal guard."""
import json
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from core.models import FundCarryForward, PeriodLock, SiteConfig, YearEndClose
from departments.models import Department
from giving.models import Transaction
from ledger.models import JournalEntry
from ledger.services import posting
from loans.models import Loan, LoanNarrationPattern
from loans.services import loans
from loans.services.narration import clear_pattern_cache
from statements.models import BankAccount, BankEvent, StatementImport
from statements.services.importer import run_import
from statements.services.ingest import ingest_event


DEC = date(2026, 12, 31)
JAN = date(2027, 1, 1)
REF = "UERLN00012"
NARRATION = f"{REF}~loan~254722000111~RIVERSIDE SACCO"


class LoanIntakeTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.user = User.objects.create_user("loans-intake", is_superuser=True)
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Facilities", fund_type="LOCAL")
        self.bank = BankAccount.objects.create(name="Main", account_number="01134248358600", is_default=True)
        LoanNarrationPattern.objects.filter(pattern="loan", kind="RECEIPT").update(fund=self.fund)
        clear_pattern_cache()
        self.addCleanup(clear_pattern_cache)
        self.config = SiteConfig.get()
        self.config.require_import_confirmation = True
        self.config.bank_feed_enabled = True
        self.config.bank_feed_auth_mode = SiteConfig.BankFeedAuth.TOKEN
        self.config.bank_feed_token = "test-synthetic-only"
        self.config.save()

    def feed(self, reverse_credit=False, ref=REF):
        return ingest_event(
            date=JAN if reverse_credit else DEC, amount=Decimal("100.01"),
            direction="DEBIT" if reverse_credit else "CREDIT", reference="loan",
            phone="254722000111", name="RIVERSIDE SACCO", bank_account=self.bank,
            raw_narration="Reversal" if reverse_credit else NARRATION,
            core_ref=ref)

    def statement(self, reverse_credit=False):
        entry = ("01 Jan 2027,Reversal,100.01,0" if reverse_credit
                 else f"31 Dec 2026,{NARRATION},0,100.01")
        csv = f"Posting Date,Narration,Debit Amount,Credit Amount,Core Ref\n{entry},{REF}\n"
        batch = StatementImport.objects.create(uploaded_by=self.user, filename="loans.csv")
        run_import(batch, csv.encode(), "loans.csv", bank_account=self.bank)
        batch.refresh_from_db()
        return batch

    def journals(self, txn):
        return JournalEntry.objects.filter(source_type="transaction", source_id=txn.pk)

    def check_held(self, txn, url):
        self.assertFalse(txn.confirmed)
        self.assertTrue(txn.excluded_from_income)
        self.assertIsNone(txn.member_id)
        self.assertFalse(self.journals(txn).exists())
        self.assertFalse(txn.loan_receipt.effective)
        self.assertEqual(txn.loan_receipt.loan.outstanding_principal, 0)
        page = self.client.get(url)
        self.assertContains(page, txn.loan_receipt.loan.number)
        self.assertNotContains(page, f'name="dept_{txn.pk}"')

    def check_confirmed(self, txn):
        txn.refresh_from_db()
        self.assertTrue(txn.confirmed)
        self.assertEqual(txn.department_id, self.fund.pk)
        self.assertEqual(txn.loan_receipt.loan.outstanding_principal, txn.amount)
        self.assertCountEqual(
            self.journals(txn).get().lines.values_list("account__system_key", "debit", "credit"),
            [("CASH", txn.amount, 0), ("LOANS_PAYABLE", 0, txn.amount)])

    def test_statement_holds_until_explicit_confirmation_and_never_matches_giving(self):
        batch = self.statement()
        self.assertEqual(batch.imported, 1, batch.error_detail)
        txn = Transaction.objects.get(statement_import=batch)
        url = reverse("statement_auto_review", args=[batch.pk])
        self.check_held(txn, url)
        self.client.post(reverse("held_gifts_review"), {"confirm_all": "1"})
        self.check_held(txn, url)
        with patch("pledges.services.matching.resync_contribution_pledges") as match:
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(url, {"confirm": [txn.pk]})
            match.assert_not_called()
        self.check_confirmed(txn)
        self.client.post(url, {"confirm_all": "1"})
        posting.rebuild()
        self.check_confirmed(txn)

    def test_register_links_to_the_right_queue_and_ignores_reversed_holds(self):
        url = reverse("transaction_list") + "?date_from=2026-12-01&date_to=2027-01-01"
        batch = self.statement()
        batch_url = reverse("statement_auto_review", args=[batch.pk])
        register = self.client.get(url)
        self.assertEqual(register.context["held_url"], batch_url)
        self.assertContains(register, f'href="{batch_url}"')
        live, _ = self.feed(ref="SEPARATE-LOAN")
        mixed = self.client.get(url)
        self.assertEqual(mixed.context["sum_held"], 2)
        self.assertFalse(mixed.context.get("held_url"))
        self.assertContains(mixed, f'href="{batch_url}"')
        self.assertEqual(mixed.context["held_badge"], 1)
        live.is_reversed = True
        live.save(update_fields=["is_reversed"])
        refreshed = self.client.get(url)
        self.assertEqual(refreshed.context["sum_held"], 1)
        self.assertEqual(refreshed.context["sum_held_total"], Decimal("100.01"))
        self.assertEqual(refreshed.context["held_url"], batch_url)
        self.assertEqual(refreshed.context["held_badge"], 0)

    def test_live_feed_confirmation_checks_fund_and_both_period_locks(self):
        txn, _ = self.feed()
        url = reverse("held_gifts_review")
        self.check_held(txn, url)
        self.assertEqual(self.feed()[1], "duplicate")
        other = Department.objects.create(name="Music", fund_type="LOCAL")
        self.client.post(url, {"confirm_all": "1", f"dept_{txn.pk}": str(other.pk)})
        txn.refresh_from_db()
        self.assertFalse(txn.confirmed)
        self.assertEqual(txn.department_id, self.fund.pk)
        lock = PeriodLock.objects.create(year=DEC.year, month=DEC.month, locked_by=self.user)
        self.client.post(url, {"confirm_all": "1"})
        txn.refresh_from_db()
        self.assertFalse(txn.confirmed)
        lock.delete()
        close = YearEndClose.objects.create(year=DEC.year, closed_by=self.user)
        snapshot = FundCarryForward.objects.create(close=close, department=self.fund, closing_balance=0)
        self.client.post(url, {"confirm_all": "1"})
        txn.refresh_from_db()
        self.assertFalse(txn.confirmed)
        self.assertFalse(self.journals(txn).exists())
        snapshot.delete()
        self.client.post(url, {"confirm_all": "1"})
        self.check_confirmed(txn)

    def test_stale_source_and_posting_failure_leave_funds_untouched(self):
        txn, _ = self.feed()
        url = reverse("held_gifts_review")
        other = Department.objects.create(name="Music", fund_type="LOCAL")
        Transaction.objects.filter(pk=txn.pk).update(department=other)
        self.client.post(url, {"confirm": [txn.pk]})
        txn.refresh_from_db()
        self.assertFalse(txn.confirmed)
        Transaction.objects.filter(pk=txn.pk).update(department=self.fund)
        with patch("ledger.services.posting.repost_transactions", side_effect=RuntimeError("synthetic")):
            self.client.post(url, {"confirm_all": "1"})
        txn.refresh_from_db()
        self.check_held(txn, url)

    def test_reversal_before_review_cannot_be_confirmed_by_an_old_form(self):
        original, _ = self.feed()
        debit, _ = self.feed(reverse_credit=True)
        url = reverse("held_gifts_review")
        self.client.post(url, {"confirm": [original.pk]})
        original.refresh_from_db()
        self.assertTrue(debit.is_reversed)
        self.assertTrue(original.is_reversed)
        self.assertFalse(original.confirmed)
        self.assertNotContains(self.client.get(url), f'value="{original.pk}"')
        self.assertFalse(self.journals(original).exists())
        self.assertEqual(original.loan_receipt.loan.outstanding_principal, 0)

    def posted(self):
        self.config.require_import_confirmation = False
        self.config.save()
        txn, _ = self.feed()
        self.check_confirmed(txn)
        return txn

    def test_allowed_reversal_withdraws_the_loan_journal(self):
        original = self.posted()
        self.feed(reverse_credit=True)
        original.refresh_from_db()
        self.assertTrue(original.is_reversed)
        self.assertFalse(self.journals(original).exists())
        self.assertEqual(original.loan_receipt.loan.outstanding_principal, 0)

    def test_in_use_receipt_reversal_rejected_by_import_and_feed(self):
        original = self.posted()
        loan = original.loan_receipt.loan
        loans.record_repayment(loan, date=DEC, amount=Decimal("20.01"), user=self.user)
        with self.assertRaisesMessage(ValidationError, "settled"):
            self.feed(reverse_credit=True)
        batch = self.statement(reverse_credit=True)
        self.assertEqual(batch.failed, 1, batch.error_detail)
        self.assertIn("settled", batch.error_detail)
        self.assertFalse(Transaction.objects.filter(direction="DEBIT").exists())
        original.refresh_from_db()
        self.assertFalse(original.is_reversed)
        self.assertTrue(self.journals(original).exists())
        self.assertEqual(loan.outstanding_principal, Decimal(80))

    def test_webhook_preserves_conflicting_reversal_for_review(self):
        original = self.posted()
        loans.record_repayment(Loan.objects.get(), date=DEC, amount=10, user=self.user)
        data = {"TransactionId": REF, "EventType": "DEBIT", "Amount": "100.01",
                "PostingDate": JAN.isoformat(), "AcctNo": self.bank.account_number,
                "Narration": "Reversal", "Currency": "KES"}
        for _ in range(2):
            response = self.client.post(reverse("cbs_webhook"), data=json.dumps(data),
                                        content_type="application/json",
                                        HTTP_AUTHORIZATION="Bearer test-synthetic-only")
            self.assertEqual(response.status_code, 200)
        event = BankEvent.objects.get(cbs_transaction_id=REF)
        self.assertEqual(event.status, BankEvent.Status.FAILED)
        self.assertIn("settled", event.error)
        self.assertIsNone(event.transaction_id)
        self.assertTrue(self.journals(original).exists())
