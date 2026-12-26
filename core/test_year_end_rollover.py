"""Close the first set of books, post in January and reproduce 31 December."""
import datetime as dt
import io
from decimal import Decimal as D
from unittest.mock import patch

import openpyxl
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, FundTransfer, StaffAdvance
from core.models import (FundCarryForward, HistoricalMonth, HistoricalYear, PeriodLock,
                         SiteConfig, YearEndClose, blocked_reasons, period_locked)
from core.services.period_close import period_close_checklist
from departments.models import Department
from envelopes.models import Envelope
from giving.models import Transaction
from ledger.models import JournalEntry
from ledger.services import posting
from reports.services import balances
from statements.models import BankReconciliation


DEC = dt.date(2024, 12, 31)
JAN = dt.date(2025, 1, 1)


class YearEndRolloverTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("first-tr", password="x")
        self.second = User.objects.create_superuser("second-tr", password="x")
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Ministry", opening_balance=D("1210.25"))
        self.child = Department.objects.create(name="Music", parent=self.fund,
                                               opening_balance=D("-10.10"))
        self.trust = Department.objects.create(name="Trust", fund_type="TRUST")
        self.controls = reverse("controls")

    def _action(self, action="close_year", year=2024):
        res = self.client.post(self.controls, {"action": action, "close_year": year})
        self.assertEqual(res.status_code, 302)

    def _credit(self, fund, amount, day=DEC):
        return Transaction.objects.create(
            date=day, department=fund, amount=D(amount), channel="CASH",
            direction="CREDIT", allocation_status="MANUAL")

    def _expense(self, amount, day=DEC, category="OTHER"):
        return Expense.objects.create(
            date=day, department=self.fund, amount=D(amount), category=category,
            description="December payment", status="PAID", recorded_by=self.user)

    def _transfer(self, day=DEC):
        FundTransfer.objects.create(
            date=day, source=self.fund, destination=self.child, amount=D("19.05"),
            recorded_by=self.user)

    def _dual(self):
        cfg = SiteConfig.get()
        cfg.require_dual_yearend = True
        cfg.save()
        self._action()
        return YearEndClose.objects.get(year=2024)

    def test_founding_amounts_are_not_reposted_or_double_counted(self):
        self._credit(self.fund, "100.33")
        self._credit(self.trust, "34.99")
        self._transfer()
        self._expense("15.15")
        expected = {self.fund.pk: D("1276.38"), self.child.pk: D("8.95"),
                    self.trust.pk: D("34.99")}
        before = balances.brought_forward_map(expected, JAN)
        self.assertEqual(before, expected)
        self._action()
        self._action()
        close = YearEndClose.objects.get(year=2024)
        self.assertEqual(close.lines.count(), 3)
        self.assertEqual(dict(close.lines.values_list("department_id", "closing_balance")), expected)
        self.assertEqual(close.total_carried, sum(expected.values()))
        self.assertEqual(PeriodLock.objects.filter(year=2024).count(), 12)
        self.assertIsNone(period_locked(JAN))
        self._credit(self.fund, "99.01", JAN)
        self._transfer(JAN)
        self.assertEqual(balances.brought_forward_map(expected, JAN), before)
        jan = balances.department_summary(JAN, JAN, consolidated=False)
        self.assertEqual({r["department"].pk: r["opening"] for r in jan}, expected)
        self.assertEqual(sum(r["closing"] for r in jan), sum(expected.values()) + D("99.01"))
        self.fund.refresh_from_db()
        self.assertEqual(self.fund.opening_balance, D("1210.25"))
        self.assertFalse(JournalEntry.objects.filter(source_type="opening").exists())

    def test_close_preview_flags_missing_or_stale_founding_journal_until_reviewed(self):
        self._credit(self.fund, "100.33")
        query = {"close_year": DEC.year}
        page = self.client.get(self.controls, query)
        self.assertEqual(page.context["opening_differences"], 2)
        self.assertContains(page, "Check founding balances before closing")
        self.assertFalse(JournalEntry.objects.filter(source_type="opening").exists())
        self.client.post(reverse("ledger_rebuild"))
        self.assertTrue(self.client.get(reverse("ledger_reconciliation"),
                                        {"end": DEC}).context["all_tie"])
        self.assertNotContains(self.client.get(self.controls, query),
                               "Check founding balances before closing")
        # The total is unchanged. Looking at the sum alone would miss this.
        Department.objects.filter(pk=self.fund.pk).update(opening_balance=D("1209.25"))
        Department.objects.filter(pk=self.child.pk).update(opening_balance=D("-9.10"))
        self.assertEqual(self.client.get(self.controls, query).context["opening_differences"], 2)

    def test_recorded_close_is_read_from_the_signed_lines(self):
        self._action()
        Department.objects.create(name="New January department")
        with patch("core.views.ControlsView._rows", side_effect=AssertionError("live preview")):
            result = self.client.get(self.controls, {"close_year": "2024"})
        self.assertEqual(result.context["cf_total"], D("1200.15"))
        self.assertEqual(len(result.context["cf_rows"]), 3)
        self.assertNotContains(result, 'value="unlock"')
        self.assertContains(result, "Recorded closing balance")

    def test_backdating_and_partial_unlock_do_not_break_close(self):
        self._action()
        earlier = dt.date(2023, 7, 8)
        self.client.post(self.controls, {"action": "unlock", "month": 12, "year": 2024})
        self.assertTrue(PeriodLock.objects.filter(year=2024, month=12).exists())
        self.assertIsNotNone(period_locked(earlier))
        self.assertEqual(set(blocked_reasons([earlier, DEC, JAN])), {earlier, DEC})
        for day in [earlier, DEC, JAN]:
            self.client.post(reverse("expense_batch"), {
                "date": day.isoformat(), "department": self.fund.pk, "method": "CASH",
                "category": "OTHER", "line_description": ["Supplies"], "line_amount": ["1.50"],
                "line_category": [""], "line_charge": [""]})
        self.assertEqual(list(Expense.objects.values_list("date", flat=True)), [JAN])

    def test_reopening_must_proceed_latest_first(self):
        self._action()
        self._action(year=2025)
        self._action("reopen_year", 2024)
        self.assertEqual(YearEndClose.effective().count(), 2)
        self._action("reopen_year", 2025)
        self._action("reopen_year", 2024)
        self.assertFalse(YearEndClose.objects.exists())
        self.assertFalse(PeriodLock.objects.exists())

    def test_confirm_requires_the_same_amount_for_each_fund(self):
        close = self._dual()
        self.assertFalse(close.is_effective)
        self.assertIsNone(period_locked(DEC))
        self._transfer()  # Total unchanged, fund amounts different.
        self.client.force_login(self.second)
        self._action("confirm_close")
        close.refresh_from_db()
        self.assertIsNone(close.confirmed_by)
        self.assertFalse(close.is_effective)
        self.assertFalse(PeriodLock.objects.exists())
        response = self.client.get(self.controls, {"close_year": 2024})
        self.assertContains(response, "original balances have changed")
        self.assertNotContains(response, 'value="confirm_close"')
        self._action("cancel_close")
        self.client.force_login(self.user)
        self._action()
        self._credit(self.trust, "504", JAN)  # Next-year movements are fine.
        self.client.force_login(self.second)
        self._action("confirm_close")
        self._action("confirm_close")
        close = YearEndClose.objects.get()
        self.assertTrue(close.is_effective)
        self.assertEqual(close.confirmed_by, self.second)
        self.assertEqual(close.lines.get(department=self.child).closing_balance, D("8.95"))
        self.assertEqual(close.total_carried, D("1200.15"))
        self.assertEqual(PeriodLock.objects.count(), 12)

    def test_legacy_pending_close_can_restart_without_losing_prior_locks(self):
        PeriodLock.objects.create(year=2024, month=1, locked_by=self.user)
        close = YearEndClose.objects.create(year=2024, closed_by=self.user)
        self.client.force_login(self.second)
        self._action("confirm_close")
        self.assertFalse(close.is_effective)
        self._action("reopen_year")
        self.assertTrue(YearEndClose.objects.exists())
        self._action("cancel_close")
        self.assertFalse(YearEndClose.objects.exists())
        self.assertTrue(PeriodLock.objects.filter(year=2024, month=1).exists())

    def test_failed_finalization_rolls_back_every_step(self):
        with patch("core.views.ControlsView._snapshot_historical_year", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self._action()
        self.assertFalse(YearEndClose.objects.exists())
        self.assertFalse(FundCarryForward.objects.exists())
        self.assertFalse(PeriodLock.objects.exists())
        self._action()
        self.assertEqual(PeriodLock.objects.count(), 12)

    def test_failed_dual_finalization_retains_only_the_original_proposal(self):
        close = self._dual()
        self.client.force_login(self.second)
        with patch("core.views.ControlsView._snapshot_historical_year", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self._action("confirm_close")
        close.refresh_from_db()
        self.assertIsNone(close.confirmed_at)
        self.assertIsNone(close.confirmed_by)
        self.assertIsNotNone(close.proposed_balances)
        self.assertFalse(close.is_effective)
        self.assertFalse(PeriodLock.objects.exists())
        self._action("confirm_close")
        self.assertTrue(close.is_effective)

    def test_no_premature_empty_or_invalid_close(self):
        with patch("core.views.timezone.localdate", return_value=dt.date(2024, 12, 30)):
            self._action()
            self.assertFalse(YearEndClose.objects.exists())
            self.assertNotContains(self.client.get(self.controls, {"close_year": 2024}),
                                   'value="close_year"')
        for fields in ({"close_year": "bad"}, {"year": "weird"}, {"checklist_month": "13"}):
            self.assertEqual(self.client.get(self.controls, fields).status_code, 400)
        self.assertEqual(self.client.post(self.controls, {"action": "lock", "year": 2024,
                                                          "month": 14}).status_code, 400)
        Department.objects.all().delete()
        self._action()
        self.assertFalse(YearEndClose.objects.exists())
        self.assertFalse(PeriodLock.objects.exists())

    def test_annual_and_monthly_totals_agree_after_corrections(self):
        self._credit(self.trust, "500.04")
        self._expense("120.50", category="LOAN_REPAYMENT")
        self._expense("75.30")
        self._action()
        self.assertEqual(HistoricalMonth.objects.filter(year=2024).count(), 12)
        self.assertEqual(HistoricalMonth.objects.get(year=2024, month=12).expenditure, D("75.30"))
        self.assertEqual(HistoricalYear.objects.get(year=2024).expenditure, D("75.30"))
        self._action("reopen_year")
        Transaction.objects.all().delete()
        Expense.objects.all().delete()
        self._action()
        month = HistoricalMonth.objects.get(year=2024, month=12)
        self.assertEqual((month.collection, month.trust_fund, month.expenditure), (0, 0, 0))

    def test_closed_comparisons_reject_edits_deletes_and_imports(self):
        self._credit(self.trust, "921.04")
        self._action()
        year = HistoricalYear.objects.get(year=2024)
        month = HistoricalMonth.objects.get(year=2024, month=12)
        url = reverse("historical_manage")
        for payload in [
                {"year": 2024}, {"action": "save_month", "year": 2024, "month": 12},
                {"action": "delete", "year": 2023, "pk": year.pk},
                {"action": "delete_month", "year": 2023, "pk": month.pk},
                {"action": "delete_year_all", "year": 2024}]:
            self.assertEqual(self.client.post(url, payload).status_code, 302)
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["Year", "Month", "Collection", "Trust", "Expenditure"])
        sheet.append([2024, 12, 0, 0, 0])
        sheet.append([2023, 1, 22, 11, 0])
        upload = io.BytesIO()
        upload.name = "history.xlsx"
        workbook.save(upload)
        upload.seek(0)
        self.client.post(url, {"action": "import", "file": upload})
        year.refresh_from_db()
        month.refresh_from_db()
        self.assertEqual(year.collection, D("921.04"))
        self.assertEqual(month.collection, D("921.04"))
        self.assertEqual(HistoricalYear.objects.get(year=2023).collection, 22)
        self.assertNotContains(self.client.get(url), "Delete all 2024 data")

    def test_fund_import_rechecks_year_lock_on_apply(self):
        session = self.client.session
        session["fund_structure_plan"] = [
            dict(name="AFTER CLOSE", parent="", opening=200, ftype="LOCAL", cat="MINISTRY",
                 exists=False)]
        session.save()
        self._action()
        self.client.post(reverse("fund_structure_import"), {"apply": "1"})
        self.assertFalse(Department.objects.filter(name="AFTER CLOSE").exists())

    def test_consolidation_cannot_move_next_year_money_into_december(self):
        self._credit(self.child, "90.10")
        self._credit(self.child, "50.00", JAN)
        url = reverse("department_consolidate", args=[self.fund.pk])
        with patch("django.utils.timezone.localdate", return_value=DEC):
            self.assertEqual(self.client.get(url).context["total"], D("80.00"))
            self._action()
            self.client.post(url)
        self.assertFalse(FundTransfer.objects.exists())
        with patch("django.utils.timezone.localdate", return_value=JAN):
            self.client.post(url)
        self.assertEqual(FundTransfer.objects.get().amount, D("130.00"))
        self.assertEqual(balances.fund_balance(self.child, DEC), D("80.00"))

    def test_open_bank_credit_cannot_relabel_a_closed_envelope(self):
        env = Envelope.objects.create(date=DEC, receipt_no="Y1", contributor_name="Synthetic",
                                      channel="CASH", total=20, recorded_by=self.user)
        self._action()
        credit = self._credit(self.fund, "20", JAN)
        self.client.post(reverse("reconcile_apply"), {
            "to_bank": [env.pk], "pair": [f"env:{env.pk}:bank:{credit.pk}"]})
        env.refresh_from_db()
        credit.refresh_from_db()
        self.assertEqual(env.channel, "CASH")
        self.assertIsNone(env.bank_transaction_id)
        self.assertEqual(credit.department_id, self.fund.pk)

    def test_ledger_cutoff_propagates_to_variance_and_exports(self):
        self._credit(self.fund, "24.24")
        self._credit(self.trust, "12.60")
        self._transfer()
        self._expense("10.01")
        posting.rebuild()
        url = reverse("ledger_reconciliation")
        before = self.client.get(url, {"end": DEC.isoformat()})
        self.assertTrue(before.context["all_tie"])
        self.assertContains(before, "As at 31 Dec 2024")
        self.assertContains(before, "export=xlsx&amp;end=2024-12-31")
        self.assertEqual(before.context["eq"]["assets"], D("1226.98"))
        self._credit(self.fund, "94.44", JAN)
        self._credit(self.trust, "10.00", JAN)
        self._transfer(JAN)
        self._expense("35.00", JAN)
        after = self.client.get(url, {"end": DEC.isoformat()})
        self.assertEqual(after.context["rows"], before.context["rows"])
        self.assertEqual(after.context["eq"], before.context["eq"])
        self.assertNotEqual(self.client.get(url).context["eq"], before.context["eq"])
        for export in ("csv", "xlsx"):
            response = self.client.get(url, {"end": DEC.isoformat(), "export": export})
            self.assertIn("2024-12-31", response["Content-Disposition"])
        self.assertEqual(self.client.get(url, {"end": "not-a-date"}).status_code, 400)

    def test_january_unposted_item_does_not_flag_december_ledger_or_checklist(self):
        self._credit(self.fund, "15.55")
        posting.rebuild()
        january = self._credit(self.fund, "10", JAN)
        JournalEntry.objects.filter(source_type="transaction", source_id=january.pk).delete()
        items = {i["key"]: i for i in period_close_checklist(2024, 12)}
        self.assertTrue(items["fund_balances"]["ok"])
        self.assertFalse(self.client.get(reverse("ledger_reconciliation")).context["all_tie"])
        variance = reverse("ledger_fund_variance", args=[self.fund.pk])
        details = self.client.get(variance, {"end": DEC.isoformat()})
        self.assertEqual(details.context["diff"], 0)
        self.assertEqual(details.context["issues"], [])
        self.assertEqual(self.client.get(variance).context["diff"], 10)

    def test_expense_only_first_year_keeps_opening_on_rebuild(self):
        self._expense("10.01")
        posting.rebuild()
        before = posting.accounting_equation(end=DEC)
        self.assertEqual(before["assets"], D("1190.14"))
        self._action()
        self._credit(self.fund, "3000", JAN)
        posting.rebuild()
        self.assertEqual(posting.accounting_equation(end=DEC), before)

    def test_checklist_uses_month_end_and_the_latest_worksheet(self):
        def bank_ok():
            return next(i["ok"] for i in period_close_checklist(2024, 12)
                        if i["key"] == "bank_reconciliation")
        for day, amount, ok in [(DEC.replace(day=30), 50, False), (DEC, 50, True),
                                (DEC, 43, False)]:
            BankReconciliation.objects.create(statement_date=day, bank_balance=50,
                                               book_balance=amount, created_by=self.user)
            self.assertEqual(bank_ok(), ok)

    def test_balanced_worksheet_must_still_match_the_month_end_cash_book(self):
        def cash_check():
            return next(i for i in period_close_checklist(2024, 12)
                        if i["key"] == "cashbook_equals_bank")

        sheet = BankReconciliation.objects.create(
            statement_date=DEC, bank_balance=D("1210.15"),
            book_balance=D("1200.15"), created_by=self.user)
        self.assertFalse(cash_check()["ok"])
        sheet.items.create(kind="UNPRESENTED", effect="SUBTRACT", amount=D("10.00"))
        self._credit(self.child, "80.50", JAN)
        # Adjusted bank equals cash on 31 December, even after January receipts.
        self.assertTrue(cash_check()["ok"])
        self._credit(self.child, "0.01", DEC)
        stale = cash_check()
        self.assertFalse(stale["ok"])
        self.assertIn("1,200.16", stale["detail"])
        self.assertIn("1,200.15", stale["detail"])
        sheet.refresh_from_db()
        self.assertEqual(sheet.book_balance, D("1200.15"))
        self.assertTrue(sheet.is_reconciled)

    def test_january_advance_return_does_not_clear_december(self):
        StaffAdvance.objects.create(staff_name="Test", amount=200, date_issued=DEC,
                                    department=self.fund, issued_by=self.user,
                                    returned_to_petty=200, settled_on=JAN, status="CLOSED")
        items = {i["key"]: i for i in period_close_checklist(2024, 12)}
        self.assertFalse(items["advances"]["ok"])
