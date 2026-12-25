"""Batch 5 — expense, cash and bank pages on the report registry: figures
equal the legacy pages' for the same dates, each renders, and each .xlsx
carries the expected sheets, headers and totals."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.models import HistoricalMonth, HistoricalYear
from giving.models import Transaction
from reports.registry_test_utils import RegistryCase
from statements.models import BankReconciliation

S, E = "2026-03-01", "2026-04-30"


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        Expense.objects.create(date=dt.date(2026, 3, 22), department=self.lcb,
                               description="Chairs", amount=Decimal("500"),
                               category="OTHER", status=Expense.Status.PAID,
                               expenditure_type=Expense.ExpenditureType.CAPITAL,
                               recorded_by=self.u)
        Expense.objects.create(date=dt.date(2026, 3, 23), department=self.lcb,
                               description="Pending claim", amount=Decimal("75"),
                               category="OTHER", status=Expense.Status.PENDING,
                               recorded_by=self.u, claimant="Deacon")
        Transaction.objects.create(
            date=dt.date(2026, 3, 9), amount=Decimal("60"), direction="CREDIT",
            confirmed=False, channel="BANK", allocation_status="REVIEW",
            payer_name="Unknown payer", reference="ABC123")
        rec = BankReconciliation.objects.create(
            statement_date=dt.date(2026, 3, 31), bank_balance=Decimal("900"),
            book_balance=Decimal("880"), created_by=self.u)
        rec.items.create(description="Cheque 001", amount=Decimal("40"),
                         effect="SUBTRACT")
        rec.items.create(description="Deposit", amount=Decimal("15"),
                         effect="ADD")
        HistoricalYear.objects.create(year=2024, collection=Decimal("9000"),
                                      trust_fund=Decimal("5000"),
                                      expenditure=Decimal("3000"))
        HistoricalMonth.objects.create(year=2024, month=1,
                                       collection=Decimal("800"),
                                       trust_fund=Decimal("400"),
                                       expenditure=Decimal("300"))

    def legacy(self, name, **query):
        """What the retired page put in its context. Each page was a thin
        wrapper over one service in reports.services.cash_reports (its inline
        sums moved there when it was migrated); the page itself is a redirect
        to the registry report now, so ask the service directly."""
        from reports.services import cash_reports as cr
        from core.services import forecast
        day = lambda v: dt.date.fromisoformat(v)
        if name == "report_expenses":
            return cr.expense_analysis(day(query["start"]), day(query["end"]))
        if name == "report_ie":
            return cr.cash_income_expenditure(day(query["start"]), day(query["end"]))
        if name == "report_cashbook":
            return cr.cash_book(day(query["start"]), day(query["end"]))
        if name == "report_reconciliation":
            return cr.reconciliation_summary(day(query["start"]), day(query["end"]))
        if name == "report_annual":
            return cr.annual_summary()
        if name == "report_bank_position":
            return cr.bank_position_report()
        if name == "report_forecast":
            return {"horizons": forecast.horizons()}
        if name == "report_cash_flow":
            return cr.cash_flow_by_month(int(query["year"]))
        if name in ("report_daily", "report_weekly"):
            anchor = day(query["date"])
            start, end = (anchor, anchor) if name == "report_daily" \
                else cr.sabbath_week(anchor)
            d = cr.income_expense_by_fund(start, end)
            return dict(d, net=d["total_income"] - d["total_expense"],
                        start=start, sabbath=end)
        raise KeyError(name)


class ExpensesTests(_Batch):
    def test_totals_equal_legacy(self):
        r = self.render("expenses_v2", start=S, end=E)
        ctx = self.legacy("report_expenses", start=S, end=E)
        self.assertEqual(self.section(r, "expenses_by_fund").total.cells["total"],
                         sum(x["total"] for x in ctx["by_dept"]))
        self.assertEqual(self.section(r, "expenses_by_category").total.cells["total"],
                         sum(x["total"] for x in ctx["by_category"]))
        self.assertEqual(self.section(r, "expenses_by_claimant").total.cells["total"],
                         sum(x["total"] for x in ctx["by_claimant"]))
        self.assertEqual(self.section(r, "expenses_outstanding").total.cells["amount"],
                         sum(x.amount for x in ctx["outstanding"]))
        self.assertEqual(self.section(r, "expenses_by_fund").total.cells["total"],
                         Decimal("750"))

    def test_page_and_xlsx(self):
        self.assertPageRenders("expenses_v2", start=S, end=E)
        ws = self.workbook("expenses_v2", start=S, end=E).active
        self.assertHeader(ws, "Fund", "Spent", "Budget for the year")
        self.assertHeader(ws, "Date", "Fund", "Description", "Status", "Amount")
        self.assertTotal(ws, "TOTAL", Decimal("750"))


class IncomeExpenditureTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("income_expenditure_cash_v2", start=S, end=E)
        ctx = self.legacy("report_ie", start=S, end=E)
        kv = self.kv(self.section(r, "ie_cash_statement"))
        self.assertEqual(kv["Income (local funds)"], ctx["income"])
        self.assertEqual(kv["Less: expenditure"], ctx["expense"])
        self.assertEqual(kv["Surplus / (deficit)"], ctx["net"])
        self.assertEqual(kv["Trust funds collected (not income)"],
                         ctx["trust_collected"])
        self.assertEqual(kv["Capital purchases (not expenditure)"], ctx["capital"])
        self.assertEqual(ctx["capital"], Decimal("500"))

    def test_page_and_xlsx(self):
        self.assertPageRenders("income_expenditure_cash_v2", start=S, end=E)
        ws = self.workbook("income_expenditure_cash_v2", start=S, end=E).active
        self.assertHeader(ws, "Item", "Amount")
        ctx = self.legacy("report_ie", start=S, end=E)
        self.assertTotal(ws, "Surplus / (deficit)", ctx["net"])


class CashBookTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("cash_book_v2", start=S, end=E)
        ctx = self.legacy("report_cashbook", start=S, end=E)
        sec = r.sections[0]
        self.assertEqual(sec.total.cells["balance"], ctx["closing"])
        self.assertEqual(len(sec.rows), len(ctx["entries"]))

    def test_page_and_xlsx(self):
        self.assertPageRenders("cash_book_v2", start=S, end=E)
        ws = self.workbook("cash_book_v2", start=S, end=E).active
        self.assertHeader(ws, "Date", "Description", "Receipts", "Payments",
                          "Balance")
        ctx = self.legacy("report_cashbook", start=S, end=E)
        self.assertTotal(ws, "Closing balance", ctx["closing"])


class DailyWeeklyTests(_Batch):
    def test_daily_equal_legacy(self):
        r = self.render("daily_v2", date="2026-03-07")
        ctx = self.legacy("report_daily", date="2026-03-07")
        kv = self.kv(self.section(r, "income_expense_totals"))
        self.assertEqual(kv["Income"], ctx["total_income"])
        self.assertEqual(kv["Net"], ctx["net"])
        self.assertEqual(kv["Income"], Decimal("1000"))

    def test_weekly_equal_legacy(self):
        r = self.render("weekly_v2", date="2026-03-11")
        ctx = self.legacy("report_weekly", date="2026-03-11")
        kv = self.kv(self.section(r, "income_expense_totals"))
        self.assertEqual(kv["Income"], ctx["total_income"])
        self.assertEqual(kv["Expenses"], ctx["total_expense"])
        self.assertEqual((r.context.start, r.context.end),
                         (ctx["start"], ctx["sabbath"]))

    def test_pages_and_xlsx(self):
        self.assertPageRenders("daily_v2", date="2026-03-07")
        self.assertPageRenders("weekly_v2", date="2026-03-11")
        ws = self.workbook("weekly_v2", date="2026-03-11").active
        self.assertHeader(ws, "Fund", "Amount")
        ctx = self.legacy("report_weekly", date="2026-03-11")
        self.assertTotal(ws, "TOTAL", ctx["total_income"])   # first table
        self.assertEqual(ctx["total_income"], Decimal("460"))  # incl. unconfirmed

    def test_reversed_credit_does_not_inflate_daily_or_weekly_totals(self):
        original = Transaction.objects.create(
            date=dt.date(2026, 3, 9), amount=Decimal("25"),
            direction="CREDIT", confirmed=True, channel="CASH",
            department=self.lcb, allocation_status="MANUAL",
            payer_name="Reversed contribution")
        original.reverse(self.u, reason="Duplicate entry")
        # Preserve the active, unconfirmed bank credit of 60 in this fixture.
        # Both the reversed original and its contra must be excluded, not only
        # the contra; the week's other active receipt is 400.
        for key, legacy, date, total in (
                ("daily_v2", "report_daily", "2026-03-09", Decimal("60")),
                ("weekly_v2", "report_weekly", "2026-03-11", Decimal("460"))):
            with self.subTest(report=key):
                ctx = self.legacy(legacy, date=date)
                self.assertEqual(ctx["total_income"], total)
                self.assertEqual(ctx["net"], total)
                response = self.assertPageRenders(key, date=date)
                summary = next(s for s in response.context["sections"]
                               if s.key == "income_expense_totals")
                self.assertEqual(self.kv(summary)["Income"], total)
                self.assertEqual(self.kv(summary)["Net"], total)
                ws = self.workbook(key, date=date).active
                self.assertTotal(ws, "TOTAL", total)
                self.assertTotal(ws, "Net", total)


class CashFlowMonthlyTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("cash_flow_monthly_v2", year="2026")
        ctx = self.legacy("report_cash_flow", year="2026")
        sec = r.sections[0]
        self.assertEqual(sec.total.cells["inflow"], ctx["tot_in"])
        self.assertEqual(sec.total.cells["outflow"], ctx["tot_out"])
        self.assertEqual([x.cells["running"] for x in sec.rows],
                         [x["running"] for x in ctx["rows"]])

    def test_page_and_xlsx(self):
        self.assertPageRenders("cash_flow_monthly_v2", year="2026")
        ws = self.workbook("cash_flow_monthly_v2", year="2026").active
        self.assertHeader(ws, "Month", "Inflow", "Outflow", "Net",
                          "Running total")
        ctx = self.legacy("report_cash_flow", year="2026")
        self.assertTotal(ws, "TOTAL", ctx["tot_in"] - ctx["tot_out"])


class ReconciliationTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("reconciliation_v2", start=S, end=E)
        ctx = self.legacy("report_reconciliation", start=S, end=E)
        kv = self.kv(self.section(r, "reconciliation_summary"))
        self.assertEqual(kv["Bank credits in the period"], ctx["ledger_credits"])
        self.assertEqual(kv["Variance"], ctx["rec_variance"])
        self.assertEqual(kv["Computed book balance"], ctx["rec_computed_book"])
        self.assertEqual(len(self.section(r, "reconciliation_review").rows),
                         len(ctx["unreconciled"]))

    def test_page_and_xlsx(self):
        self.assertPageRenders("reconciliation_v2", start=S, end=E)
        ws = self.workbook("reconciliation_v2", start=S, end=E).active
        self.assertHeader(ws, "Effect", "Description", "Amount")
        self.assertHeader(ws, "Date", "Payer", "Reference", "Amount")
        ctx = self.legacy("report_reconciliation", start=S, end=E)
        self.assertTotal(ws, "Variance", ctx["rec_variance"])


class BankPositionTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("bank_position_v2")
        ctx = self.legacy("report_bank_position")
        kv = self.kv(self.section(r, "bank_position_summary"))
        self.assertEqual(kv["System bank balance"], ctx["system_balance"])
        self.assertEqual(kv["Bank statement closing balance"], ctx["statement_balance"])
        self.assertEqual(kv["Difference"], ctx["difference"])

    def test_page_and_xlsx(self):
        self.assertPageRenders("bank_position_v2")
        ws = self.workbook("bank_position_v2").active
        self.assertIsNotNone(self.find_row(ws, "System bank balance"))
        self.assertHeader(ws, "Item", "Amount")


class AnnualTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("annual_v2")
        ctx = self.legacy("report_annual")
        years = self.section(r, "annual_years")
        self.assertEqual([(x.cells["year"], x.cells["net"]) for x in years.rows],
                         [(x["year"], x["net"]) for x in ctx["rows"]])
        self.assertEqual(len(self.section(r, "annual_historical").rows),
                         len(ctx["historical"]))
        self.assertEqual(len(self.section(r, "annual_seasonality").rows), 12)

    def test_page_and_xlsx(self):
        self.assertPageRenders("annual_v2")
        ws = self.workbook("annual_v2").active
        self.assertHeader(ws, "Year", "Income", "Expenditure", "Net")
        self.assertIsNotNone(self.find_row(ws, 2024, 9000, 5000, 3000))


class ForecastTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("forecast_v2")
        ctx = self.legacy("report_forecast")
        table = next(x for x in r.sections if x.key == "forecast_horizons")
        rows = {x.cells["line"]: x.cells for x in table.rows}
        for i, h in enumerate(ctx["horizons"].values()):
            self.assertEqual(rows["Projected position"][f"h{i}"], h["projected"])
            self.assertEqual(rows["Cash now"][f"h{i}"], h["opening"])

    def test_page_and_xlsx(self):
        self.assertPageRenders("forecast_v2")
        ws = self.workbook("forecast_v2").active
        self.assertHeader(ws, "Item", "30 days", "Quarter", "Year")
