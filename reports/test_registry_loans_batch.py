"""Batch 7 — the loan report catalogue on the report registry: totals and
rows equal the legacy /reports/loans/ pages' for the same filters and as-at
date, each renders, and each .xlsx opens with the expected header and total."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from ledger.services import posting
from loans.models import Lender, Loan
from loans.services import loans as svc
from reports.registry_test_utils import RegistryCase

AS_OF = "2026-04-30"

# registry key, legacy url name, section key, total column, legacy context key
CASES = [
    ("loan_liability_v2", "report_loan_liability", "loans_liability",
     "total_outstanding", "total"),
    ("loans_outstanding_v2", "report_loans_outstanding", "loans_outstanding",
     "outstanding_principal", "total"),
    ("loan_ageing_v2", "report_loan_ageing", "loans_ageing_rows",
     "outstanding", "total"),
    ("loans_by_fund_v2", "report_loans_by_fund", "loans_by_fund",
     "outstanding", "total_outstanding"),
    ("loans_by_lender_v2", "report_loans_by_lender", "loans_by_lender",
     "outstanding", "total_outstanding"),
    ("loan_repayments_v2", "report_loan_repayments", "loans_repayments",
     "amount", "total"),
    ("loan_interest_v2", "report_loan_interest", "loans_interest",
     "amount", "total"),
]


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()
        posting.ensure_chart()
        self.acme = Lender.objects.create(name="ACME SACCO")
        self.bob = Lender.objects.create(name="Bob Lender")
        self.l1 = Loan.objects.create(
            lender=self.acme, fund=self.lcb, loan_date=dt.date(2026, 1, 10),
            maturity_date=dt.date(2026, 6, 30), principal_amount=Decimal("10000"),
            interest_rate=Decimal("12"), interest_method="SIMPLE",
            created_by=self.u)
        svc.record_receipt(self.l1, date=dt.date(2026, 1, 10),
                           amount=Decimal("10000"), user=self.u)
        svc.record_repayment(self.l1, date=dt.date(2026, 3, 15),
                             amount=Decimal("2000"), user=self.u)
        svc.record_interest(self.l1, date=dt.date(2026, 3, 15),
                            amount=Decimal("300"), user=self.u)
        self.l2 = Loan.objects.create(
            lender=self.bob, fund=self.tithe, loan_date=dt.date(2025, 5, 1),
            maturity_date=dt.date(2028, 1, 1), principal_amount=Decimal("5000"),
            interest_rate=Decimal("0"), interest_method="SIMPLE",
            created_by=self.u)
        svc.record_receipt(self.l2, date=dt.date(2025, 5, 1),
                           amount=Decimal("5000"), user=self.u)
        svc.convert_to_donation(self.l2, date=dt.date(2026, 2, 1),
                                amount=Decimal("1000"), user=self.u)

    LEGACY_KIND = {
        "report_loan_liability": "liability", "report_loans_outstanding": "outstanding",
        "report_loan_ageing": "ageing", "report_loan_maturity": "maturity",
        "report_loans_by_fund": "by_fund", "report_loans_by_lender": "by_lender",
        "report_loan_repayments": "repayments", "report_loan_interest": "interest",
        "report_loans_converted": "conversions",
    }

    def legacy(self, name, **query):
        """What the retired /reports/loans/ page put in its context: the
        shared loan service, filtered exactly the way that page filtered (the
        loan date only when a period was asked for; as-at for the as-at
        reports). The page is a redirect to the registry report now."""
        from loans.services import reporting
        day = lambda v: dt.date.fromisoformat(v) if v else None
        if name == "report_financing":
            return reporting.financing_activity(day(query["start"]),
                                                day(query["end"]))
        kind = self.LEGACY_KIND[name]
        use_period = bool(query.get("start") or query.get("end"))
        filters = {"start": day(query.get("start")) if use_period else None,
                   "end": day(query.get("end")) if use_period else None,
                   "fund": str(query["fund"]) if query.get("fund") else None,
                   "lender": str(query["lender"]) if query.get("lender") else None,
                   "status": None, "loan_type": None}
        if kind not in ("repayments", "interest", "conversions"):
            filters["as_of"] = day(query.get("as_of")) or dt.date.today()
        return reporting.loan_report(kind, **filters)


class CatalogueTests(_Batch):
    def test_totals_and_rows_equal_legacy(self):
        for query in ({"as_of": AS_OF}, {"as_of": AS_OF, "fund": self.lcb.id},
                      {"as_of": AS_OF, "start": "2026-01-01", "end": "2026-12-31"},
                      {"as_of": AS_OF, "lender": self.bob.id}):
            for key, name, section, col, ctx_key in CASES:
                with self.subTest(key=key, query=query):
                    r = self.render(key, **query)
                    legacy = self.legacy(name, **query)
                    s = self.section(r, section)
                    total = s.total.cells[col] if s.total else Decimal(0)
                    self.assertEqual(total, legacy[ctx_key])
                    self.assertEqual(len(s.rows), len(legacy["rows"]))

    def test_known_figures(self):
        r = self.render("loan_liability_v2", as_of=AS_OF)
        self.assertEqual(self.section(r, "loans_liability")
                         .total.cells["outstanding_principal"], Decimal("12000"))
        r = self.render("loan_liability_v2", as_of=AS_OF, start="2026-01-01",
                        end="2026-12-31")
        self.assertEqual(len(self.section(r, "loans_liability").rows), 1)

    def test_maturity_equals_legacy(self):
        r = self.render("loan_maturity_v2", as_of=AS_OF)
        legacy = self.legacy("report_loan_maturity", as_of=AS_OF)
        kv = {row.cells["item"]: row.cells["amount"]
              for row in self.section(r, "loans_maturity_summary").rows}
        self.assertEqual(kv["Overdue"], legacy["overdue_total"])
        self.assertEqual(kv["Current (within 12 months)"], legacy["current_total"])
        self.assertEqual(kv["Long-term"], legacy["long_term_total"])
        self.assertEqual(legacy["long_term_total"], Decimal("4000"))
        self.assertEqual(len(self.section(r, "loans_maturity_rows").rows),
                         len(legacy["rows"]))

    def test_ageing_buckets_equal_legacy(self):
        r = self.render("loan_ageing_v2", as_of=AS_OF)
        legacy = self.legacy("report_loan_ageing", as_of=AS_OF)
        rows = {row.cells["bucket"]: row.cells["amount"]
                for row in self.section(r, "loans_ageing_buckets").rows}
        self.assertEqual(rows, {k: b["amount"] for k, b in legacy["buckets"].items()})

    def test_conversions_equal_legacy(self):
        r = self.render("loans_converted_v2")
        legacy = self.legacy("report_loans_converted")
        kv = {row.cells["item"]: row.cells["amount"]
              for row in self.section(r, "loans_conversions_summary").rows}
        self.assertEqual(kv["Converted to donations"], legacy["converted_total"])
        self.assertEqual(kv["Written off"], legacy["writeoff_total"])
        self.assertEqual(legacy["converted_total"], Decimal("1000"))

    def test_financing_equals_legacy(self):
        q = {"start": "2026-01-01", "end": "2026-12-31"}
        r = self.render("financing_v2", **q)
        legacy = self.legacy("report_financing", **q)
        self.assertEqual(self.section(r, "financing").total.cells["amount"],
                         legacy["net_financing"])
        self.assertEqual(legacy["net_financing"], Decimal("7700"))


class RenderAndExportTests(_Batch):
    def test_every_loan_report_renders_and_exports(self):
        keys = [c[0] for c in CASES] + ["loan_maturity_v2", "loans_converted_v2"]
        for key in keys:
            with self.subTest(key=key):
                self.assertPageRenders(key, as_of=AS_OF)
                self.workbook(key, as_of=AS_OF)
        self.assertPageRenders("financing_v2")

    def test_liability_workbook(self):
        ws = self.workbook("loan_liability_v2", as_of=AS_OF).active
        self.assertHeader(ws, "Loan no", "Lender", "Fund", "Loan date")
        legacy = self.legacy("report_loan_liability", as_of=AS_OF)
        row = self.find_row(ws, "TOTAL")
        self.assertIn(float(legacy["total"]),
                      [float(v) for v in row if isinstance(v, (int, float))])

    def test_financing_workbook(self):
        q = {"start": "2026-01-01", "end": "2026-12-31"}
        ws = self.workbook("financing_v2", **q).active
        self.assertHeader(ws, "Financing activity", "Amount")
        self.assertTotal(ws, "Net cash from financing", Decimal("7700"))
