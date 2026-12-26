"""Every report figure for what was spent takes refunds off, in the month the
money came back, so the reports agree with the fund balances and each other."""
import datetime as dt
from decimal import Decimal

from django.db.models import Q
from django.urls import reverse

from cashbook.models import BudgetLine, Expense
from cashbook.services.budget_items import budget_item_rows, untagged_spend
from cashbook.services.refunds import link_credit
from cashbook.test_refunds import RefundBase
from core.services import dashboard, health
from departments.models import Department
from giving.models import Transaction
from reports.services import (balances, budget, cash_reports, drilldown, monthly,
                              net_assets, spend)

S, E = dt.date(2026, 6, 1), dt.date(2026, 6, 30)
JUL_S, JUL_E = dt.date(2026, 7, 1), dt.date(2026, 7, 31)
D = Decimal


class RefundReportBase(RefundBase):
    """Youth spent 5,000 in June: 800 came back in June, 700 in July.
    Choir spent 2,000 on capital in June and got 500 of it back."""

    def setUp(self):
        super().setUp()
        self._refund(amount="800")
        self._refund(amount="700", day=dt.date(2026, 7, 4))
        self.capital = self._expense("2000", department=self.other,
                                     expenditure_type="CAPITAL")
        self._refund(self.capital, "500")
        Transaction.objects.create(
            date=dt.date(2026, 6, 6), channel="CASH", direction="CREDIT",
            amount=D("10000"), department=self.fund, confirmed=True,
            allocation_status="AUTO")

    def _trust(self):
        """4,000 of tithe remitted in June, 1,000 of it returned in June."""
        tithe = Department.objects.create(name="Tithe", fund_type="TRUST",
                                          category="TRUST")
        paid = Expense.objects.create(
            date=dt.date(2026, 6, 10), amount=D("4000"), category="REMITTANCE",
            doc_class="LIABILITY", status="PAID", description="June tithe",
            department=tithe, recorded_by=self.tr, approved_by=self.tr)
        self._refund(paid, "1000", dt.date(2026, 6, 20))
        return tithe


class FiguresTests(RefundReportBase):
    def test_income_and_expenditure(self):
        self._trust()
        r = cash_reports.cash_income_expenditure(S, E)
        self.assertEqual((r["income"], r["expense"], r["capital"], r["remittances"]),
                         (D(10000), D(4200), D(1500), D(3000)))
        # money back in July lowers July, not June
        self.assertEqual(
            cash_reports.cash_income_expenditure(JUL_S, JUL_E)["expense"], D(-700))

    def test_the_rows_behind_a_figure_add_up_to_it(self):
        self._trust()
        r = cash_reports.cash_income_expenditure(S, E)
        for key, figure in (("ie_expense", "expense"), ("ie_capital", "capital"),
                            ("ie_remittances", "remittances")):
            self.assertEqual(drilldown.rows(key, S, E)[2], r[figure], key)
        operating = sum(balances.expenses_by_department(
            S, E, include_remittance=False).values(), D(0))
        self.assertEqual(operating, D(5700))
        self.assertEqual(drilldown.rows("expenses_operating", S, E)[2], operating)

    def test_income_statement_figures(self):
        self._trust()
        self.assertEqual(balances.operating_expense_total(S, E), D(4200))
        self.assertEqual(balances.capital_expenditure_total(S, E), D(1500))
        self.assertEqual(balances.remittances_total(S, E), D(3000))
        self.assertEqual(sum(r["amount"] for r in balances.expense_by_category(S, E)),
                         D(5700))

    def test_a_returned_remittance_is_owed_to_the_field_again(self):
        tithe = self._trust()
        Transaction.objects.create(
            date=dt.date(2026, 6, 6), channel="ENVELOPE", direction="CREDIT",
            amount=D("4000"), department=tithe, confirmed=True, allocation_status="AUTO")
        row = next(r for r in balances.trust_summary(S, E) if r["department"] == tithe)
        self.assertEqual((row["remitted"], row["to_remit"]), (D(3000), D(1000)))
        self.assertEqual(balances.fund_balance(tithe), row["to_remit"])

    def test_expense_analysis(self):
        r = cash_reports.expense_analysis(S, E)
        self.assertEqual({x["name"]: x["total"] for x in r["by_dept"]},
                         {"Youth": D(4200), "Choir": D(1500)})
        self.assertEqual(list(r["by_category"]), [{"category": "MATERIALS", "total": D(5700)}])
        self.assertEqual(list(r["by_claimant"]),
                         [{"claimant": "Mary Wanjiku", "total": D(4200)}])

    def test_daily_weekly_cash_flow_and_annual(self):
        self.assertEqual(cash_reports.income_expense_by_fund(S, E)["total_expense"], D(5700))
        months = cash_reports.cash_flow_by_month(2026)["rows"]
        self.assertEqual((months[5]["outflow"], months[6]["outflow"]), (D(5700), D(-700)))
        year = cash_reports.annual_summary()["rows"][0]
        self.assertEqual((year["year"], year["expense"]), (2026, D(5000)))

    def test_monthly_reports(self):
        self._trust()       # a returned remittance is not lower church spending
        self.assertEqual(monthly.collections_summary(2026)["tot_expenditure"], D(5000))
        self.assertEqual(monthly.collections_summary_period(S, JUL_E)["totals"]["expenditure"],
                         D(5000))
        self.assertEqual([r["expenditure"] for r in
                          monthly.collections_summary_period(S, JUL_E)["rows"]],
                         [D(5700), D(-700)])

    def test_changes_in_net_assets(self):
        capital = net_assets.changes_in_net_assets(S, E)["un"]
        self.assertEqual(capital["capital"], D(1500))
        self.assertEqual(capital["op_surplus"], D(10000) - D(4200))

    def test_board_pack(self):
        ctx = self.client.get(reverse("report_board_classic"),
                              {"start": S, "end": E}).context
        self.assertEqual((ctx["ie_expense"], ctx["ie_capital"]), (D(4200), D(1500)))
        self.assertEqual([r["total"] for r in ctx["ie_expense_by_cat"]], [D(4200)])
        self.assertEqual({r["year"]: r["expense"] for r in ctx["trend"]}[2026], D(5700))

    def test_dashboard(self):
        c = dashboard.charts(S, JUL_E)
        self.assertEqual(c["monthly_expenses"]["labels"][-2:], ["Jun 26", "Jul 26"])
        self.assertEqual(c["monthly_expenses"]["values"][-3:], [0, 5700, -700])
        self.assertEqual(c["receipts_vs_expenses_year"]["expenses"][5:], [5700, -700])
        self.assertEqual(c["department_spending"],
                         {"labels": ["Youth", "Choir"], "values": [3500, 1500]})
        self.assertEqual(health._expense_total(S, E), D(5700))
        self.assertEqual(health._expense_total(S, E, self.fund), D(4200))


