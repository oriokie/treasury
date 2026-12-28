"""The petty cash register and the bank queue must agree on every float movement."""
import csv
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from cashbook.models import (AdvanceTopUp, Expense, ExpenseRefund, PettyCashBankDeposit,
                             PettyCashTopUp, StaffAdvance)
from cashbook.services.treasury_position import petty_balance_asof
from core.models import PeriodLock
from departments.models import Department
from giving.models import Transaction
from giving.test_atomicity import _tr
from ledger.models import JournalEntry
from ledger.services import posting


class PettyRegisterTests(TestCase):
    period = {"start": "2026-06-01", "end": "2026-06-30"}

    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Youth outreach")
        PettyCashTopUp.objects.create(date=date(2026, 5, 31), amount=12000, recorded_by=self.user)
        self.expense = Expense.objects.create(
            date=date(2026, 6, 2), description="Coach fare", voucher_no="PC-030",
            department=self.fund, recorded_by=self.user, paid_from_petty_cash=True,
            status=Expense.Status.PAID, amount=Decimal("1200.25"))
        ExpenseRefund.objects.create(
            date=date(2026, 6, 3), expense=self.expense, to_petty_cash=True,
            amount=100, note="Unused ticket", recorded_by=self.user)
        self.deposit = PettyCashBankDeposit.objects.create(
            date=date(2026, 6, 30), amount=8500, note="Slip 343", recorded_by=self.user)

    def register(self, **params):
        return self.client.get(reverse("petty_cash"), {**self.period, **params})

    def test_search_preserves_period_and_running_balances(self):
        page = self.register(kind="expense", q="pc-030")
        self.assertContains(page, 'class="rpt-mast no-print"')
        self.assertContains(page, "Check cash count")
        self.assertNotContains(page, "pc-hero")
        ctx = page.context
        self.assertEqual(ctx["opening"], 12000)
        self.assertEqual(ctx["cash_in"], 100)
        self.assertEqual(ctx["cash_out"], Decimal("9700.25"))
        self.assertEqual(ctx["closing"], Decimal("2399.75"))
        self.assertEqual(ctx["closing"], petty_balance_asof(ctx["end"]))
        self.assertEqual(ctx["selected_in"], 0)
        self.assertEqual(ctx["selected_out"], Decimal("1200.25"))
        self.assertEqual([m["balance"] for m in ctx["rows"]], [Decimal("10799.75")])
        self.assertEqual(ctx["pending_count"], 1)
        for q, kinds in [("1,200.25", ["expense"]), ("unused", ["refund"]),
                         ("OUTREACH", ["refund", "expense"]), ("Missing", [])]:
            with self.subTest(q=q):
                self.assertEqual([m["kind"] for m in self.register(q=q).context["rows"]], kinds)

    def test_advance_and_later_topup_have_separate_balances(self):
        adv = StaffAdvance.objects.create(
            date_issued=date(2026, 6, 4), from_petty_cash=True, amount=1600,
            staff_name="Peter", department=self.fund, issued_by=self.user,
            settled_on=date(2026, 6, 8), returned_to_petty=150)
        AdvanceTopUp.objects.create(advance=adv, date=date(2026, 6, 6), amount=100)
        ctx = self.register(q="Peter").context
        self.assertEqual([m["kind"] for m in ctx["selected"]],
                         ["advance", "advance_topup", "advance_return"])
        for m in ctx["selected"]:
            self.assertEqual(m["balance"], petty_balance_asof(m["date"]))
        self.assertEqual(ctx["closing"], petty_balance_asof(ctx["end"]))

    def test_exports_and_print_include_all_matches_across_pages(self):
        PettyCashTopUp.objects.bulk_create([
            PettyCashTopUp(date=date(2026, 6, 4), amount=10, note=f"Box {i}", recorded_by=self.user)
            for i in range(52)])
        filters = {"kind": "topup", "q": "Box"}
        page = self.register(**filters)
        self.assertEqual(len(page.context["rows"]), 50)
        self.assertEqual(page.context["rows"][0]["desc"], "Top-up — Box 51")
        self.assertContains(page, "kind=topup&amp;q=Box&amp;page=2")
        self.assertEqual(len(self.register(**filters, page=2).context["rows"]), 2)
        printed = self.register(**filters, print="1", page=2)
        self.assertEqual(len(printed.context["rows"]), 52)
        self.assertNotContains(printed, "data-pc-delete")
        self.assertContains(printed, "data-print-register")
        data = self.register(**filters, export="csv", page=2)
        rows = list(csv.reader(StringIO(data.content.decode())))
        self.assertEqual(len(rows), 54)
        self.assertEqual(rows[1][1], "Top-up — Box 0")
        self.assertEqual(Decimal(rows[-2][-1]), Decimal("11419.75"))
        self.assertEqual(rows[-1][1], "Matching totals")
        self.assertEqual(Decimal(rows[-1][3]), 520)
        xlsx = self.register(**filters, export="xlsx")
        book = load_workbook(BytesIO(xlsx.content), read_only=True)
        cells = [v for row in book.active.values for v in row if isinstance(v, str)]
        book.close()
        self.assertEqual(sum("Top-up — Box" in v for v in cells), 52)
        self.assertIn("Matching totals", cells)
        self.assertNotIn("Coach fare", cells)
        full = self.register(export="csv")
        self.assertContains(full, "Opening balance")
        self.assertContains(full, "Closing balance")

    def test_locked_and_read_only_controls(self):
        auditor = User.objects.create_user("pc_auditor")
        auditor.groups.add(Group.objects.get_or_create(name="Auditor")[0])
        self.client.force_login(auditor)
        page = self.register()
        self.assertContains(page, "Slip 343")
        for control in ('class="pc-entry"', "data-pc-delete", "Find bank credit"):
            self.assertNotContains(page, control)
        self.client.force_login(self.user)
        page = self.register(kind="unlinked")
        self.assertEqual(len(page.context["rows"]), 1)
        self.assertContains(page, "Find bank credit")
        PeriodLock.objects.create(year=2026, month=6, locked_by=self.user)
        page = self.register(kind="unlinked")
        self.assertContains(page, "Locked")
        self.assertNotContains(page, "Find bank credit")
        self.assertNotContains(page, "data-pc-delete")


