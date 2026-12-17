"""C4: the leader pages read their figures through the shared reporting layer
(ReportContext + the fund-group metrics), so they equal the reports' own
definitions by construction."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, ExpenseRefund
from core.metrics import income_credits, metrics
from core.roles import LEADER
from departments.models import Department, DepartmentLeadership
from giving.models import Transaction
from reports.services import balances

D = dt.date(2026, 3, 10)


class LeaderFiguresComeFromReportsTests(TestCase):
    def setUp(self):
        self.lead = User.objects.create_user("c4_ld", password="x")
        self.lead.groups.add(Group.objects.get_or_create(name=LEADER)[0])
        self.fund = Department.objects.create(
            name="Youth", slug="c4-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        self.sub = Department.objects.create(
            name="Youth camp", slug="c4-camp", parent=self.fund,
            fund_type=Department.FundType.LOCAL, category=Department.Category.MINISTRY,
            show_in_expenses=True)
        self.other = Department.objects.create(
            name="Choir", slug="c4-choir", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        DepartmentLeadership.objects.create(user=self.lead, department=self.fund)
        mk = dict(direction="CREDIT", confirmed=True, allocation_status="MANUAL")
        Transaction.objects.create(date=D, channel="CASH", amount=Decimal("1000"),
                                   department=self.fund, payer_name="A", **mk)
        Transaction.objects.create(date=D.replace(month=4), channel="BANK",
                                   amount=Decimal("400"), department=self.sub,
                                   payer_name="B", **mk)
        # a loan receipt raises cash but is not income
        Transaction.objects.create(date=D, channel="BANK", amount=Decimal("5000"),
                                   department=self.fund, payer_name="Loan",
                                   excluded_from_income=True, **mk)
        Transaction.objects.create(date=D, channel="CASH", amount=Decimal("777"),
                                   department=self.other, payer_name="C", **mk)
        e = Expense.objects.create(date=D, department=self.fund, description="Bus",
                                   amount=Decimal("300"), status=Expense.Status.PAID,
                                   recorded_by=self.lead)
        Expense.objects.create(date=D, department=self.sub, description="Tents",
                               amount=Decimal("200"), status=Expense.Status.APPROVED,
                               recorded_by=self.lead)
        Expense.objects.create(date=D, department=self.fund, description="Pending",
                               amount=Decimal("999"), recorded_by=self.lead)
        ExpenseRefund.objects.create(expense=e, date=D.replace(month=4),
                                     amount=Decimal("50"), method="CASH",
                                     recorded_by=self.lead)
        self.client.force_login(self.lead)
        self.url = reverse("leader_department_detail", args=[self.fund.pk])
        self.period = {"start": "2026-01-01", "end": "2026-12-31"}

    def test_kpis_equal_the_report_definitions(self):
        r = self.client.get(self.url, self.period)
        kpi = r.context["kpi"]
        ids = [self.fund.id, self.sub.id]
        start, end = dt.date(2026, 1, 1), dt.date(2026, 12, 31)
        income = (income_credits(start, end).filter(department_id__in=ids)
                  .aggregate(s=Sum("amount"))["s"])
        per = balances.expenses_by_department(start, end, include_remittance=False)
        self.assertEqual(kpi["receipts"], income)
        self.assertEqual(kpi["receipts"], Decimal("1400"))     # loan cash excluded
        self.assertEqual(kpi["spend"], per[self.fund.id] + per[self.sub.id])
        self.assertEqual(kpi["spend"], Decimal("450"))         # pending out, refund netted
        self.assertEqual(kpi["gifts"], 2)
        self.assertIn("fund_group_income", r.context["metrics_used"])

    def test_monthly_series_add_up_to_the_kpis(self):
        r = self.client.get(self.url, self.period)
        import json
        m = json.loads(r.context["monthly_json"])
        self.assertEqual(Decimal(str(sum(m["receipts"]))), r.context["kpi"]["receipts"])
        self.assertEqual(Decimal(str(sum(m["expenses"]))), r.context["kpi"]["spend"])

    def test_rows_are_the_fund_summary_rows(self):
        r = self.client.get(self.url, self.period)
        rows = balances.department_summary(dt.date(2026, 1, 1), dt.date(2026, 12, 31),
                                           consolidated=False)
        mine = next(x for x in rows if x["department"].id == self.fund.id)
        self.assertEqual(r.context["row"]["closing"], mine["closing"])
        self.assertEqual([s["department"].id for s in r.context["subrows"]], [self.sub.id])

    def test_another_fund_never_leaks_in(self):
        r = self.client.get(self.url, self.period)
        self.assertNotIn("C", [g["who"] for g in r.context["top_givers"]])
        self.assertEqual(metrics.fund_group_income(None, None, [self.other.id]),
                         Decimal("777"))

    def test_every_fund_group_metric_is_registered(self):
        for k in ("fund_group_income", "fund_group_spend", "fund_group_gift_count",
                  "fund_group_income_by_month", "fund_group_spend_by_month",
                  "fund_group_income_by_channel", "fund_group_top_givers"):
            self.assertIn(k, metrics.registry)
