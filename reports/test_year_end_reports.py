"""A first 31 December statement must survive ordinary January activity."""
import datetime as dt
import io
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from assets.models import FixedAsset
from cashbook.models import (Accrual, Expense, ExpenseRefund, Payable,
                             PaymentInstrument, Prepayment, StaffAdvance)
from cashbook.services.payments import apply_event, auto_clear_cheques_for_debits
from cashbook.services.treasury_position import (
    outstanding_bank_advances_total, unpresented_cheques_total)
from core.forms import SiteConfigForm
from core.metrics import metrics
from core.models import FundCarryForward, PeriodLock, SiteConfig, YearEndClose
from core.reporting import ReportContext
from core.reporting.component_library import CashPositionComponent
from core.services.backup import full_excel_export_response
from departments.models import Department
from giving.models import Transaction
from reports.registry_test_utils import RegistryCase, make_treasurer
from reports.services import balances, cash_reports
from statements.models import BankEvent, BankReconciliation, StatementImport

START = dt.date(2026, 1, 1)
END = dt.date(2026, 12, 31)
NEXT = dt.date(2027, 1, 1)


class YearEndReports(RegistryCase, TestCase):
    def setUp(self):
        self.u = make_treasurer("year_end_reports")
        self.client.force_login(self.u)
        self.fund = Department.objects.create(
            name="Community Hall", fund_type="LOCAL", opening_balance=D("800.14"))

    def receipt(self, date, amount, **kw):
        params = dict(date=date, amount=D(amount), department=self.fund,
                      direction="CREDIT", confirmed=True, channel="BANK",
                      allocation_status="MANUAL")
        return Transaction.objects.create(**{**params, **kw})

    def claim(self, date, amount, **kw):
        return Expense.objects.create(
            date=date, description="Repairs", amount=D(amount), department=self.fund,
            status=kw.pop("status", "APPROVED"), recorded_by=self.u, **kw)

    def statement(self, date, amount):
        return StatementImport.objects.create(
            status="DONE", uploaded_by=self.u, filename=f"{date}.csv",
            stmt_last_date=date, stmt_closing_balance=D(amount))

    def worksheet(self, date, amount, book=None):
        return BankReconciliation.objects.create(
            statement_date=date, created_by=self.u,
            bank_balance=D(amount), book_balance=book)

    def test_cash_book_and_registry_open_with_prev_close_without_inflating_receipts(self):
        self.receipt(END, "230.45")
        exp = self.claim(END, "180.02")
        self.receipt(END, "1000", is_reversed=True)
        self.receipt(END, "1000", is_reversal=True)
        self.receipt(END, "600", confirmed=False)
        dec = cash_reports.cash_book(START, END)
        self.assertEqual(dec["closing"], D("850.57"))
        self.assertEqual(cash_reports.cash_book(NEXT, NEXT)["closing"], dec["closing"])
        self.receipt(NEXT, "320.05")
        ExpenseRefund.objects.create(date=NEXT, expense=exp, amount=D("6.22"),
                                     recorded_by=self.u)
        jan = cash_reports.cash_book(NEXT, NEXT)
        self.assertEqual(jan["opening"], dec["closing"])
        self.assertEqual(jan["closing"], D("1176.84"))
        self.assertEqual(cash_reports.cash_book(START, END), dec)
        self.assertEqual(balances.fund_balance(self.fund, END), dec["closing"])
        self.assertEqual(balances.fund_balance(self.fund, NEXT), jan["closing"])
        self.assertEqual(metrics.opening_cash_position(), D("800.14"))
        ctx = ReportContext.for_period(NEXT, NEXT)
        self.assertEqual(ctx.metric("opening_cash_position"), dec["closing"])
        position = self.kv(CashPositionComponent().build(ctx, {}))
        self.assertEqual(position["Opening cash position"], dec["closing"])
        report = self.render("cash_book_v2", start=NEXT, end=NEXT).sections[0]
        self.assertEqual(report.rows[0].cells["balance"], dec["closing"])
        self.assertEqual(report.total.cells["credit"], D("326.27"))
        self.assertEqual(report.total.cells["balance"], jan["closing"])

    def test_year_workbook_preserves_decimal_opening_and_excludes_double_banking(self):
        self.receipt(END, "230.45")
        from members.models import Member
        member = Member.objects.create(name="Miriam Example")
        self.receipt(NEXT, "320.05", channel="CASH", member=member)
        self.receipt(NEXT, "320.05", is_banking=True, department=None)
        self.claim(NEXT, "40.14")
        book = load_workbook(io.BytesIO(full_excel_export_response(2027).content))
        rows = list(book["Cash Book"].values)[4:]
        self.assertEqual(rows[0][-1], 1030.59)
        self.assertEqual(rows[-1][-1], 1310.50)
        self.assertEqual(rows[1][1:3], (member.name, self.fund.name))
        summary = {r[0]: r[1] for r in list(book["Summary"].values)[4:]}
        self.assertEqual(summary["Opening fund balances (sum)"], rows[0][-1])
        self.assertEqual(summary["Closing fund balances (sum)"], rows[-1][-1])

    def test_january_payment_does_not_move_december_bank_or_erase_unpaid_voucher(self):
        self.receipt(END, "300.78")
        exp = self.claim(END, "70.19", method="BANK")
        self.claim(END, "30.24", method="BANK", status="PAID")  # legacy, no paid date
        before = balances.bank_position(END)
        self.assertEqual(before["system_balance"], D("270.54"))
        exp.status, exp.paid_date = "PAID", NEXT
        exp.save()
        self.claim(NEXT, "300.30", status="PENDING")
        self.assertEqual(balances.bank_position(END)["system_balance"], D("270.54"))
        self.assertEqual(balances.bank_position(NEXT)["system_balance"], D("200.35"))
        out = self.render("expenses_v2", start=START, end=END)
        self.assertEqual(self.section(out, "expenses_outstanding").total.cells["amount"],
                         D("70.19"))
        self.assertEqual(list(cash_reports.expense_analysis(NEXT, NEXT)["outstanding"]
                              .values_list("amount", flat=True)), [D("300.30")])

    def test_bank_fallback_live_balance_and_suspects_observe_cutoff(self):
        self.statement(NEXT, "9999")
        self.assertIsNone(balances.bank_position(END)["statement_balance"])
        first = self.statement(END, "500.20")
        self.receipt(END, "130.30", allocation_status="REVIEW", department=None)
        self.receipt(NEXT, "20.12", allocation_status="REVIEW", department=None)
        for day, value in [(END, "480.20"), (NEXT, "9998")]:
            BankEvent.objects.create(
                cbs_transaction_id=str(day), balance_at=day,
                cleared_balance=D(value), status="PROCESSED")
        pos = cash_reports.bank_position_report(END)
        self.assertEqual(pos["stmt"], first)
        self.assertEqual(pos["statement_balance"], D("500.20"))
        self.assertEqual(pos["live_balance"]["balance"], D("480.20"))
        self.assertEqual([x["date"] for x in pos["suspects"]], [END])
        for params in ({"start": START, "end": END}, {"as_of": END}):
            r = self.render("bank_position_v2", **params)
            pairs = self.kv(self.section(r, "bank_position_summary"))
            self.assertEqual(pairs["System bank balance"], D("130.30"))
            self.assertEqual(pairs["Difference"], D("369.90"))
            self.assertEqual(pairs["Live cleared balance (bank feed)"], D("480.20"))
        ws = self.workbook("bank_position_v2", start=START, end=END).active
        self.assertTotal(ws, "System bank balance", D("130.30"))

    def test_latest_eligible_worksheet_wins_same_day_and_next_month_is_excluded(self):
        self.worksheet(NEXT, "5000")
        self.assertIsNone(cash_reports.reconciliation_summary(START, END)["rec"])
        self.worksheet(END, "800")
        rec = self.worksheet(END, "950.74", D("900.62"))
        rec.items.create(description="Uncleared cheque", amount=D("50.12"), effect="SUBTRACT")
        data = cash_reports.reconciliation_summary(START, END)
        self.assertEqual(data["rec"], rec)
        self.assertEqual(data["rec_variance"], D("0"))
        report = self.render("reconciliation_v2", as_of=END)
        pairs = self.kv(self.section(report, "reconciliation_summary"))
        self.assertEqual(pairs["Balance per bank statement"], D("950.74"))
        self.assertEqual(pairs["Variance"], 0)
        ws = self.workbook("reconciliation_v2", start=START, end=END).active
        self.assertIsNotNone(self.find_row(ws, "Balance per bank statement", 950.74))
        self.assertIsNone(cash_reports.reconciliation_summary(NEXT, NEXT)["rec_variance"])

    def test_future_prepayments_and_settled_obligations_keep_historical_position(self):
        old = Payable.objects.create(
            department=self.fund, date=END, amount=D("170"), vendor="Hall supplier",
            description="Chairs", recorded_by=self.u)
        accrual = Accrual.objects.create(
            department=self.fund, date=END, amount=D("50"), description="Water",
            recorded_by=self.u)
        asset = FixedAsset.objects.create(
            name="Keyboard", acquired_on=END, department=self.fund, method="NONE",
            cost=D("650"))
        self.receipt(END, "120.50")
        self.receipt(END, "10.25", department=None, allocation_status="REVIEW")
        url = reverse("report_board_classic")
        def board():
            return self.client.get(url, {"start": START, "end": END}).context
        before = board()["sofp"]
        self.assertEqual(before["cash_bank"], D("920.64"))
        self.assertEqual(before["pending"], D("10.25"))
        self.assertEqual(before["total_liab"], D("230.25"))
        self.assertEqual(before["net_assets"], D("1350.64"))
        self.receipt(NEXT, "10.25")
        self.claim(NEXT, "20")
        for doc in (old, accrual):
            doc.settled, doc.settled_on = True, NEXT
            doc.save()
        asset.disposed, asset.disposed_on = True, NEXT
        asset.save()
        pre = Prepayment.objects.create(
            department=self.fund, date=NEXT, amount=D("500"),
            start_date=NEXT, months=12, description="Insurance", recorded_by=self.u)
        self.assertEqual(pre.unexpired(END), 0)
        self.assertEqual(metrics.prepayments_unexpired(END), 0)
        self.assertEqual(metrics.prepayments_unexpired(NEXT), D("500"))
        after = board()
        self.assertEqual(after["sofp"], before)
        self.assertEqual([r["year"] for r in after["trend"]], [2026])
        report = self.render("financial_position_v2", as_of=END)
        self.assertEqual(self.kv(report.sections[0])["NET ASSETS"], before["net_assets"])

    def test_stale_bank_setup_and_closed_year_cannot_override_the_starting_figure(self):
        url = reverse("report_bank_opening")
        self.client.post(url, {"opening_bank_balance": "900.25"})
        self.client.post(url, {"opening_bank_balance": "9999"})
        self.assertEqual(SiteConfig.get().opening_bank_balance, D("900.25"))
        close = YearEndClose.objects.create(year=END.year, closed_by=self.u)
        self.assertFalse(SiteConfigForm(instance=SiteConfig.get()).opening_cash_locked)
        FundCarryForward.objects.create(close=close, department=self.fund,
                                        closing_balance=D("800.14"))
        form = SiteConfigForm({"opening_bank_balance": "9999"}, instance=SiteConfig.get())
        self.assertTrue(form.fields["opening_bank_balance"].disabled)
        form.is_valid()
        self.assertEqual(form.instance.opening_bank_balance, D("900.25"))
        cfg = SiteConfig.get()
        cfg.opening_bank_balance = D("0")
        cfg.opening_bank_balance_confirmed = False
        cfg.save()
        self.client.post(url, {"opening_bank_balance": "9999"})
        self.assertEqual(SiteConfig.get().opening_bank_balance, D("0"))

    def test_january_return_and_repeated_close_cannot_move_december_advances(self):
        adv = StaffAdvance.objects.create(
            department=self.fund, date_issued=END, staff_name="Treasury volunteer",
            amount=D("230"), returned_to_petty=D("30"), issued_by=self.u,
            status="CLOSED", settled_on=NEXT)
        self.assertEqual(outstanding_bank_advances_total(END), D("230"))
        self.assertEqual(outstanding_bank_advances_total(NEXT), D("0"))
        self.client.post(reverse("advance_close", args=[adv.pk]), {})
        adv.refresh_from_db()
        self.assertEqual(adv.settled_on, NEXT)

    def test_next_year_matching_does_not_erase_a_direct_bank_payment(self):
        exp = self.claim(END, "100", status="PAID", method="BANK", paid_date=END)
        self.assertEqual(balances.bank_position(END)["system_balance"], D("-100"))
        exp.bank_transaction = self.receipt(NEXT, "100", direction="DEBIT")
        exp.save()
        for date in (END, NEXT):
            self.assertEqual(balances.bank_position(date)["system_balance"], D("-100"))

    def cheque(self, exp, **kw):
        return PaymentInstrument.objects.create(
            amount=exp.amount, date_issued=END, instrument_number="004718",
            method="CHEQUE", source_kind="EXPENSE", expense=exp,
            status=kw.pop("status", "ISSUED"), **kw)

    def lock(self):
        PeriodLock.objects.create(year=END.year, month=END.month, locked_by=self.u)

    def test_open_january_can_clear_but_cannot_redate_the_december_cheque(self):
        inst = self.cheque(self.claim(END, "100", method="CHEQUE"))
        self.lock()
        with self.assertRaises(ValidationError):
            apply_event(inst, "CLEAR", self.u, on=END)
        self.assertEqual(unpresented_cheques_total(END), 100)
        debit = self.receipt(NEXT, "100", direction="DEBIT", reference="CHQ No.004718")
        self.assertEqual(auto_clear_cheques_for_debits([debit], self.u), [inst])
        self.assertEqual(unpresented_cheques_total(END), 100)
        self.assertEqual(unpresented_cheques_total(NEXT), 0)
        inst.expense.refresh_from_db()
        self.assertEqual(inst.expense.paid_date, NEXT)

    def test_a_january_import_cannot_make_a_rejected_december_claim_count(self):
        exp = self.claim(END, "100", status="REJECTED", method="CHEQUE")
        self.cheque(exp)
        self.lock()
        debit = self.receipt(NEXT, "100", direction="DEBIT", reference="CHQ No.004718")
        self.assertEqual(auto_clear_cheques_for_debits([debit], self.u), [])
        exp.refresh_from_db()
        self.assertEqual(exp.status, "REJECTED")
        self.assertEqual(balances.fund_balance(self.fund, END), D("800.14"))

    def test_preselected_issue_date_does_not_create_a_payment_in_a_closed_year(self):
        inst = self.cheque(self.claim(END, "100", method="CHEQUE"), status="APPROVED")
        self.lock()
        self.assertEqual(unpresented_cheques_total(END), 0)
        with self.assertRaises(ValidationError):
            apply_event(inst, "ISSUE", self.u, on=NEXT)
        self.assertEqual(unpresented_cheques_total(END), 0)

    def test_later_manual_match_must_not_post_a_pending_claim_to_locked_december(self):
        exp = self.claim(END, "80", status="PENDING")
        debit = self.receipt(NEXT, "80", direction="DEBIT", allocation_status="REVIEW")
        self.lock()
        self.client.post(reverse("debit_resolve", args=[debit.pk]),
                         {"kind": "match", "expense": [exp.pk]})
        exp.refresh_from_db()
        debit.refresh_from_db()
        self.assertEqual(exp.status, "PENDING")
        self.assertIsNone(exp.bank_transaction_id)
        self.assertEqual(debit.allocation_status, "REVIEW")
        self.assertEqual(balances.fund_balance(self.fund, END), D("800.14"))
