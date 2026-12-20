"""Batch 6 — budget pages on the report registry: figures equal the legacy
pages' for the same year (and as-at date), each renders, and each .xlsx opens.
The budget document, review and estimates workbooks are the legacy ones,
cell for cell."""
import io
import datetime as dt
from decimal import Decimal

import openpyxl
from django.test import TestCase
from django.urls import reverse

from departments.models import Budget, BudgetIncomeLine, BudgetLine
from reports.registry_test_utils import RegistryCase


def _cells(content):
    wb = openpyxl.load_workbook(io.BytesIO(content))
    return {ws.title: [[c.value for c in row] for row in ws.iter_rows()]
            for ws in wb.worksheets}


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        b = Budget.objects.create(year=2026, department=self.tithe)
        BudgetIncomeLine.objects.create(budget=b, name="Tithe", amount=Decimal("12000"))
        BudgetLine.objects.create(budget=b, name="Remit", amount=Decimal("6000"))
        lcb = Budget.objects.create(year=2026, department=self.lcb)
        BudgetIncomeLine.objects.create(budget=lcb, name="Offerings",
                                        amount=Decimal("2400"))
        BudgetLine.objects.create(budget=lcb, name="Hall", amount=Decimal("1200"),
                                  quarter="Q2")
        BudgetLine.objects.create(budget=b, name="Shared", amount=Decimal("300"),
                                  source_fund=self.lcb)
        prior = Budget.objects.create(year=2025, department=self.tithe)
        BudgetLine.objects.create(budget=prior, name="Remit", amount=Decimal("5000"))

    def assertSameWorkbook(self, key, legacy_name, **query):
        new = self.client.get(reverse("engine_report", args=[key]),
                              {**query, "export": "xlsx"})
        old = self.client.get(reverse(legacy_name),
                              {**{("as_at" if k == "as_of" else k): v
                                  for k, v in query.items()}, "export": "xlsx"})
        self.assertEqual(new.status_code, 200)
        self.assertEqual(_cells(new.content), _cells(old.content))


class BudgetBoardTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("budget_board_v2", year="2026")
        from reports.services import budget as budget_svc
        legacy = budget_svc.board_budget(2026)["totals"]   # the retired page's
        t = self.section(r, "board_budget").total.cells
        self.assertEqual(t["total"], legacy["budget"])
        self.assertEqual(t["lcb"], legacy["lcb"])
        self.assertEqual(t["prior"], legacy["prior"])
        self.assertEqual(legacy["prior"], Decimal("5000"))

    def test_renders_and_exports(self):
        self.assertPageRenders("budget_board_v2", year="2026")
        from reports.services import budget as budget_svc
        legacy = budget_svc.board_budget(2026)["totals"]
        ws = self.workbook("budget_board_v2", year="2026").active
        self.assertHeader(ws, "Department", "Trust?", "Own funds")
        self.assertTotal(ws, "TOTAL", legacy["prior"])   # last column
        row = self.find_row(ws, "TOTAL")
        self.assertIn(float(legacy["budget"]),
                      [float(v) for v in row if isinstance(v, (int, float))])


class BudgetDocumentTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("budget_document_v2", year="2026")
        legacy = self.client.get(reverse("report_budget_document"),
                                 {"year": "2026"}).context["totals"]
        t = self.section(r, "budget_summary").total.cells
        self.assertEqual(t["income"], legacy["income_total"])
        self.assertEqual(t["expense"], legacy["expense_total"])
        self.assertEqual(t["balance"], legacy["balance"])
        q = self.section(r, "budget_expense_q").total.cells
        self.assertEqual(q["q1"], legacy["expense_q"][0])
        cash = self.section(r, "budget_cash")
        self.assertEqual(cash.rows[-1].cells["closing"],
                         legacy["bf"] + legacy["income_total"] - legacy["expense_total"])

    def test_renders_and_workbook_is_the_legacy_one(self):
        self.assertPageRenders("budget_document_v2", year="2026")
        self.assertSameWorkbook("budget_document_v2", "report_budget_document",
                                year="2026")


class BudgetReviewTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("budget_review_v2", year="2026", as_of="2026-04-30")
        legacy = self.client.get(reverse("report_budget_review"),
                                 {"year": "2026", "as_at": "2026-04-30"}).context["t"]
        t = self.section(r, "review_projected_actual").total.cells
        for k in ("proj_income", "ytd_income", "income", "expense"):
            self.assertEqual(t[k], legacy[k], k)
        self.assertEqual(self.section(r, "review_balances").total.cells["closing"],
                         legacy["closing"])

    def test_renders_and_workbook_is_the_legacy_one(self):
        self.assertPageRenders("budget_review_v2", year="2026", as_of="2026-04-30")
        self.assertSameWorkbook("budget_review_v2", "report_budget_review",
                                year="2026", as_of="2026-04-30")


class BudgetEstimatesTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("budget_estimates_v2", year="2026", as_of="2026-04-30")
        from reports.services.budget_estimates import budget_estimates
        legacy = budget_estimates(2026, dt.date(2026, 4, 30))["totals"]   # retired page's
        t = self.section(r, "budget_estimates").total.cells
        for k in ("budget_income", "outturn_income", "suggest_income",
                  "suggest_expense", "bf_next"):
            self.assertEqual(t[k], legacy[k], k)

    def test_renders_and_workbook_is_the_legacy_one(self):
        self.assertPageRenders("budget_estimates_v2", year="2026", as_of="2026-04-30")
        # the retired page's download, built from the same service
        from reports.services.budget_documents import budget_estimates_xlsx
        from reports.services.budget_estimates import budget_estimates
        d = budget_estimates(2026, dt.date(2026, 4, 30))
        from core.models import SiteConfig
        old = budget_estimates_xlsx({"d": d, "t": d["totals"], "year": 2026,
                                     "church": SiteConfig.get().church_name})
        new = self.client.get(reverse("engine_report", args=["budget_estimates_v2"]),
                              {"year": "2026", "as_of": "2026-04-30", "export": "xlsx"})
        self.assertEqual(new.status_code, 200)
        self.assertEqual(_cells(new.content), _cells(old.content))
