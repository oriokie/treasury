"""Batch 8 — member statement, audit log and changes in net assets on the
report registry: figures equal the legacy pages' for the same filters, each
renders, and each .xlsx opens with the expected header and total."""
import datetime as dt
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from reports.registry_test_utils import RegistryCase

S, E = "2026-03-01", "2026-04-30"


class _Batch(RegistryCase, TestCase):
    def setUp(self):
        self.seed()


class MemberStatementTests(_Batch):
    def test_figures_equal_legacy(self):
        r = self.render("member_statement_v2", start=S, end=E, member=self.m1.id)
        from reports.services.member_giving import statement
        st = statement(self.m1, dt.date.fromisoformat(S), dt.date.fromisoformat(E))
        legacy = {"rows": st["by_fund"], "total": st["total"]}   # the retired page's
        s = self.section(r, "member_statement")
        self.assertEqual(s.total.cells["total"], legacy["total"])
        self.assertEqual(legacy["total"], Decimal("1150"))
        self.assertEqual(len(s.rows), len(legacy["rows"]))

    def test_asks_for_a_member(self):
        r = self.render("member_statement_v2", start=S, end=E)
        self.assertEqual(self.section(r, "member_statement").kind, "info")

    def test_renders_and_exports(self):
        self.assertPageRenders("member_statement_v2", start=S, end=E,
                               member=self.m1.id)
        ws = self.workbook("member_statement_v2", start=S, end=E,
                           member=self.m1.id).active
        self.assertHeader(ws, "Fund", "Gifts", "Amount")
        self.assertTotal(ws, "TOTAL", Decimal("1150"))


class AuditLogTests(_Batch):
    def test_rows_equal_legacy(self):
        for query in ({}, {"model": "Expense"}, {"type": "+"},
                      {"q": "caretaker"}, {"user": self.u.username}):
            with self.subTest(query=query):
                r = self.render("audit_log_v2", **query)
                from reports.services.audit_trail import audit_trail
                legacy = audit_trail(model=query.get("model", ""),
                                     user=query.get("user", ""),
                                     change_type=query.get("type", ""),
                                     q=query.get("q", ""))
                self.assertEqual(len(self.section(r, "audit_log").rows),
                                 len(legacy["records"]))

    def test_renders_and_exports(self):
        self.assertPageRenders("audit_log_v2")
        ws = self.workbook("audit_log_v2").active
        self.assertHeader(ws, "When", "Record type", "Record ID", "Reference")


class ChangesInNetAssetsTests(_Batch):
    def _net_assets(self):
        """What the retired page showed: the net-assets service it called."""
        from reports.services.net_assets import changes_in_net_assets
        return changes_in_net_assets(dt.date.fromisoformat(S),
                                     dt.date.fromisoformat(E))

    def test_figures_equal_legacy(self):
        r = self.render("changes_net_assets_v2", start=S, end=E)
        legacy = self._net_assets()
        rows = {row.cells["line"]: row.cells
                for row in self.section(r, "changes_net_assets").rows}
        end = rows["Net assets, end"]
        self.assertEqual(end["total"], legacy["t_close"])
        self.assertEqual(end["general"], legacy["un"]["closing"])
        self.assertEqual(end["designated"], legacy["al"]["closing"])
        self.assertEqual(rows["Net assets, beginning"]["total"], legacy["t_open"])
        self.assertEqual(rows["Surplus/(deficit) from operations"]["total"],
                         legacy["t_opsurplus"])

    def test_renders_and_exports(self):
        self.assertPageRenders("changes_net_assets_v2", start=S, end=E)
        legacy = self._net_assets()
        ws = self.workbook("changes_net_assets_v2", start=S, end=E).active
        self.assertHeader(ws, "Line", "General net assets")
        self.assertTotal(ws, "Net assets, end", legacy["t_close"])


class StaleMemberTests(_Batch):
    def test_stale_member_asks_again(self):
        self.assertPageRenders("member_statement_v2", start=S, end=E,
                               member=999999)
        s = self.section(self.render("member_statement_v2", start=S, end=E,
                                     member=999999), "member_statement")
        self.assertEqual(s.kind, "info")
        self.assertIn("That member no longer exists", s.extra["text"])
