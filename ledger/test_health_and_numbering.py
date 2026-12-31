"""Tests for the general-ledger health check dashboard, the period-close
checklist, and immutable journal sequence numbering."""
import datetime as dt
from decimal import Decimal
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from departments.models import Department
from cashbook.models import Expense
from giving.models import Transaction
from ledger.services.posting import ensure_chart
from ledger.models import JournalEntry, JournalEntryArchive, JournalSequence
from core.models import SiteConfig


def _tr(name="tr_health"):
    u = User.objects.create_user(name, password="x", is_superuser=True)
    u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
    return u


class HealthCheckTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr()
        self.d = Department.objects.create(name="HealthFund", fund_type="LOCAL",
            category="MINISTRY")
        self.c = Client(); self.c.force_login(self.tr)

    def test_clean_ledger_is_all_clear(self):
        from ledger.services.health import run_health_check
        r = run_health_check()
        self.assertTrue(r["trial_balance_balanced"])
        self.assertFalse(r["unbalanced_journals"])
        self.assertFalse(r["orphan_journals"])
        self.assertFalse(r["duplicate_postings"])
        self.assertFalse(r["funds_out_of_balance"])

    def test_orphan_journal_detected(self):
        from ledger.services.health import orphan_journals
        from ledger.services.posting import _acct
        je = JournalEntry.objects.create(date=dt.date(2026, 6, 1), memo="orphan",
            source_type="transaction", source_id=999999)
        JournalLineModel = je.lines.model
        JournalLineModel.objects.create(entry=je, account=_acct("CASH"),
            debit=Decimal("100"), credit=0)
        JournalLineModel.objects.create(entry=je, account=_acct("INC_OFFERINGS"),
            debit=0, credit=Decimal("100"))
        orphans = orphan_journals()
        self.assertTrue(any(o.id == je.id for o in orphans))

    def test_missing_posting_detected(self):
        from ledger.services.health import missing_source_documents
        t = Transaction.objects.create(date=dt.date(2026, 6, 2), amount=Decimal("300"),
            direction="CREDIT", confirmed=True, channel="CASH",
            allocation_status="MANUAL", department=self.d)
        JournalEntry.objects.filter(source_type="transaction", source_id=t.id).delete()
        missing = missing_source_documents()
        self.assertTrue(any(m.id == t.id for m in missing["transactions"]))

    def test_health_page_renders(self):
        r = self.c.get("/ledger/health/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("All clear", r.content.decode())

    def test_health_page_flags_orphan(self):
        from ledger.services.posting import _acct
        je = JournalEntry.objects.create(date=dt.date(2026, 6, 1), memo="orphan2",
            source_type="expense", source_id=888888)
        JournalLineModel = je.lines.model
        JournalLineModel.objects.create(entry=je, account=_acct("CASH"), debit=0,
            credit=Decimal("50"))
        JournalLineModel.objects.create(entry=je, account=_acct("EXP_OTHER"),
            debit=Decimal("50"), credit=0)
        b = self.c.get("/ledger/health/").content.decode()
        self.assertIn("Orphan journals", b)
        self.assertNotIn("All clear", b)


class PeriodCloseChecklistTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr("tr_checklist")
        self.d = Department.objects.create(name="ChecklistFund", fund_type="LOCAL",
            category="MINISTRY")
        self.c = Client(); self.c.force_login(self.tr)

    def test_checklist_has_all_eight_items(self):
        from core.services.period_close import period_close_checklist
        items = period_close_checklist(2026, 6)
        self.assertEqual(len(items), 8)
        keys = {i["key"] for i in items}
        self.assertEqual(keys, {"bank_reconciliation", "petty_cash", "advances",
            "envelope_allocations", "pending_entries", "trial_balance",
            "fund_balances", "cashbook_equals_bank"})

    def test_pending_expense_flagged(self):
        from core.services.period_close import period_close_checklist
        Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
            description="pending", amount=Decimal("200"), category="OTHER",
            status="PENDING", recorded_by=self.tr)
        items = period_close_checklist(2026, 6)
        pending_item = next(i for i in items if i["key"] == "pending_entries")
        self.assertFalse(pending_item["ok"])

    def test_balanced_reconciliation_clears_bank_item(self):
        from statements.models import BankReconciliation
        from core.services.period_close import period_close_checklist
        BankReconciliation.objects.create(statement_date=dt.date(2026, 6, 30),
            bank_balance=Decimal("1000"), book_balance=Decimal("1000"),
            created_by=self.tr)
        items = period_close_checklist(2026, 6)
        bank_item = next(i for i in items if i["key"] == "bank_reconciliation")
        self.assertTrue(bank_item["ok"])

    def test_controls_page_shows_checklist(self):
        r = self.c.get("/controls/?checklist_month=6")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Period-close checklist", r.content.decode())

    def test_locked_month_hides_checklist(self):
        from core.models import PeriodLock
        PeriodLock.objects.create(year=2026, month=6, locked_by=self.tr)
        b = self.c.get("/controls/?year=2026&checklist_month=6").content.decode()
        self.assertNotIn("Period-close checklist", b)
        self.assertIn("Lock details — June 2026", b)
        self.assertNotIn('value="lock"', b)


class JournalNumberingTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr("tr_jvnum")
        self.d = Department.objects.create(name="JvNumFund", fund_type="LOCAL",
            category="MINISTRY")

    def test_new_entry_gets_a_number(self):
        exp = Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
            description="jv test", amount=Decimal("100"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        je = JournalEntry.objects.filter(source_type="expense", source_id=exp.id).first()
        self.assertRegex(je.number, r"^JV-2026-\d{6}$")

    def test_numbers_are_unique_and_sequential(self):
        numbers = []
        for i in range(3):
            exp = Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
                description=f"jv seq {i}", amount=Decimal("10"), category="OTHER",
                status="PAID", recorded_by=self.tr, approved_by=self.tr)
            je = JournalEntry.objects.filter(source_type="expense", source_id=exp.id).first()
            numbers.append(int(je.number.split("-")[-1]))
        self.assertEqual(numbers, sorted(numbers))
        self.assertEqual(len(set(numbers)), 3)

    def test_correction_preserves_original_number_in_archive(self):
        cfg = SiteConfig.get(); cfg.archive_replaced_ledger_entries = True; cfg.save()
        exp = Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
            description="jv correction", amount=Decimal("100"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        je1 = JournalEntry.objects.filter(source_type="expense", source_id=exp.id).first()
        original_number = je1.number
        exp.amount = Decimal("200")
        exp.save()
        je2 = JournalEntry.objects.filter(source_type="expense", source_id=exp.id).first()
        self.assertNotEqual(je2.number, original_number)
        arch = JournalEntryArchive.objects.filter(source_type="expense", source_id=exp.id).first()
        self.assertEqual(arch.original_number, original_number)

    def test_number_never_reused(self):
        exp1 = Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
            description="a", amount=Decimal("10"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        je1 = JournalEntry.objects.filter(source_type="expense", source_id=exp1.id).first()
        n1 = je1.number
        exp1.delete()  # removes the journal entry entirely
        exp2 = Expense.objects.create(date=dt.date(2026, 6, 6), department=self.d,
            description="b", amount=Decimal("20"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        je2 = JournalEntry.objects.filter(source_type="expense", source_id=exp2.id).first()
        self.assertNotEqual(je2.number, n1)

    def test_per_year_sequence(self):
        exp_2026 = Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
            description="y2026", amount=Decimal("10"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        exp_2025 = Expense.objects.create(date=dt.date(2025, 6, 5), department=self.d,
            description="y2025", amount=Decimal("10"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        je_2026 = JournalEntry.objects.filter(source_type="expense", source_id=exp_2026.id).first()
        je_2025 = JournalEntry.objects.filter(source_type="expense", source_id=exp_2025.id).first()
        self.assertTrue(je_2026.number.startswith("JV-2026-"))
        self.assertTrue(je_2025.number.startswith("JV-2025-"))

    def test_journal_page_shows_number(self):
        exp = Expense.objects.create(date=dt.date(2026, 6, 5), department=self.d,
            description="visible", amount=Decimal("10"), category="OTHER",
            status="PAID", recorded_by=self.tr, approved_by=self.tr)
        je = JournalEntry.objects.filter(source_type="expense", source_id=exp.id).first()
        c = Client(); c.force_login(self.tr)
        b = c.get(f"/ledger/journal/?start=2026-06-01&end=2026-06-30").content.decode()
        self.assertIn(je.number, b)


class FinancialHealthRegressionTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr("tr_health_regression")
        self.d = Department.objects.create(name="Health regression", fund_type="LOCAL")
        self.c = Client()
        self.c.force_login(self.tr)

    def _receipt(self, **kwargs):
        fields = dict(date=dt.date(2026, 6, 2), amount=Decimal("100"),
                      direction="CREDIT", confirmed=True, channel="BANK",
                      allocation_status="MANUAL", department=self.d)
        fields.update(kwargs)
        return Transaction.objects.create(**fields)

    def test_empty_journal_header_is_detected(self):
        from ledger.services.health import unbalanced_journals
        je = JournalEntry.objects.create(date=dt.date(2026, 6, 1), memo="empty",
                                        source_type="manual")
        bad = unbalanced_journals()
        self.assertEqual([b["entry_id"] for b in bad], [je.pk])
        r = self.c.get("/ledger/health/")
        self.assertContains(r, "Fewer than two lines")
        self.assertNotContains(r, "All clear")

    def test_bank_memo_and_cancelled_zero_amount_not_reported_missing(self):
        from ledger.services.health import missing_source_documents
        memo = self._receipt(manual_receipt=True)
        zero = self._receipt(amount=Decimal("0"))
        self.assertFalse(JournalEntry.objects.filter(source_type="transaction",
                                                     source_id__in=[memo.pk, zero.pk]).exists())
        self.assertEqual(missing_source_documents()["transactions"], [])

    def test_linked_refund_credit_does_not_need_separate_posting(self):
        from cashbook.models import ExpenseRefund
        from ledger.services.posting import rebuild
        from ledger.services.health import missing_source_documents
        credit = self._receipt(excluded_from_income=True)
        exp = Expense.objects.create(date=dt.date(2026, 6, 1), department=self.d,
            description="Refunded item", amount=Decimal("100"), category="OTHER",
            status="PAID", recorded_by=self.tr)
        refund = ExpenseRefund.objects.create(expense=exp, date=credit.date,
            amount=credit.amount, recorded_by=self.tr, bank_transaction=credit)
        rebuild()
        self.assertTrue(JournalEntry.objects.filter(source_type="refund",
                                                    source_id=refund.pk).exists())
        self.assertFalse(JournalEntry.objects.filter(source_type="transaction",
                                                     source_id=credit.pk).exists())
        self.assertEqual(missing_source_documents()["transactions"], [])

    def test_unexplained_shared_ref_without_core_refs_breaks_all_clear(self):
        from ledger.services.health import duplicate_references
        self._receipt(mpesa_ref="DUPLICATE")
        self._receipt(mpesa_ref="DUPLICATE")
        self.assertFalse(duplicate_references()[0]["likely_split"])
        r = self.c.get("/ledger/health/")
        self.assertEqual(len(r.context["duplicate_references_concerning"]), 1)
        self.assertFalse(r.context["all_clear"])

    def test_explicit_nested_split_without_core_refs_is_recognised(self):
        from ledger.services.health import duplicate_references
        original = self._receipt(mpesa_ref="SPLIT")
        child = original.split_into([(self.d, Decimal("40"), None),
                                     (self.d, Decimal("60"), None)])[1]
        child.split_into([(self.d, Decimal("30"), None), (self.d, Decimal("30"), None)])
        self.assertTrue(duplicate_references()[0]["likely_split"])

    def test_missing_posting_counter_reports_receipts_and_expenses(self):
        tx = self._receipt()
        exp = Expense.objects.create(date=dt.date(2026, 6, 1), department=self.d,
            description="Missing item", amount=Decimal("100"), category="OTHER",
            status="PAID", recorded_by=self.tr)
        JournalEntry.objects.filter(source_type="transaction", source_id=tx.pk).delete()
        JournalEntry.objects.filter(source_type="expense", source_id=exp.pk).delete()
        r = self.c.get("/ledger/health/")
        self.assertEqual(r.context["missing_posting_count"], 2)
        self.assertContains(r, '<div class="value">2</div>', html=True)

    def test_rebuild_archives_superseded_voucher_and_keeps_manual(self):
        from ledger.services.posting import rebuild, _entry, _acct
        cfg = SiteConfig.get()
        cfg.archive_replaced_ledger_entries = True
        cfg.save()
        t = self._receipt()
        original = JournalEntry.objects.get(source_type="transaction", source_id=t.pk)
        manual = _entry(dt.date(2026, 6, 1), "manual", "manual", None, [
            (_acct("CASH"), Decimal("1"), Decimal(0)),
            (_acct("INC_OFFERINGS"), Decimal(0), Decimal("1")),
        ])
        rebuild()
        self.assertTrue(JournalEntry.objects.filter(pk=manual.pk, number=manual.number).exists())
        self.assertTrue(JournalEntryArchive.objects.filter(original_number=original.number,
                                                            source_id=t.pk).exists())
        replacement = JournalEntry.objects.get(source_type="transaction", source_id=t.pk)
        self.assertNotEqual(replacement.number, original.number)

    def test_negative_opening_balance_uses_positive_journal_magnitudes(self):
        from ledger.services.posting import rebuild, fund_balance_from_ledger
        self.d.opening_balance = Decimal("-30.52")
        self.d.save()
        rebuild()
        opening = JournalEntry.objects.get(source_type="opening")
        cash = opening.lines.get(account__system_key="CASH")
        self.assertEqual(cash.debit, Decimal(0))
        self.assertEqual(cash.credit, Decimal("30.52"))
        self.assertEqual(fund_balance_from_ledger(self.d), Decimal("-30.52"))

    def test_general_ledger_date_range_preserves_prior_balance(self):
        self._receipt(date=dt.date(2026, 5, 31), amount=Decimal("10.01"))
        self._receipt(date=dt.date(2026, 6, 1), amount=Decimal("2.99"))
        r = self.c.get("/ledger/general-ledger/?account=1000&start=2026-06-01&end=2026-06-30")
        self.assertEqual(r.status_code, 200)
        rows = r.context["rows"]
        self.assertEqual(rows[0]["memo"], "Opening balance brought forward")
        self.assertEqual(rows[0]["balance"], Decimal("10.01"))
        self.assertEqual(rows[-1]["balance"], Decimal("13"))


class FundTransferReversalAtomicityTests(TestCase):
    def setUp(self):
        from cashbook.models import FundTransfer
        ensure_chart()
        self.tr = _tr("transfer_reverse")
        self.source = Department.objects.create(name="Transfer Source", fund_type="LOCAL")
        self.destination = Department.objects.create(name="Transfer Destination", fund_type="LOCAL")
        self.transfer = FundTransfer.objects.create(date=dt.date(2026, 6, 1),
            source=self.source, destination=self.destination, amount=Decimal("100"),
            recorded_by=self.tr)

    def test_stale_instance_cannot_reverse_twice(self):
        from cashbook.models import FundTransfer
        from ledger.services.posting import fund_balance_from_ledger
        stale = FundTransfer.objects.get(pk=self.transfer.pk)
        self.transfer.reverse(self.tr)
        with self.assertRaisesRegex(ValueError, "already been reversed"):
            stale.reverse(self.tr)
        self.assertEqual(FundTransfer.objects.filter(is_reversal=True).count(), 1)
        self.assertEqual(fund_balance_from_ledger(self.source), Decimal(0))
        self.assertEqual(fund_balance_from_ledger(self.destination), Decimal(0))

    def test_save_failure_rolls_back_mirror_and_ledger(self):
        from cashbook.models import FundTransfer
        from unittest.mock import patch
        old_entry = JournalEntry.objects.get(source_type="transfer", source_id=self.transfer.pk)
        save = FundTransfer.save
        def fail_on_original(obj, *args, **kwargs):
            if obj.pk == self.transfer.pk:
                raise RuntimeError("could not mark transfer reversed")
            return save(obj, *args, **kwargs)
        with patch.object(FundTransfer, "save", fail_on_original):
            with self.assertRaises(RuntimeError):
                self.transfer.reverse(self.tr)
        self.transfer.refresh_from_db()
        self.assertFalse(self.transfer.is_reversed)
        self.assertFalse(FundTransfer.objects.filter(is_reversal=True).exists())
        self.assertEqual(JournalEntry.objects.get(source_type="transfer",
            source_id=self.transfer.pk).pk, old_entry.pk)

    def test_mirror_reason_fits_field_even_for_maximum_original_reason(self):
        from cashbook.models import FundTransfer
        limit = FundTransfer._meta.get_field("reason").max_length
        self.transfer.reason = "x" * limit
        self.transfer.save()
        mirror = self.transfer.reverse(self.tr)
        self.assertLessEqual(len(mirror.reason), limit)
        self.assertTrue(mirror.reason.startswith(f"[Reversal of transfer #{self.transfer.pk}]"))


class ClosedFundReconciliationTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr("closed_fund_reconciliation")
        self.fund = Department.objects.create(name="Closed historical fund", fund_type="LOCAL")
        self.c = Client()
        self.c.force_login(self.tr)

    def test_closed_fund_included_and_mismatch_detected(self):
        from ledger.services.health import funds_out_of_balance
        t = Transaction.objects.create(date=dt.date(2026, 6, 1), amount=Decimal("100"),
            direction="CREDIT", confirmed=True, channel="CASH",
            allocation_status="MANUAL", department=self.fund)
        self.fund.active = False
        self.fund.save()
        r = self.c.get("/ledger/reconciliation/")
        self.assertTrue(r.context["all_tie"])
        self.assertEqual([(row["fund"].pk, row["engine"]) for row in r.context["rows"]],
                         [(self.fund.pk, Decimal("100"))])
        JournalEntry.objects.filter(source_type="transaction", source_id=t.pk).delete()
        self.assertEqual(funds_out_of_balance()[0]["fund"], self.fund)
        r = self.c.get("/ledger/reconciliation/")
        self.assertFalse(r.context["all_tie"])
        self.assertEqual(r.context["rows"][0]["diff"], Decimal("100"))

    def test_closed_fund_with_ledger_only_posting_is_not_hidden(self):
        from ledger.services.posting import _entry, _acct
        from ledger.services.health import funds_out_of_balance
        self.fund.active = False
        self.fund.save()
        _entry(dt.date(2026, 6, 1), "stray", "manual", None, [
            (_acct("CASH"), Decimal("25"), Decimal(0), self.fund),
            (_acct("INC_OFFERINGS"), Decimal(0), Decimal("25"), self.fund),
        ])
        self.assertEqual(funds_out_of_balance()[0]["fund"], self.fund)
        r = self.c.get("/ledger/reconciliation/")
        self.assertFalse(r.context["all_tie"])
        self.assertEqual(r.context["rows"][0]["diff"], Decimal("-25"))
