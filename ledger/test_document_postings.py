"""Account, date and fund assertions against source documents, before and after rebuild."""
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from assets.models import FixedAsset
from cashbook.models import (Expense, ExpenseRefund, FundTransfer,
                             PettyCashBankDeposit, RemittanceBatch)
from cashbook.services.refunds import link_credit
from core.models import PeriodLock
from departments.models import Department
from giving.models import Transaction
from ledger.models import Account, JournalEntry, JournalLine
from ledger.services import posting
from ledger.services.receipts import postable_receipts
from loans.models import Lender, Loan
from loans.services import loans
from reports.services import balances

DEC = date(2025, 12, 31)
JAN = date(2026, 1, 2)
ZERO = D("0")
SUSPENSE = "UNALLOCATED_RECEIPTS"


class DocumentPostingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        posting.ensure_chart()
        cls.user = User.objects.create_user("entries-treasurer")
        cls.user.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        cls.fund = Department.objects.create(name="Kijani Youth")
        cls.building = Department.objects.create(name="Development")
        cls.trust = Department.objects.create(name="Tithe", fund_type="TRUST")

    def receive(self, amount="90.15", **changes):
        fields = dict(date=DEC, channel="BANK", amount=D(amount), allocation_status="MANUAL",
                      department=self.fund)
        return Transaction.objects.create(**{**fields, **changes})

    def expense(self, amount="14.25", **changes):
        fields = dict(date=DEC, department=self.fund, category="UTILITIES", description="Power",
                      amount=D(amount), recorded_by=self.user, status="PAID")
        return Expense.objects.create(**{**fields, **changes})

    def refund(self, expense, amount="2.05", **changes):
        fields = dict(date=JAN, expense=expense, amount=D(amount), recorded_by=self.user)
        return ExpenseRefund.objects.create(**{**fields, **changes})

    def transfer(self, amount="12.01"):
        return FundTransfer.objects.create(date=DEC, source=self.fund, destination=self.building,
                                           amount=D(amount), recorded_by=self.user)

    def entry(self, doc):
        key = {Transaction: "transaction", Expense: "expense", ExpenseRefund: "refund",
               FundTransfer: "transfer"}[type(doc)]
        return JournalEntry.objects.filter(source_type=key, source_id=doc.pk)

    def assert_pair(self, doc, day, debit, credit, amount, fund, destination=None):
        entry = self.entry(doc).get()
        self.assertEqual(entry.date, day)
        self.assertCountEqual(
            entry.lines.values_list("account__system_key", "debit", "credit", "department_id"),
            [(debit, D(amount), ZERO, getattr(fund, "pk", None)),
             (credit, ZERO, D(amount), getattr(destination or fund, "pk", None))])

    def assert_stable_rebuild(self):
        def rows():
            return list(JournalLine.objects.order_by().values_list(
                "entry__source_type", "entry__source_id", "entry__date",
                "account__system_key", "debit", "credit", "department_id"))
        before = rows()
        posting.rebuild()
        self.assertCountEqual(rows(), before)

    def test_pending_cash_is_a_liability_until_confirmed_and_allocated(self):
        t = self.receive(confirmed=False, department=None, allocation_status="REVIEW")
        # Unconfirmed imports sit outside the GL until the review step.
        self.assertFalse(self.entry(t).exists())
        t.confirmed = True
        t.save(update_fields=["confirmed"])
        self.assertEqual(balances.pending_receipts_total(DEC), D("90.15"))
        self.assert_pair(t, DEC, "CASH", SUSPENSE, "90.15", None)
        self.assertEqual(Account.objects.get(system_key=SUSPENSE).type, "LIABILITY")
        self.assert_stable_rebuild()
        t.department = self.fund
        t.save(update_fields=["department"])
        self.assert_pair(t, DEC, "CASH", "INC_OFFERINGS", "90.15", self.fund)
        self.assertEqual(balances.pending_receipts_total(DEC), ZERO)
        self.assertFalse(JournalLine.objects.filter(account__system_key=SUSPENSE).exists())

    def test_legacy_chart_gets_suspense_without_reusing_a_custom_code(self):
        Account.objects.filter(system_key=SUSPENSE).delete()
        custom = Account.objects.create(code="2500", name="Current tax", type="LIABILITY")
        old = self.receive("13.03")
        old_id = self.entry(old).get().pk
        t = self.receive(department=None, allocation_status="REVIEW")
        self.assert_pair(t, DEC, "CASH", SUSPENSE, "90.15", None)
        code = Account.objects.get(system_key=SUSPENSE).code
        self.assertNotEqual(code, custom.code)
        posting.ensure_chart()
        self.assertEqual(Account.objects.get(system_key=SUSPENSE).code, code)
        self.assertEqual(self.entry(old).get().pk, old_id)
        self.assertEqual(Account.objects.get(code="2500").name, "Current tax")

    def test_fund_override_and_date_correction_replace_both_sides(self):
        self.fund.income_account = "INC_DONATIONS"
        self.fund.save()
        t = self.receive(channel="ENVELOPE")
        self.assert_pair(t, DEC, "CASH", "INC_DONATIONS", "90.15", self.fund)
        t.date, t.department, t.amount = JAN, self.trust, D("89.99")
        t.save()
        self.assert_pair(t, JAN, "CASH", "TRUST_PAYABLE", "89.99", self.trust)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, DEC), ZERO)
        self.assertEqual(posting.fund_balance_from_ledger(self.trust, DEC), ZERO)
        self.assertEqual(posting.fund_balance_from_ledger(self.trust, JAN), D("89.99"))
        self.assert_stable_rebuild()

    def test_split_ties_to_the_cent_and_a_reversal_removes_only_its_part(self):
        t = self.receive("96.11", department=None, allocation_status="REVIEW")
        local, trust, building = t.split_into([
            (self.fund, "21.10", None), (self.trust, "54.99", None),
            (self.building, "20.02", None)], user=self.user)
        self.assert_pair(local, DEC, "CASH", "INC_OFFERINGS", "21.10", self.fund)
        self.assert_pair(trust, DEC, "CASH", "TRUST_PAYABLE", "54.99", self.trust)
        self.assert_pair(building, DEC, "CASH", "INC_DEVELOPMENT", "20.02", self.building)
        self.assertEqual(sum(JournalLine.objects.filter(account__system_key="CASH")
                             .values_list("debit", flat=True)), D("96.11"))
        contra = trust.reverse(self.user, "Returned to sender")
        self.assertFalse(self.entry(trust).exists())
        self.assertFalse(self.entry(contra).exists())
        self.assertEqual(posting.fund_balance_from_ledger(self.trust), ZERO)
        self.assertEqual(posting.fund_balance_from_ledger(self.building), D("20.02"))
        self.assert_stable_rebuild()

    def test_bank_counterparts_and_unconfirmed_credits_never_double_count(self):
        for partial in (
            {"direction": "DEBIT"}, {"manual_receipt": True},
            {"is_banking": True, "excluded_from_income": True, "department": None},
            {"confirmed": False}, {"confirmed": False, "department": self.trust},
        ):
            self.assertFalse(self.entry(self.receive(**partial)).exists())
        # The bank record still owns the money for a system-issued receipt.
        t = self.receive(processed_via_envelope=True)
        self.assert_pair(t, DEC, "CASH", "INC_OFFERINGS", "90.15", self.fund)
        self.assert_stable_rebuild()

    def test_loan_principal_receipt_repayment_and_interest_hit_distinct_accounts(self):
        loan = Loan.objects.create(lender=Lender.objects.create(name="Test Lender"),
                                   fund=self.fund, loan_date=DEC)
        t = self.receive(department=None, allocation_status="REVIEW")
        loans.record_receipt(loan, date=DEC, amount=D("90.15"), user=self.user,
                             existing_transaction=t)
        self.assert_pair(t, DEC, "CASH", "LOANS_PAYABLE", "90.15", self.fund)
        rep = loans.record_repayment(loan, date=JAN, amount=D("40.12"), user=self.user)
        charge = loans.record_interest(loan, date=JAN, amount=D("1.23"), user=self.user)
        self.assert_pair(rep.expense, JAN, "LOANS_PAYABLE", "CASH", "40.12", self.fund)
        self.assert_pair(charge.expense, JAN, "EXP_LOAN_INTEREST", "CASH", "1.23", self.fund)
        self.assertEqual(loan.outstanding_asof(DEC), D("90.15"))
        self.assertEqual(loan.outstanding_asof(JAN), D("50.03"))
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, JAN), D("48.80"))
        self.assert_stable_rebuild()

    def test_approval_rejection_reclassification_and_reactivation_move_refunds_too(self):
        exp = self.expense(status="PENDING")
        self.assertFalse(self.entry(exp).exists())
        exp.status = "APPROVED"
        exp.save(update_fields=["status"])
        self.assert_pair(exp, DEC, "EXP_UTILITIES", "CASH", "14.25", self.fund)
        refund = self.refund(exp)
        self.assert_pair(refund, JAN, "CASH", "EXP_UTILITIES", "2.05", self.fund)
        exp.status = "REJECTED"
        exp.save(update_fields=["status"])
        self.assertFalse(self.entry(exp).exists())
        self.assertFalse(self.entry(refund).exists())
        exp.status, exp.category, exp.department = "PAID", "TRANSPORT", self.building
        exp.save()
        self.assert_pair(exp, DEC, "EXP_TRANSPORT", "CASH", "14.25", self.building)
        self.assert_pair(refund, JAN, "CASH", "EXP_TRANSPORT", "2.05", self.building)
        self.assertEqual(posting.fund_balance_from_ledger(self.building, JAN), D("-12.20"))
        self.assert_stable_rebuild()

    def test_remittance_draws_down_trust_and_refund_reinstates_it(self):
        self.receive(department=self.trust)
        exp = self.expense(department=self.trust, category="REMITTANCE")
        ref = self.refund(exp)
        self.assert_pair(exp, DEC, "TRUST_PAYABLE", "CASH", "14.25", self.trust)
        self.assert_pair(ref, JAN, "CASH", "TRUST_PAYABLE", "2.05", self.trust)
        self.assertEqual(posting.fund_balance_from_ledger(self.trust, DEC), D("75.90"))
        self.assertEqual(posting.fund_balance_from_ledger(self.trust, JAN), D("77.95"))
        self.assert_stable_rebuild()

    def test_capital_and_linked_asset_refunds_mirror_the_original_debit(self):
        exp = self.expense(expenditure_type="CAPITAL")
        self.assert_pair(exp, DEC, "CWIP", "CASH", "14.25", self.fund)
        exp.capitalized_asset = FixedAsset.objects.create(name="New meter",
                                                         acquired_on=DEC, cost=D("14.25"))
        exp.save(update_fields=["capitalized_asset"])
        ref = self.refund(exp)
        self.assert_pair(exp, DEC, "FIXED_ASSETS", "CASH", "14.25", self.fund)
        self.assert_pair(ref, JAN, "CASH", "FIXED_ASSETS", "2.05", self.fund)
        exp.capitalized_asset = None
        exp.save(update_fields=["capitalized_asset"])
        self.assert_pair(ref, JAN, "CASH", "CWIP", "2.05", self.fund)

    def test_matched_bank_refund_posts_the_cash_once_and_unlink_returns_it_to_suspense(self):
        exp = self.expense()
        t = self.receive("2.05", date=JAN, department=None, allocation_status="REVIEW")
        r = link_credit(t, self.user, expense=exp)
        self.assertFalse(self.entry(t).exists())
        self.assert_pair(r, JAN, "CASH", "EXP_UTILITIES", "2.05", self.fund)
        self.assert_stable_rebuild()
        r.delete()
        self.assert_pair(t, JAN, "CASH", SUSPENSE, "2.05", None)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), D("-14.25"))

    def test_only_true_confirmed_bank_credits_can_fund_a_refund(self):
        exp = self.expense()
        for flags in ({"confirmed": False}, {"channel": "CASH"}, {"manual_receipt": True},
                      {"is_banking": True}, {"processed_via_envelope": True},
                      {"excluded_from_income": True}):
            with self.subTest(flags=flags):
                t = self.receive("0.01", date=JAN, department=None, allocation_status="REVIEW", **flags)
                with self.assertRaises(ValidationError):
                    link_credit(t, self.user, expense=exp)
        self.assertFalse(exp.refunds.exists())

    def test_equity_transfer_and_reversal_use_opposite_funds_without_cash(self):
        tr = self.transfer()
        self.assert_pair(tr, DEC, "ACCUM_FUNDS", "ACCUM_FUNDS", "12.01", self.fund, self.building)
        mirror = tr.reverse(self.user)
        self.assert_pair(mirror, DEC, "ACCUM_FUNDS", "ACCUM_FUNDS", "12.01", self.building, self.fund)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), ZERO)
        self.assertEqual(posting.fund_balance_from_ledger(self.building), ZERO)
        self.assertFalse(JournalLine.objects.filter(account__system_key="CASH").exists())
        self.assert_stable_rebuild()

    def test_transfer_reversal_checks_period_again_inside_transaction(self):
        tr = self.transfer()
        PeriodLock.objects.create(year=2025, month=12, locked_by=self.user)
        with self.assertRaises(ValueError):
            tr.reverse(self.user)
        self.assertFalse(FundTransfer.objects.filter(is_reversal=True).exists())

    def test_partial_saves_use_persisted_amounts_and_relations(self):
        t, e, tr = self.receive(), self.expense(), self.transfer()
        ref = self.refund(e)
        for doc, field in ((t, "payer_name"), (e, "description"), (tr, "reason"), (ref, "note")):
            # Another operator has a stale object. Only the text field is saved.
            doc.amount = D("1000")
            setattr(doc, field, "Confirmed")
            doc.save(update_fields=[field])
        self.assert_pair(t, DEC, "CASH", "INC_OFFERINGS", "90.15", self.fund)
        self.assert_pair(e, DEC, "EXP_UTILITIES", "CASH", "14.25", self.fund)
        self.assert_pair(tr, DEC, "ACCUM_FUNDS", "ACCUM_FUNDS", "12.01", self.fund, self.building)
        self.assert_pair(ref, JAN, "CASH", "EXP_UTILITIES", "2.05", self.fund)
        self.assert_stable_rebuild()

    def test_invalid_amounts_are_rejected_and_legacy_zero_does_not_create_a_journal(self):
        for value in ("-0.01", "0.00", "0.001"):
            with self.subTest(value=value):
                for model in (Transaction, Expense, ExpenseRefund, FundTransfer):
                    with self.assertRaises(ValidationError):
                        model._meta.get_field("amount").clean(D(value), None)
        for doc in (self.receive("0"), self.expense("0"), self.transfer("0"),
                    self.refund(self.expense(), "0")):
            self.assertFalse(self.entry(doc).exists())

    def test_legacy_negative_transfer_does_not_invert_each_fund_balance(self):
        tr = self.transfer("-1.25")
        self.assert_pair(tr, DEC, "ACCUM_FUNDS", "ACCUM_FUNDS", "1.25", self.building, self.fund)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), D("1.25"))
        self.assertEqual(posting.fund_balance_from_ledger(self.building), D("-1.25"))
        self.assert_stable_rebuild()

    def test_excluded_memos_and_location_moves_neither_raise_cash_nor_create_income(self):
        deposit = self.receive("24.07", department=None, excluded_from_income=True)
        PettyCashBankDeposit.objects.create(bank_transaction=deposit, recorded_by=self.user,
                                           date=DEC, amount=deposit.amount)
        memo = self.receive("7.13", department=None, excluded_from_income=True,
                            processed_via_envelope=True)
        legacy = self.receive("3.28", department=None, channel="ENVELOPE", excluded_from_income=True)
        for t in (deposit, memo, legacy):
            self.assertFalse(self.entry(t).exists())
            self.assertFalse(postable_receipts().filter(pk=t.pk).exists())
        self.assert_stable_rebuild()

    def test_eligibility_queryset_and_signal_agree_for_held_excluded_and_active_documents(self):
        for flags in ({"department": None}, {"channel": "CASH"}, {"direction": "DEBIT"},
                      {"is_banking": True}, {"amount": "0"}, {"confirmed": False},
                      {"is_reversal": True}, {"is_reversed": True},
                      {"manual_receipt": True}, {"processed_via_envelope": True},
                      {"excluded_from_income": True, "department": None},
                      {"excluded_from_income": True, "department": self.fund}):
            self.receive(**flags)
        self.assertCountEqual(postable_receipts().values_list("id", flat=True),
                              JournalEntry.objects.filter(source_type="transaction")
                              .values_list("source_id", flat=True))

    def test_loan_posting_does_not_depend_on_a_cached_empty_relation(self):
        loan = Loan.objects.create(lender=Lender.objects.create(name="Neighbouring church"),
                                   fund=self.fund, loan_date=DEC)
        txn = self.receive(department=None, allocation_status="REVIEW")
        self.assertFalse(hasattr(txn, "loan_receipt"))
        loans.record_receipt(loan, date=DEC, amount=txn.amount, user=self.user,
                             existing_transaction=txn)
        txn.department, txn.excluded_from_income = self.fund, True
        posting.post_transaction(txn)
        self.assert_pair(txn, DEC, "CASH", "LOANS_PAYABLE", "90.15", self.fund)
        txn.reverse(self.user)
        self.assertFalse(self.entry(txn).exists())
        self.assertEqual(loan.outstanding_principal, ZERO)
        self.assert_stable_rebuild()

    def test_full_refund_save_reads_the_current_voucher(self):
        exp = self.expense()
        ref = self.refund(exp)
        other = Expense.objects.get(pk=exp.pk)
        other.category, other.department = "TRANSPORT", self.building
        other.save()
        ref.note = "Voucher received"
        ref.save()
        self.assert_pair(ref, JAN, "CASH", "EXP_TRANSPORT", "2.05", self.building)

    def test_bank_debit_cannot_be_expensed_twice_or_while_reversed(self):
        self.client.force_login(self.user)
        debit = self.receive(direction="DEBIT", allocation_status="REVIEW", department=None)
        url = reverse("debit_resolve", args=[debit.pk])
        data = {"kind": "bank_charge", "department": self.fund.pk}
        for _ in range(2):
            self.client.post(url, data)
        voucher = Expense.objects.get(bank_transaction=debit)
        self.assert_pair(voucher, DEC, "EXP_BANK_CHARGE", "CASH", "90.15", self.fund)
        reversed_debit = self.receive(direction="DEBIT", allocation_status="REVIEW", is_reversed=True)
        self.client.post(reverse("debit_resolve", args=[reversed_debit.pk]), data)
        self.assertFalse(Expense.objects.filter(bank_transaction=reversed_debit).exists())

    def test_debit_match_requires_exact_amount(self):
        self.client.force_login(self.user)
        debit = self.receive("14.26", direction="DEBIT", allocation_status="REVIEW")
        exp = self.expense("14.25")
        self.client.post(reverse("debit_resolve", args=[debit.pk]),
                         {"kind": "match", "expense": [exp.pk]})
        exp.refresh_from_db()
        self.assertIsNone(exp.bank_transaction_id)

    def test_single_fund_remittance_does_not_change_an_existing_batch(self):
        self.client.force_login(self.user)
        batch = RemittanceBatch.create_batch(created_by=self.user, status="APPROVED",
                                              total_amount=D("14.25"))
        self.expense(category="REMITTANCE", department=self.trust, remittance_batch=batch)
        debit = self.receive("3.12", direction="DEBIT", allocation_status="REVIEW")
        url = reverse("debit_resolve", args=[debit.pk])
        self.client.post(url, {"kind": "remittance", "department": self.fund.pk})
        self.assertFalse(Expense.objects.filter(bank_transaction=debit).exists())
        self.client.post(url, {"kind": "remittance", "department": self.trust.pk})
        voucher = Expense.objects.get(bank_transaction=debit)
        self.assertIsNone(voucher.remittance_batch_id)
        self.assert_pair(voucher, DEC, "TRUST_PAYABLE", "CASH", "3.12", self.trust)
        self.assertEqual(batch.expenses.count(), 1)

    def test_approval_failure_does_not_leave_a_partially_posted_remittance(self):
        self.client.force_login(self.user)
        batch = RemittanceBatch.create_batch(created_by=self.user, total_amount=D("28.50"))
        for _ in range(2):
            self.expense(category="REMITTANCE", department=self.trust,
                         remittance_batch=batch, status="PENDING")
        post = posting.post_expense
        posted = []

        def fail_second(expense):
            if posted:
                raise posting.UnbalancedEntryError("Posting interrupted")
            post(expense)
            posted.append(expense.pk)

        with patch.object(posting, "post_expense", side_effect=fail_second):
            with self.assertRaises(posting.UnbalancedEntryError):
                self.client.post(reverse("remittance_batch_approve", args=[batch.pk]))
        batch.refresh_from_db()
        self.assertEqual(len(posted), 1)
        self.assertEqual(batch.status, "DRAFT")
        self.assertEqual(batch.expenses.filter(status="PENDING").count(), 2)
        self.assertFalse(JournalEntry.objects.filter(source_type="expense").exists())

    def test_locked_and_nonfinite_refunds_are_rejected(self):
        exp = self.expense()
        with self.assertRaises(ValidationError):
            ExpenseRefund(expense=exp, date=JAN, amount=D("NaN"), recorded_by=self.user).full_clean()
        debit = self.receive("2.05", date=JAN, department=None, allocation_status="REVIEW")
        PeriodLock.objects.create(year=2026, month=1, locked_by=self.user)
        with self.assertRaises(ValidationError):
            link_credit(debit, self.user, expense=exp)
        self.assertFalse(exp.refunds.exists())
        self.assert_pair(debit, JAN, "CASH", SUSPENSE, "2.05", None)
