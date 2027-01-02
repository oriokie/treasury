"""The annual budget as a plan: income and expense lines with months, the
budget page without the founding balance, the budget document, approval with
revisions, the checks, and the budget review (projected vs actual)."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.models import SiteConfig, YearEndClose
from core.roles import TREASURER
from departments.models import (Budget, BudgetIncomeLine, BudgetLine, BudgetRevision,
                                BudgetYear, Department, spread_evenly)
from giving.models import Transaction

Y = 2026
D = Decimal


class PlanFixture(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = False
        cfg.enforce_fund_balance = False
        cfg.save()
        self.tr = User.objects.create_user("bpl_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.tr)
        self.youth = Department.objects.create(name="Youth", fund_type="LOCAL",
                                               category="MINISTRY", opening_balance=D("33316"))
        self.lcb = Department.objects.create(name="LCB Local Church Budget", fund_type="LOCAL",
                                             category="MINISTRY", opening_balance=D("42391"))
        self.trust = Department.objects.create(name="Trust Fund", fund_type="TRUST",
                                               category="TITHE")
        self.yb = Budget.objects.create(year=Y, department=self.youth)
        self.lb = Budget.objects.create(year=Y, department=self.lcb)
        self.tb = Budget.objects.create(year=Y, department=self.trust)

    def income(self, budget, name, months):
        ln = BudgetIncomeLine(budget=budget, name=name)
        ln.set_months(months)
        ln.save()
        return ln

    def expense(self, budget, name, months, source=None):
        ln = BudgetLine(budget=budget, name=name, source_fund=source)
        ln.set_months(months)
        ln.save()
        return ln

    def m(self, **kw):
        names = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                 "nov", "dec"]
        return [D(kw.get(n, 0)) for n in names]


class MonthlyLineTests(PlanFixture):
    def test_spread_adds_back_exactly(self):
        parts = spread_evenly(D("100"))
        self.assertEqual(sum(parts), D("100"))
        self.assertEqual(parts[0], D("8.33"))
        self.assertEqual(parts[11], D("8.37"))

    def test_old_lines_read_as_their_quarter_or_the_year(self):
        q = BudgetLine.objects.create(budget=self.yb, name="Old Q2", amount=D("300"), quarter="Q2")
        y = BudgetLine.objects.create(budget=self.yb, name="Old year", amount=D("1200"))
        self.assertEqual(q.month_amounts()[3:6], [D(100)] * 3)
        self.assertEqual(sum(q.month_amounts()), D(300))
        self.assertEqual(y.month_amounts(), [D(100)] * 12)
        self.assertEqual(q.when_label, "Q2")

    def test_set_months_sets_total_and_quarter(self):
        ln = self.expense(self.yb, "Camp", self.m(dec=126000))
        self.assertEqual(ln.amount, D("126000"))
        self.assertEqual(ln.quarter, "Q4")
        self.assertEqual(ln.when_label, "Dec")
        w = self.expense(self.lb, "Wages", [D("47100")] * 12)
        self.assertEqual(w.amount, D("565200"))
        self.assertEqual(w.when_label, "Every month")

    def test_income_is_not_counted_as_spending(self):
        self.income(self.yb, "Registration", self.m(jan=24000))
        self.expense(self.yb, "Camp", self.m(dec=126000))
        self.assertEqual(self.yb.lines_total, D("126000"))
        self.assertEqual(self.yb.income_total, D("24000"))


class BreakdownPageTests(PlanFixture):
    def url(self, d=None):
        return reverse("budget_lines", args=[(d or self.youth).id]) + f"?year={Y}"

    def post(self, **data):
        data.setdefault("year", Y)
        return self.client.post(reverse("budget_lines", args=[self.youth.id]), data)

    def test_add_income_every_month(self):
        self.post(action="add", kind="income", name="Potluck", schedule="monthly",
                  amount="20000")
        ln = BudgetIncomeLine.objects.get(name="Potluck")
        self.assertEqual(ln.amount, D("240000"))
        self.assertEqual(ln.month_amounts(), [D("20000")] * 12)

    def test_add_expense_once_quarterly_and_custom(self):
        self.post(action="add", kind="expense", name="Retreat", schedule="once",
                  month="4", amount="200000")
        self.post(action="add", kind="expense", name="Sabbaths", schedule="quarterly",
                  month="2", amount="1000")
        custom = {f"m{i}": "" for i in range(1, 13)}
        custom.update(m1="28000", m2="7000")
        self.post(action="add", kind="expense", name="Msamaria", schedule="custom", **custom)
        r = BudgetLine.objects.get(name="Retreat")
        self.assertEqual(r.month_amounts()[3], D("200000"))
        s = BudgetLine.objects.get(name="Sabbaths")
        self.assertEqual([i for i, v in enumerate(s.month_amounts()) if v], [1, 4, 7, 10])
        self.assertEqual(s.amount, D("4000"))
        c = BudgetLine.objects.get(name="Msamaria")
        self.assertEqual(c.amount, D("35000"))
        self.yb.refresh_from_db()
        self.assertEqual(self.yb.amount, D("239000"))

    def test_edit_changes_months(self):
        ln = self.expense(self.yb, "Camp", self.m(dec=100))
        data = {f"m{i}": "0" for i in range(1, 13)}
        data["m8"] = "250"
        self.post(action="edit", kind="expense", line=ln.id, schedule="custom", name="Camp", **data)
        ln.refresh_from_db()
        self.assertEqual(ln.amount, D("250"))
        self.assertEqual(ln.when_label, "Aug")

    def test_page_shows_income_expenses_months_and_balance(self):
        self.income(self.yb, "Registration", self.m(jan=24000))
        self.expense(self.yb, "Camp", self.m(dec=10000))
        r = self.client.get(self.url())
        self.assertContains(r, "Projected income")
        self.assertContains(r, "Registration")
        self.assertContains(r, "Month by month")
        self.assertEqual(r.context["balance"], D("33316") + 24000 - 10000)

    def test_lcb_funded_line_lowers_lcb_not_youth(self):
        self.expense(self.yb, "PA hire", self.m(mar=5000), source=self.lcb)
        r = self.client.get(self.url())
        self.assertEqual(r.context["balance"], D("33316"))
        r = self.client.get(self.url(self.lcb))
        self.assertEqual(r.context["balance"], D("42391") - 5000)

    def test_copy_prior_copies_income_too(self):
        pb = Budget.objects.create(year=Y - 1, department=self.youth)
        BudgetIncomeLine.objects.create(budget=pb, name="Old income", amount=D(10))
        BudgetLine.objects.create(budget=pb, name="Old spend", amount=D(5))
        self.post(action="copy_prior")
        self.assertTrue(BudgetIncomeLine.objects.filter(budget=self.yb, name="Old income").exists())
        self.assertTrue(BudgetLine.objects.filter(budget=self.yb, name="Old spend").exists())


class BudgetPageTests(PlanFixture):
    def test_founding_balance_is_not_on_the_budget_page(self):
        r = self.client.get(reverse("budget") + f"?year={Y}")
        self.assertNotContains(r, "Founding b/f")
        self.assertNotContains(r, f'name="opening_{self.youth.pk}"')
        self.assertContains(r, f"B/F 1 Jan {Y}")

    def test_the_budget_page_cannot_change_a_founding_balance(self):
        self.client.post(reverse("budget"), {"year": Y, f"opening_{self.youth.pk}": "9"})
        self.youth.refresh_from_db()
        self.assertEqual(self.youth.opening_balance, D("33316"))

    def test_summary_columns_and_negative_warning(self):
        self.income(self.lb, "LCB offering", [D(1000)] * 12)
        self.expense(self.lb, "Wages", [D(20000)] * 12)
        r = self.client.get(reverse("budget") + f"?year={Y}")
        row = next(x for x in r.context["rows"] if x["d"].pk == self.lcb.pk)
        self.assertEqual(row["income"], D(12000))
        self.assertEqual(row["budget"], D(240000))
        self.assertEqual(row["balance"], D("42391") + 12000 - 240000)
        self.assertContains(r, "planned to close")


class DocumentTests(PlanFixture):
    def setUp(self):
        super().setUp()
        self.income(self.tb, "Tithe", [D(596000)] * 12)
        self.expense(self.tb, "Remittance", [D(596000)] * 12)
        self.income(self.yb, "Registration", self.m(jan=24000, apr=260000))
        self.expense(self.yb, "Retreat", self.m(apr=200000))
        self.expense(self.lb, "Wages", [D(47100)] * 12)

    def test_document_sections_and_totals(self):
        r = self.client.get(reverse("report_budget_document") + f"?year={Y}")
        self.assertEqual(r.status_code, 200)
        for s in ("Summary", "Projected income per quarter", "Projected expenses per month",
                  "Money in and out through the year", "Income breakdown",
                  "Expenses breakdown", "LCB Local Church Budget breakdown", "<svg"):
            self.assertContains(r, s)
        t = r.context["totals"]
        self.assertEqual(t["income_total"], D(596000 * 12 + 284000))
        self.assertEqual(t["expense_total"], D(596000 * 12 + 200000 + 565200))
        # trust fund first
        self.assertEqual(r.context["rows"][0]["dept"], self.trust)

    def test_lcb_breakdown_rolls_lines_up_by_name(self):
        r = self.client.get(reverse("report_budget_document") + f"?year={Y}")
        self.assertEqual(r.context["lcb_lines"], [{"name": "Wages", "amount": D(565200)}])

    def test_excel_export(self):
        r = self.client.get(reverse("report_budget_document") + f"?year={Y}&export=xlsx")
        self.assertEqual(r.status_code, 200)
        import io
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        self.assertIn("Summary", wb.sheetnames)
        self.assertIn("Expenses by month", wb.sheetnames)
        self.assertIn("Income lines", wb.sheetnames)

    def test_text_shows_on_cover(self):
        BudgetYear.objects.create(year=Y, committee="Jane Doe – Secretary",
                                  objectives="Plan\nControl")
        r = self.client.get(reverse("report_budget_document") + f"?year={Y}")
        self.assertContains(r, "Jane Doe – Secretary")
        self.assertContains(r, "<li>Control</li>")


class ApprovalAndChecksTests(PlanFixture):
    def test_checks_find_duplicates_negatives_and_cash(self):
        for _ in range(3):
            self.expense(self.yb, "Bible Worker", self.m(jan=15000))
        self.expense(self.lb, "Generator", self.m(jan=500000))
        r = self.client.get(reverse("budget_year", args=[Y]))
        keys = [c["key"] for c in r.context["checks"]]
        self.assertIn("duplicates", keys)
        self.assertIn("negative", keys)
        self.assertIn("cash", keys)
        self.assertContains(r, "appears 3 times")

    def test_approve_keeps_baseline_and_changes_then_need_a_reason(self):
        self.income(self.yb, "Registration", self.m(jan=24000))
        self.client.post(reverse("budget_year", args=[Y]),
                         {"action": "approve", "approved_on": f"{Y}-01-20",
                          "approval_ref": "Board 1/2026"})
        by = BudgetYear.objects.get(year=Y)
        self.assertTrue(by.is_approved)
        self.assertEqual(by.baseline["totals"]["income"], "24000.00")
        url = reverse("budget_lines", args=[self.youth.id])
        # no reason: refused
        self.client.post(url, {"year": Y, "action": "add", "kind": "income", "name": "Gift",
                               "schedule": "once", "month": 2, "amount": "1000"})
        self.assertFalse(BudgetIncomeLine.objects.filter(name="Gift").exists())
        # with a reason: recorded as a revision
        self.client.post(url, {"year": Y, "action": "add", "kind": "income", "name": "Gift",
                               "schedule": "once", "month": 2, "amount": "1000",
                               "reason": "Board added a fundraiser"})
        rev = BudgetRevision.objects.get(year=Y)
        self.assertEqual(rev.income_delta, D(1000))
        self.assertEqual(rev.reason, "Board added a fundraiser")
        r = self.client.get(reverse("budget_year", args=[Y]))
        self.assertContains(r, "Board added a fundraiser")
        self.assertContains(r, "Approved: 24,000")

    def test_text_saves(self):
        self.client.post(reverse("budget_year", args=[Y]),
                         {"action": "save", "committee": "A – Chair\nB – Member",
                          "introduction": "Why"})
        by = BudgetYear.objects.get(year=Y)
        self.assertEqual(by.committee_list, ["A – Chair", "B – Member"])


class ReviewTests(PlanFixture):
    def setUp(self):
        super().setUp()
        self.income(self.tb, "Tithe", [D(1000)] * 12)
        self.expense(self.tb, "Remittance", [D(1000)] * 12)
        self.income(self.yb, "Registration", self.m(mar=6000, dec=6000))
        self.expense(self.yb, "Camp", self.m(dec=10000))
        for mth, amt in ((1, 900), (2, 800), (3, 1200)):
            Transaction.objects.create(date=dt.date(Y, mth, 5), channel="CASH",
                                       direction="CREDIT", amount=D(amt),
                                       department=self.trust, allocation_status="MANUAL",
                                       confirmed=True)
        Transaction.objects.create(date=dt.date(Y, 3, 9), channel="CASH", direction="CREDIT",
                                   amount=D(4000), department=self.youth,
                                   allocation_status="MANUAL", confirmed=True)
        Expense.objects.create(date=dt.date(Y, 2, 10), department=self.lcb,
                               description="Generator fuel", amount=D(50000), category="OTHER",
                               status=Expense.Status.PAID, recorded_by=self.tr)

    def get(self, **q):
        q.setdefault("year", Y)
        q.setdefault("as_at", f"{Y}-03-31")
        return self.client.get(reverse("report_budget_review"), q)

    def test_projected_to_date_follows_the_months(self):
        r = self.get()
        d = r.context["d"]
        youth = next(x for x in d["rows"] if x["dept"] == self.youth)
        self.assertEqual(youth["proj_income"], D(12000))
        self.assertEqual(youth["ytd_income"], D(6000))
        self.assertEqual(youth["income"], D(4000))
        self.assertAlmostEqual(float(youth["pct_income_ytd"]), 66.67, places=1)
        self.assertEqual(youth["ytd_expense"], D(0))

    def test_unbudgeted_spending_and_negative_close_are_called_out(self):
        d = self.get().context["d"]
        lcb = next(x for x in d["rows"] if x["dept"] == self.lcb)
        self.assertTrue(lcb["unbudgeted_spend"])
        self.assertEqual(lcb["closing"], D("42391") - 50000)
        text = " ".join(d["takeaways"])
        self.assertIn("Spending with no budget set", text)
        self.assertIn("LCB Local Church Budget closes at (7,609)", text)

    def test_trust_fund_month_by_month(self):
        mo = self.get().context["d"]["monthly"]
        self.assertEqual(mo["dept"], self.trust)
        self.assertEqual([r["actual"] for r in mo["rows"]], [D(900), D(800), D(1200)])
        self.assertEqual(mo["diff"], D(2900) - D(3000))

    def test_page_word_and_excel(self):
        r = self.get()
        self.assertContains(r, "Overall position")
        self.assertContains(r, "Key takeaways")
        w = self.get(export="word")
        self.assertEqual(w["Content-Type"], "application/msword")
        self.assertIn(b"Budget Review", w.content)
        x = self.get(export="xlsx")
        self.assertEqual(x.status_code, 200)

    def test_notes_and_recommendations_save(self):
        self.client.post(reverse("report_budget_review"),
                         {"year": Y, "review_notes": "Collections via phones",
                          "recommendations": "Bank all departmental funds"})
        r = self.get()
        self.assertContains(r, "Collections via phones")
        self.assertContains(r, "Bank all departmental funds")

    def test_approved_column_when_revised(self):
        BudgetYear.objects.create(year=Y, status="APPROVED", baseline={"totals": {
            "income": "1000", "expense": "1000", "bf": "0", "balance": "0"}})
        r = self.get()
        self.assertContains(r, "Approved budget")


class BudgetVsActualPhasingTests(PlanFixture):
    def test_month_budget_follows_planned_months(self):
        from reports.services import budget as bs
        self.expense(self.yb, "Camp", self.m(aug=650000))
        aug = bs.budget_vs_actual(Y, "MONTH", month=8)
        row = next(r for r in aug["rows"] if r["department"] == self.youth)
        self.assertEqual(row["budget"], D(650000))
        jan = bs.budget_vs_actual(Y, "MONTH", month=1)
        self.assertFalse([r for r in jan["rows"] if r["department"] == self.youth])

    def test_income_columns(self):
        from reports.services import budget as bs
        self.income(self.yb, "Reg", self.m(mar=6000))
        d = bs.budget_vs_actual(Y, "QUARTER", quarter=1)
        row = next(r for r in d["rows"] if r["department"] == self.youth)
        self.assertEqual(row["income_budget"], D(6000))

    def test_trust_only_when_asked(self):
        from reports.services import budget as bs
        self.expense(self.tb, "Remit", [D(10)] * 12)
        self.assertFalse([r for r in bs.budget_vs_actual(Y)["rows"]
                          if r["department"] == self.trust])
        self.assertTrue([r for r in bs.budget_vs_actual(Y, include_trust=True)["rows"]
                         if r["department"] == self.trust])


class TemplateImportTests(PlanFixture):
    def _upload(self, rows, header=None):
        import io
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Budget lines"
        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                  "Nov", "Dec"]
        ws.append(header or (["Department", "Type", "Line item", "Category", "Funded by"]
                             + months + ["Total"]))
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        self.client.post(reverse("bulk_fund_import"),
                         {"file": SimpleUploadedFile("t.xlsx", buf.getvalue()), "year": Y})
        return self.client.session.get("bulk_line_plan")

    def test_template_has_type_and_months_and_round_trips_lines(self):
        import io
        import openpyxl
        self.income(self.yb, "Registration", self.m(jan=24000))
        r = self.client.get(reverse("budget_template_download") + f"?year={Y}")
        ws = openpyxl.load_workbook(io.BytesIO(r.content))["Budget lines"]
        head = [c.value for c in ws[1]]
        self.assertEqual(head[:5], ["Department", "Type", "Line item", "Category", "Funded by"])
        self.assertEqual(head[5], "Jan")
        self.assertEqual(head[16], "Dec")
        row = [c.value for c in ws[2]]
        self.assertEqual(row[:3], ["Youth", "Income", "Registration"])
        self.assertEqual(row[5], 24000)

    def test_import_income_and_expenses_by_month(self):
        z = [None] * 12
        wages = [47100] * 12
        reg = [24000] + [None] * 11
        plan = self._upload([
            ["Youth", "Income", "Registration", "", ""] + reg,
            ["LCB Local Church Budget", "Expense", "Wages", "", ""] + wages,
            ["Youth", "Expense", "PA hire", "", "LCB Local Church Budget"] + z[:2] + [5000] + z[3:],
        ])
        self.assertEqual(len(plan["lines"]), 3)
        self.client.post(reverse("bulk_fund_import"), {"apply_lines": "1"})
        self.assertEqual(BudgetIncomeLine.objects.get(name="Registration").month_amounts()[0],
                         D(24000))
        w = BudgetLine.objects.get(name="Wages")
        self.assertEqual(w.amount, D(565200))
        pa = BudgetLine.objects.get(name="PA hire")
        self.assertEqual(pa.source_fund, self.lcb)
        self.assertEqual(pa.when_label, "Mar")

    def test_month_column_rows_join_unless_they_overlap(self):
        header = ["Department", "Type", "Month", "Line item", "Amount"]
        plan = self._upload([
            ["Youth", "Expense", "JAN", "Potluck", 20000],
            ["Youth", "Expense", "FEB", "Potluck", 20000],
            ["Youth", "Expense", "JAN", "Bible Worker", 15000],
            ["Youth", "Expense", "JAN", "Bible Worker", 15000],
        ], header=header)
        names = sorted(l["item"] for l in plan["lines"])
        self.assertEqual(names, ["Bible Worker", "Bible Worker", "Potluck"])
        pot = next(l for l in plan["lines"] if l["item"] == "Potluck")
        self.assertEqual(pot["amount"], 40000)

    def test_old_template_with_amount_only_still_imports(self):
        header = ["Department", "Line item", "Category", "Amount", "Funded by"]
        self._upload([["Youth", "Camp", "", 1200, ""]], header=header)
        self.client.post(reverse("bulk_fund_import"), {"apply_lines": "1"})
        ln = BudgetLine.objects.get(name="Camp")
        self.assertEqual(ln.amount, D(1200))
        self.assertEqual(ln.month_amounts(), [D(100)] * 12)


class ProposalIncomeTests(PlanFixture):
    def setUp(self):
        super().setUp()
        from core.roles import LEADER
        from departments.models import DepartmentLeadership
        self.lead = User.objects.create_user("bpl_ld", password="x")
        self.lead.groups.add(Group.objects.get_or_create(name=LEADER)[0])
        DepartmentLeadership.objects.create(user=self.lead, department=self.youth)
        self.other_tr = User.objects.create_user("bpl_tr2", password="x")
        self.other_tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])

    def test_leader_proposes_income_and_months_and_approval_writes_both(self):
        from departments.models import BudgetProposal
        # The leader form only offers the current and following years.
        year = dt.date.today().year
        budget, _ = Budget.objects.get_or_create(year=year, department=self.youth)
        self.income(budget, "Old income", self.m(jan=5))
        self.client.force_login(self.lead)
        self.client.post(reverse("leader_budget_proposals"),
                         {"department": self.youth.pk, "year": year})
        p = BudgetProposal.objects.get()
        self.assertEqual(p.income_total, D(5))
        self.client.post(reverse("leader_budget_proposal", args=[p.pk]), {
            "action": "submit",
            "line_kind": ["INCOME", "EXPENSE", "EXPENSE"],
            "line_name": ["Registration", "Retreat", "Sabbaths"],
            "line_amount": ["24000", "200000", "4000"],
            "line_category": ["", "", ""], "line_when": ["M1", "M4", "Q3"],
            "line_note": ["", "", ""], "line_source": ["", "", ""],
            "line_months": ["", "", ""], "note": ""})
        p.refresh_from_db()
        self.assertEqual(p.total, D(204000))
        self.assertEqual(p.income_total, D(24000))
        self.client.force_login(self.other_tr)
        self.client.post(reverse("budget_proposal_act", args=[p.pk]), {"action": "approve"})
        p.refresh_from_db()
        self.assertEqual(p.status, "APPROVED")
        inc = BudgetIncomeLine.objects.get(budget=budget)
        self.assertEqual((inc.name, inc.when_label), ("Registration", "Jan"))
        self.assertEqual(BudgetLine.objects.get(name="Retreat").when_label, "Apr")
        self.assertEqual(BudgetLine.objects.get(name="Sabbaths").quarter, "Q3")


class ReviewFixTests(PlanFixture):
    """Findings from the automated review of PR 96."""

    def test_adding_income_keeps_a_headline_expense_budget(self):
        self.yb.amount = D("120000")
        self.yb.save()
        self.client.post(reverse("budget_lines", args=[self.youth.id]),
                         {"year": Y, "action": "add", "kind": "income", "name": "Gift",
                          "schedule": "once", "month": 2, "amount": "500"})
        self.yb.refresh_from_db()
        self.assertEqual(self.yb.amount, D("120000"))

    def test_review_month_table_stops_at_the_as_at_date(self):
        from reports.services.budget_plan import budget_review
        self.income(self.tb, "Tithe", [D(100)] * 12)
        for day, amt in ((5, 10), (25, 1000)):
            Transaction.objects.create(date=dt.date(Y, 3, day), channel="CASH",
                                       direction="CREDIT", amount=D(amt),
                                       department=self.trust, allocation_status="MANUAL",
                                       confirmed=True)
        d = budget_review(Y, dt.date(Y, 3, 10))
        self.assertEqual(d["monthly"]["rows"][2]["actual"], D(10))

    def test_budget_vs_actual_keeps_unplanned_receipts(self):
        from reports.services import budget as bs
        Transaction.objects.create(date=dt.date(Y, 4, 5), channel="CASH", direction="CREDIT",
                                   amount=D(700), department=self.youth,
                                   allocation_status="MANUAL", confirmed=True)
        d = bs.budget_vs_actual(Y, "MONTH", month=4)
        row = next(r for r in d["rows"] if r["department"] == self.youth)
        self.assertEqual(row["income_actual"], D(700))
        self.assertEqual(d["totals"]["income_actual"], D(700))

    def test_import_into_an_approved_year_needs_a_reason_and_is_recorded(self):
        import io
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        BudgetYear.objects.create(year=Y, status="APPROVED")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Budget lines"
        ws.append(["Department", "Type", "Line item", "Amount"])
        ws.append(["Youth", "Income", "Gift", 1200])
        buf = io.BytesIO()
        wb.save(buf)
        up = lambda: self.client.post(reverse("bulk_fund_import"), {  # noqa: E731
            "file": SimpleUploadedFile("t.xlsx", buf.getvalue()), "year": Y})
        up()
        self.client.post(reverse("bulk_fund_import"), {"apply_lines": "1"})
        self.assertFalse(BudgetIncomeLine.objects.filter(name="Gift").exists())
        up()
        self.client.post(reverse("bulk_fund_import"), {"apply_lines": "1", "reason": "Fundraiser"})
        self.assertTrue(BudgetIncomeLine.objects.filter(name="Gift").exists())
        rev = BudgetRevision.objects.get(year=Y)
        self.assertEqual((rev.reason, rev.income_delta), ("Fundraiser", D(1200)))

    def test_quarterly_income_in_a_proposal_keeps_its_quarter(self):
        from departments import budget_proposals as svc
        from departments.models import BudgetProposal, BudgetProposalLine
        p = BudgetProposal.objects.create(department=self.youth, year=Y,
                                          created_by=self.tr, status="SUBMITTED")
        BudgetProposalLine.objects.create(proposal=p, kind="INCOME", name="Camp fees",
                                          amount=D(300), quarter="Q3")
        other = User.objects.create_user("bpl_tr3", password="x")
        svc.approve(p, other)
        inc = BudgetIncomeLine.objects.get(name="Camp fees")
        self.assertEqual(inc.month_amounts()[6:9], [D(100)] * 3)
        self.assertEqual(sum(inc.month_amounts()[:6]), 0)


class MainFundsOnlyTests(PlanFixture):
    """Budgets are for main funds: sub-accounts count in their parent, and a
    fund can be set to be budgeted under another fund."""

    def setUp(self):
        super().setUp()
        self.potluck = Department.objects.create(name="Potluck", parent=self.youth,
                                                 fund_type="LOCAL", category="MINISTRY")
        self.mg = Department.objects.create(name="Master Guide", fund_type="LOCAL",
                                            category="MINISTRY", budget_under=self.youth,
                                            opening_balance=D("1000"))

    def test_budget_page_lists_main_funds_only(self):
        r = self.client.get(reverse("budget"), {"year": Y})
        names = [row["d"].name for row in r.context["rows"]]
        self.assertIn("Youth", names)
        self.assertNotIn("Potluck", names)
        self.assertNotIn("Master Guide", names)
        self.assertContains(r, "also budgets Master Guide")

    def test_plan_counts_sub_accounts_and_budget_under_in_the_main_fund(self):
        from reports.services.budget_plan import fund_plan
        self.expense(Budget.objects.create(year=Y, department=self.potluck), "Food", self.m(mar=500))
        self.income(Budget.objects.create(year=Y, department=self.mg), "Dues", self.m(jun=300))
        rows = {r["dept"].name: r for r in fund_plan(Y)["rows"]}
        self.assertNotIn("Potluck", rows)
        self.assertNotIn("Master Guide", rows)
        self.assertEqual(rows["Youth"]["expense_total"], D(500))
        self.assertEqual(rows["Youth"]["income_total"], D(300))
        self.assertEqual(rows["Youth"]["bf"], D("34316"))   # 33,316 + Master Guide's 1,000
        self.assertEqual([d.name for d in rows["Youth"]["folded"]], ["Master Guide"])

    def test_sub_fund_breakdown_redirects_to_its_main_fund(self):
        for d in (self.potluck, self.mg):
            r = self.client.get(reverse("budget_lines", args=[d.id]), {"year": Y})
            self.assertRedirects(r, reverse("budget_lines", args=[self.youth.id]) + f"?year={Y}",
                                 fetch_redirect_response=False)
        r = self.client.post(reverse("budget_lines", args=[self.potluck.id]),
                             {"year": Y, "action": "add", "kind": "expense", "name": "X",
                              "schedule": "once", "month": 1, "amount": "10"})
        self.assertFalse(BudgetLine.objects.filter(name="X").exists())

    def test_main_fund_page_shows_and_adopts_lines_entered_on_sub_funds(self):
        pb = Budget.objects.create(year=Y, department=self.potluck)
        self.expense(pb, "Food", self.m(mar=500))
        r = self.client.get(reverse("budget_lines", args=[self.youth.id]), {"year": Y})
        self.assertContains(r, "foldedSection")
        self.assertEqual(r.context["expense_total"], D(500))
        self.client.post(reverse("budget_lines", args=[self.youth.id]),
                         {"year": Y, "action": "adopt_folded"})
        self.assertEqual(list(self.yb.lines.values_list("name", flat=True)), ["Food"])
        self.yb.refresh_from_db()
        self.assertEqual(self.yb.amount, D(500))

    def test_budget_vs_actual_rolls_actuals_into_the_main_fund(self):
        from reports.services import budget as bs
        Expense.objects.create(date=dt.date(Y, 2, 10), department=self.mg, description="Badges",
                               amount=D(400), category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.tr)
        self.expense(self.yb, "Camp", self.m(feb=1000))
        d = bs.budget_vs_actual(Y, "MONTH", month=2)
        names = [r["department"].name for r in d["rows"]]
        self.assertNotIn("Master Guide", names)
        row = next(r for r in d["rows"] if r["department"] == self.youth)
        self.assertEqual(row["actual"], D(400))

    def test_review_adds_budget_under_fund_into_main_fund(self):
        from reports.services.budget_plan import budget_review
        Expense.objects.create(date=dt.date(Y, 2, 10), department=self.mg, description="Badges",
                               amount=D(400), category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.tr)
        self.expense(self.yb, "Camp", self.m(feb=1000))
        d = budget_review(Y, dt.date(Y, 3, 31))
        names = [r["dept"].name for r in d["rows"]]
        self.assertNotIn("Master Guide", names)
        row = next(r for r in d["rows"] if r["dept"] == self.youth)
        self.assertEqual(row["expense"], D(400))
        self.assertIn("Master Guide", [c["department"].name for c in row["children"]])

    def test_template_import_puts_sub_account_lines_on_the_parent(self):
        import io
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Budget lines"
        ws.append(["Department", "Type", "Line item", "Category", "Funded by", "Amount"])
        ws.append(["Potluck", "Expense", "Food", "", "", 900])
        buf = io.BytesIO()
        wb.save(buf)
        self.client.post(reverse("bulk_fund_import"), {
            "year": Y, "kind": "lines", "file": SimpleUploadedFile("b.xlsx", buf.getvalue())})
        plan = self.client.session["bulk_line_plan"]
        self.assertEqual(plan["lines"][0]["dept_id"], self.youth.id)

    def test_form_refuses_budget_under_on_a_sub_account_and_chains(self):
        from departments.forms import DepartmentForm
        base = {"name": "Potluck", "parent": self.youth.id, "fund_type": "LOCAL",
                "category": "MINISTRY", "opening_balance": "0", "show_in_expenses": "on",
                "budget_under": self.lcb.id}
        f = DepartmentForm(data=base, instance=self.potluck)
        self.assertFalse(f.is_valid())
        self.assertIn("budget_under", f.errors)
        # Youth has Master Guide under it, so Youth can't go under another fund
        f = DepartmentForm(data={**base, "name": "Youth", "parent": "",
                                 "opening_balance": "33316"}, instance=self.youth)
        self.assertFalse(f.is_valid())
        self.assertIn("budget_under", f.errors)
        # a fund that is budgeted under another isn't offered as a home
        f = DepartmentForm(instance=self.lcb)
        self.assertNotIn(self.mg, list(f.fields["budget_under"].queryset))


class EstimatesTests(PlanFixture):
    def test_outturn_is_actual_so_far_plus_the_plan_for_the_rest(self):
        from reports.services.budget_estimates import budget_estimates
        self.income(self.tb, "Tithe", [D(1000)] * 12)
        Transaction.objects.create(date=dt.date(Y, 3, 5), channel="CASH", direction="CREDIT",
                                   amount=D(2500), department=self.trust,
                                   allocation_status="MANUAL", confirmed=True)
        d = budget_estimates(Y, dt.date(Y, 6, 30))
        row = next(r for r in d["rows"] if r["dept"] == self.trust)
        self.assertEqual(row["basis"], "plan")
        self.assertEqual(row["outturn_income"], D(2500 + 6000))
        self.assertEqual(row["suggest_income"], D(9000))   # 8,500 to the nearest 1,000 (half up)
        self.assertEqual(d["next_year"], Y + 1)

    def test_fund_without_a_plan_is_scaled_up_from_its_pace(self):
        from reports.services.budget_estimates import budget_estimates
        Expense.objects.create(date=dt.date(Y, 2, 10), department=self.lcb, description="Fuel",
                               amount=D(5000), category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.tr)
        Budget.objects.filter(department=self.lcb).delete()
        d = budget_estimates(Y, dt.date(Y, 12, 31))
        row = next(r for r in d["rows"] if r["dept"] == self.lcb)
        self.assertEqual(row["basis"], "actual")
        self.assertEqual(row["outturn_expense"], D(5000))
        self.assertEqual(row["bf_next"], D("42391") - D(5000))

    def test_page_renders_and_exports(self):
        self.income(self.tb, "Tithe", [D(1000)] * 12)
        self.expense(self.yb, "Camp", self.m(dec=126000))
        r = self.client.get(reverse("report_budget_estimates"), {"year": Y}, follow=True)
        self.assertContains(r, f"Estimates for {Y + 1}")
        x = self.client.get(reverse("report_budget_estimates"), {"year": Y, "export": "xlsx"},
                            follow=True)
        self.assertEqual(x.status_code, 200)
        self.assertIn("spreadsheetml", x["Content-Type"])

    def test_start_next_year_copies_lines_once(self):
        self.expense(self.yb, "Camp", self.m(dec=126000))
        self.income(self.yb, "Registration", self.m(jan=24000))
        url = reverse("report_budget_estimates")
        self.client.post(url, {"year": Y, "action": "start_next"})
        nb = Budget.objects.get(year=Y + 1, department=self.youth)
        self.assertEqual(nb.lines.get().month_amounts()[11], D(126000))
        self.assertEqual(nb.amount, D(126000))
        self.assertEqual(nb.income_lines.count(), 1)
        self.client.post(url, {"year": Y, "action": "start_next"})
        self.assertEqual(nb.lines.count(), 1)

    def test_start_next_year_refused_when_next_year_is_approved(self):
        self.expense(self.yb, "Camp", self.m(dec=126000))
        BudgetYear.objects.create(year=Y + 1, status="APPROVED")
        self.client.post(reverse("report_budget_estimates"), {"year": Y, "action": "start_next"})
        self.assertFalse(Budget.objects.filter(year=Y + 1, department=self.youth).exists())


class Pr97ReviewTests(MainFundsOnlyTests):
    """Findings from the automated review of PR 97."""

    def test_adopt_keeps_headline_plans_on_both_sides(self):
        self.yb.amount = D(1000)
        self.yb.save()
        pb = Budget.objects.create(year=Y, department=self.potluck, amount=D(600))
        self.income(pb, "Sales", self.m(mar=200))
        self.client.post(reverse("budget_lines", args=[self.youth.id]),
                         {"year": Y, "action": "adopt_folded"})
        self.yb.refresh_from_db()
        self.assertEqual(self.yb.lines_total, D(1600))
        self.assertEqual(self.yb.amount, D(1600))
        self.assertEqual(self.yb.income_total, D(200))

    def test_start_next_year_checks_the_whole_main_fund(self):
        from reports.services.budget_estimates import start_next_year
        self.expense(Budget.objects.create(year=Y, department=self.potluck), "Food", self.m(mar=500))
        self.expense(self.yb, "Camp", self.m(dec=900))
        start_next_year(Y)
        nb = Budget.objects.get(year=Y + 1, department=self.youth)
        self.assertEqual(sorted(nb.lines.values_list("name", flat=True)), ["Camp", "Food"])
        self.assertFalse(Budget.objects.filter(year=Y + 1, department=self.potluck).exists())
        start_next_year(Y)
        self.assertEqual(nb.lines.count(), 2)

    def test_fund_with_funds_budgeted_under_it_cannot_become_a_sub_account(self):
        from departments.forms import DepartmentForm
        f = DepartmentForm(data={"name": "Youth", "parent": self.mg.id, "fund_type": "LOCAL",
                                 "category": "MINISTRY", "opening_balance": "33316",
                                 "show_in_expenses": "on"}, instance=self.youth)
        self.assertFalse(f.is_valid())
        self.assertIn("parent", f.errors)


class TemplateMainFundsTests(MainFundsOnlyTests):
    def test_template_lists_main_funds_and_where_others_budget(self):
        import io
        import openpyxl
        r = self.client.get(reverse("budget_template_download"), {"year": Y})
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        listed = [c.value for c in wb["Lists"]["A"][1:] if c.value]
        self.assertIn("Youth", listed)
        self.assertNotIn("Potluck", listed)
        self.assertNotIn("Master Guide", listed)
        rows = {row[0]: row[1] for row in wb["Where funds budget"].iter_rows(min_row=2, values_only=True)}
        self.assertEqual(rows["Potluck"], "Youth")
        self.assertEqual(rows["Master Guide"], "Youth")
