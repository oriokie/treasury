"""The entries behind a report figure (F3): each drill-down totals to the figure
the report printed, and the assistant can list them."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from cashbook.models import Expense, ExpenseRefund
from departments.models import Department
from giving.models import Transaction
from reports.services import balances, drilldown


class DrillDownTests(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("tr_drill", password="x", is_superuser=True)
        self.tr.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.c = Client()
        self.c.force_login(self.tr)
        self.local = Department.objects.create(name="Church Budget", fund_type="LOCAL",
                                               category="MINISTRY")
        self.sub = Department.objects.create(name="Church Budget Sub", fund_type="LOCAL",
                                             category="MINISTRY", parent=self.local)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST",
                                               category="MINISTRY", is_trust=True)
        d = dt.date(2026, 3, 7)
        for dept, amt in [(self.local, "1000"), (self.sub, "250"), (self.tithe, "4000")]:
            Transaction.objects.create(date=d, channel="CASH", direction="CREDIT",
                                       amount=Decimal(amt), confirmed=True, department=dept,
                                       allocation_status="MANUAL")
        Transaction.objects.create(date=d, channel="CASH", direction="CREDIT",
                                   amount=Decimal("77"), confirmed=False,
                                   department=self.local, allocation_status="MANUAL")
        self.e1 = Expense.objects.create(date=d, department=self.local, description="Hall",
                                         amount=Decimal("600"), status=Expense.Status.PAID,
                                         recorded_by=self.tr, claimant="Ruth")
        Expense.objects.create(date=d, department=self.local, description="Draft",
                               amount=Decimal("90"), status=Expense.Status.PENDING,
                               recorded_by=self.tr)
        Expense.objects.create(date=d, department=self.local, description="Chairs",
                               amount=Decimal("300"), status=Expense.Status.PAID,
                               recorded_by=self.tr,
                               expenditure_type=Expense.ExpenditureType.CAPITAL)
        ExpenseRefund.objects.create(expense=self.e1, date=d, amount=Decimal("50"),
                                     recorded_by=self.tr)
        self.s, self.e = dt.date(2026, 3, 1), dt.date(2026, 3, 31)

    def test_monthly_rows_total_to_the_report(self):
        rows = {r["department"].pk: r for r in balances.department_summary(self.s, self.e)}
        r = rows[self.local.pk]
        _, _, rec = drilldown.rows("receipts", self.s, self.e, self.local.pk, rollup=True)
        _, items, exp = drilldown.rows("expenses", self.s, self.e, self.local.pk, rollup=True)
        self.assertEqual(rec, r["receipts"])
        self.assertEqual(exp, r["expenses"])
        self.assertIn("Refund", [i["kind"] for i in items])
        _, _, all_rec = drilldown.rows("receipts", self.s, self.e)
        self.assertEqual(all_rec, balances.totals(list(rows.values()))["receipts"])

    def test_income_and_expenditure_rows_total_to_the_report(self):
        from reports.registry_test_utils import report_lines
        r = self.c.get(reverse("report_ie"), {"start": "2026-03-01", "end": "2026-03-31"},
                       follow=True)
        lines = report_lines(r.context["rendered"])
        for key, label in [("ie_income", "Income (local funds)"),
                           ("ie_trust", "Trust funds collected (not income)"),
                           ("ie_expense", "Less: expenditure"),
                           ("ie_capital", "Capital purchases (not expenditure)"),
                           ("ie_remittances", "Remittances to the field")]:
            with self.subTest(key=key):
                self.assertEqual(drilldown.rows(key, self.s, self.e)[2], lines[label])
                self.assertContains(r, reverse("report_drill", args=[key])
                                    + "?start=2026-03-01&amp;end=2026-03-31")

    def test_page_csv_and_links(self):
        r = self.c.get(reverse("report_drill", args=["receipts"]),
                       {"start": "2026-03-01", "end": "2026-03-31",
                        "fund": self.local.pk, "rollup": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["total"], Decimal("1250"))
        self.assertEqual(r.context["row_count"], 2)
        csv = self.c.get(reverse("report_drill", args=["receipts"]),
                         {"start": "2026-03-01", "end": "2026-03-31", "export": "csv"})
        self.assertIn("5250", csv.content.decode())
        self.assertEqual(self.c.get(reverse("report_drill", args=["nonsense"])).status_code, 404)
        m = self.c.get(reverse("report_monthly"), {"start": "2026-03-01", "end": "2026-03-31"},
                       follow=True)
        self.assertContains(m, 'class="drill"')

    def test_needs_report_access(self):
        c = Client()
        c.force_login(User.objects.create_user("nobody", password="x"))
        self.assertNotEqual(c.get(reverse("report_drill", args=["receipts"])).status_code, 200)

    def test_assistant_lists_them(self):
        from core.services.assistant import _answer_rules
        a = _answer_rules("list the expenses for Church Budget in March 2026")
        self.assertIn("Expenses for Church Budget", a["text"])
        self.assertIn("850", a["text"])          # 600 + 300 - 50 refund
        self.assertIn(reverse("report_drill", args=["expenses"]), a["link"])

    def test_unallocated_credits_are_left_out_like_the_report(self):
        Transaction.objects.create(date=dt.date(2026, 3, 8), channel="CASH",
                                   direction="CREDIT", amount=Decimal("999"),
                                   confirmed=True, department=None)
        rows = balances.department_summary(self.s, self.e)
        _, items, all_rec = drilldown.rows("receipts", self.s, self.e)
        self.assertEqual(all_rec, balances.totals(rows)["receipts"])
        self.assertNotIn(Decimal("999"), [i["amount"] for i in items])

    def test_assistant_all_time_links_to_all_time(self):
        from core.services.assistant import _answer_rules
        a = _answer_rules("list the expenses for all time")
        self.assertIn("Expenses", a["text"])
        self.assertIn("850", a["text"])
        self.assertIn("period=all", a["link"])
        r = self.c.get(a["link"])
        self.assertEqual(r.status_code, 200)

    def test_pending_expense_questions_keep_their_own_answer(self):
        from core.services.assistant import _answer_rules
        for q in ("which expenses are pending?", "list outstanding expenses"):
            a = _answer_rules(q)
            self.assertIn("awaiting payment", a["text"], q)
            self.assertNotIn(reverse("report_drill", args=["expenses"]), a.get("link", ""), q)