class PettyCreditMatchingTests(TestCase):
    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        posting.ensure_chart()
        self.day = date(2026, 6, 30)
        PettyCashTopUp.objects.create(date=self.day, amount=10000, recorded_by=self.user)
        self.dep = PettyCashBankDeposit.objects.create(
            date=self.day, amount=8500, recorded_by=self.user, note="Slip A")
        self.credit = self.line("CREDIT-A")

    def line(self, ref):
        return Transaction.objects.create(
            date=date(2026, 7, 1), channel="BANK", direction="CREDIT", amount=8500,
            core_ref=ref, confirmed=True, allocation_status="REVIEW")

    def claim(self, txn, **fields):
        return self.client.post(reverse("queue_claim", args=[txn.pk]),
                                {"kind": "petty_to_bank", **fields})

    def test_link_retains_original_date_and_never_reduces_float_twice(self):
        page = self.client.get(reverse("queue"), {"q": "8500.00"})
        self.assertContains(page, "Link petty cash deposit")
        self.assertContains(page, "Slip A")
        self.assertNotContains(page, "Return petty cash to bank")
        journal = JournalEntry.objects.filter(source_type="transaction", source_id=self.credit.pk)
        self.assertTrue(journal.exists())
        match = {"petty_deposit": self.dep.pk, "deposit_amount": "8500.00"}
        self.assertRedirects(self.claim(self.credit, **match), reverse("queue"))
        self.dep.refresh_from_db()
        self.credit.refresh_from_db()
        self.assertEqual(self.dep.bank_transaction, self.credit)
        self.assertEqual(self.dep.date, self.day)
        self.assertEqual(self.dep.note, "Slip A")
        self.assertEqual(self.credit.claimed_by, self.user)
        self.assertTrue(self.credit.is_banking and self.credit.excluded_from_income)
        self.assertEqual(self.credit.allocation_status, "MANUAL")
        self.assertFalse(journal.exists())
        self.assertEqual(Transaction.objects.signed_cash_total(), 0)
        self.assertEqual(petty_balance_asof(self.day), 1500)
        self.assertEqual(petty_balance_asof(self.credit.date), 1500)
        self.assertEqual(self.claim(self.credit, **match).status_code, 404)
        other = self.line("CREDIT-B")
        self.claim(other, **match)
        other.refresh_from_db()
        self.assertEqual(other.allocation_status, "REVIEW")
        self.assertEqual(PettyCashBankDeposit.objects.count(), 1)
        page = self.client.get(reverse("petty_cash"), {
            "start": self.day, "end": self.day, "q": "CREDIT-A"})
        self.assertContains(page, "Linked")
        self.assertEqual(page.context["pending_count"], 0)

    def test_equal_amount_requires_choice_even_with_enough_cash(self):
        PettyCashTopUp.objects.create(date=self.day, amount=9000, recorded_by=self.user)
        self.claim(self.credit)
        self.assertEqual(PettyCashBankDeposit.objects.count(), 1)
        self.claim(self.credit, petty_deposit="new", deposit_amount="8500.00")
        self.assertEqual(PettyCashBankDeposit.objects.count(), 2)
        self.dep.refresh_from_db()
        self.assertIsNone(self.dep.bank_transaction_id)
        self.assertEqual(petty_balance_asof(self.credit.date), 2000)
        self.assertFalse(JournalEntry.objects.filter(
            source_type="transaction", source_id=self.credit.pk).exists())

    def test_ineligible_or_stale_matches_cannot_create_a_new_movement(self):
        for day, amount, submitted in [
                (self.day, 8500, "8499.99"), (self.day, 8499, "8500.00"),
                (date(2026, 7, 2), 8500, "8500.00")]:
            with self.subTest(day=day, amount=amount, submitted=submitted):
                PettyCashBankDeposit.objects.filter(pk=self.dep.pk).update(date=day, amount=amount)
                self.claim(self.credit, petty_deposit=self.dep.pk, deposit_amount=submitted)
                self.credit.refresh_from_db()
                self.assertEqual(self.credit.allocation_status, "REVIEW")
                self.assertEqual(PettyCashBankDeposit.objects.count(), 1)
                self.assertIsNone(PettyCashBankDeposit.objects.get().bank_transaction_id)

    def test_both_dates_must_be_open(self):
        for month in [6, 7]:
            with self.subTest(month=month):
                lock = PeriodLock.objects.create(year=2026, month=month, locked_by=self.user)
                self.claim(self.credit, petty_deposit=self.dep.pk, deposit_amount="8500.00")
                self.credit.refresh_from_db()
                self.dep.refresh_from_db()
                self.assertIsNone(self.dep.bank_transaction_id)
                self.assertEqual(self.credit.allocation_status, "REVIEW")
                lock.delete()