class CashBookTests(RefundReportBase):
    def test_a_refund_is_its_own_receipt_line(self):
        r = cash_reports.cash_book(S, E)
        lines = [e for e in r["entries"] if e["desc"].startswith("Refund: ")]
        self.assertEqual([(e["desc"], e["credit"]) for e in lines],
                         [("Refund: Camp food", D(800)), ("Refund: Item", D(500))])
        self.assertEqual(r["opening"], D(40000))  # two funds opened with 20,000 each
        self.assertEqual(r["closing"] - r["opening"], D(10000) - D(7000) + D(1300))

    def test_a_refund_banked_and_matched_counts_once(self):
        before = cash_reports.cash_book(S, E)["closing"]
        weekly = cash_reports.income_expense_by_fund(S, E)
        link_credit(self._credit("300"), self.tr, expense=self.exp)
        self.assertEqual(cash_reports.cash_book(S, E)["closing"], before + 300)
        after = cash_reports.income_expense_by_fund(S, E)
        self.assertEqual(after["total_income"], weekly["total_income"])
        self.assertEqual(after["net"], weekly["net"] + 300)


class BudgetTests(RefundReportBase):
    def test_a_refund_goes_back_into_the_budget(self):
        item = BudgetLine.objects.create(department=self.fund, year=2026,
                                         name="Camp", amount=D("6000"))
        Expense.objects.filter(pk=self.exp.pk).update(budget_line=item)
        row = budget_item_rows(self.fund, 2026)[0]
        self.assertEqual((row["spent"], row["remaining"]), (D(3500), D(2500)))
        self.assertEqual(untagged_spend(self.fund, 2026), D(0))
        self.assertEqual(untagged_spend(self.other, 2026), D(1500))

        self.fund.annual_budget = D("6000")
        self.fund.save()
        position = budget.fund_budget_position(self.fund, 2026)
        self.assertEqual((position["spent"], position["remaining"]), (D(3500), D(2500)))
        # leaving the expense out (while editing it) leaves its refunds out too
        self.assertEqual(budget.fund_budget_position(
            self.fund, 2026, exclude_expense_id=self.exp.pk)["spent"], D(0))


class SpendTests(RefundReportBase):
    def test_refund_of_an_expense_no_longer_counted_is_ignored(self):
        Expense.objects.filter(pk=self.capital.pk).update(status="REJECTED")
        self.assertEqual(spend.total(start=S, end=E), D(4200))

    def test_conditions_reach_the_refunds(self):
        where = Q(department=self.fund) | ~(Q(amount__gt=0) & ~Q(category="TRANSPORT"))
        self.assertEqual(spend.total(where, S, E), D(4200))
        self.assertEqual(spend.by("department", ~Q(department=self.fund), S, E),
                         {self.other.pk: D(1500)})

    def test_fund_balances_and_spending_agree(self):
        spent = spend.by("department")
        for fund, receipts in ((self.fund, D(10000)), (self.other, D(0))):
            self.assertEqual(balances.fund_balance(fund),
                             fund.opening_balance + receipts - spent[fund.pk])
