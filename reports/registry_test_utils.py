"""Shared fixture and assertions for the registry-report equivalence tests.

Not a test module itself (no ``test_`` prefix): the batch test modules mix
:class:`RegistryCase` into their ``TestCase`` classes.
"""
import datetime as dt
import io
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import RequestFactory
from django.urls import reverse

from core.reporting import registry
from core.roles import TREASURER


def make_treasurer(name="reg_tr"):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
    return u


class RegistryCase:
    """Mixin: render a registry report, find its sections, download its Excel
    and read headers / totals back with openpyxl."""

    # ---- fixture --------------------------------------------------------
    def seed(self):
        """A small, varied ledger: trust + local funds, a sub-account,
        member and loose credits across two months, an expense, envelopes."""
        from cashbook.models import Expense
        from departments.models import Department
        from envelopes.models import Envelope
        from giving.models import Transaction
        from members.models import Member
        self.u = make_treasurer()
        self.client.force_login(self.u)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.lcb = Department.objects.create(name="Local Church Budget",
                                             fund_type="LOCAL")
        self.sub = Department.objects.create(name="LCB Hall", fund_type="LOCAL",
                                             parent=self.lcb)
        self.m1 = Member.objects.create(name="Ann Giver", phone="0700000001",
                                        group="YOUTH")
        self.m2 = Member.objects.create(name="Ben Giver", phone="0700000002",
                                        group="AMM")
        for d, dept, amt, member, channel in [
                (dt.date(2026, 3, 7), self.tithe, "1000", self.m1, "CASH"),
                (dt.date(2026, 3, 14), self.lcb, "400", self.m2, "CASH"),
                (dt.date(2026, 3, 21), self.sub, "150", self.m1, "BANK"),
                (dt.date(2026, 4, 4), self.tithe, "700", None, "CASH")]:
            Transaction.objects.create(
                date=d, amount=Decimal(amt), direction="CREDIT", confirmed=True,
                channel=channel, allocation_status="MANUAL", department=dept,
                member=member, payer_name="Loose giver" if not member else "")
        Expense.objects.create(date=dt.date(2026, 3, 20), department=self.lcb,
                               description="Hall", amount=Decimal("250"),
                               category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.u, claimant="Caretaker")
        for date, receipt, tithe, lcb in [(dt.date(2026, 3, 7), "E1", 100, 0),
                                          (dt.date(2026, 3, 7), "E2", 200, 50)]:
            e = Envelope.objects.create(
                date=date, receipt_no=receipt, contributor_name="Giver " + receipt,
                channel="CASH", total=Decimal(tithe + lcb), recorded_by=self.u)
            if tithe:
                e.lines.create(department=self.tithe, amount=Decimal(tithe))
            if lcb:
                e.lines.create(department=self.lcb, amount=Decimal(lcb))

    # ---- rendering ------------------------------------------------------
    def render(self, key, **query):
        req = RequestFactory().get("/", query)
        req.user = self.u
        return registry.get(key).render(req)

    @staticmethod
    def section(rendered, key):
        for s in rendered.sections:
            if s.key == key:
                return s
        raise AssertionError(f"no section {key!r} in "
                             f"{[s.key for s in rendered.sections]}")

    @staticmethod
    def kv(section):
        """A keyvalue section as {label: value}."""
        return {r.cells["label"]: r.cells["value"] for r in section.rows}

    def assertPageRenders(self, key, **query):
        url = reverse("engine_report", args=[key])
        r = self.client.get(url, query)
        self.assertEqual(r.status_code, 200, f"{key} page did not render")
        return r

    # ---- Excel ----------------------------------------------------------
    def workbook(self, key, **query):
        import openpyxl
        url = reverse("engine_report", args=[key])
        r = self.client.get(url, {**query, "export": "xlsx"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r["Content-Type"])
        return openpyxl.load_workbook(io.BytesIO(r.content))

    @staticmethod
    def find_row(ws, *values):
        """The first row (as a list of values) containing all ``values`` in
        order as consecutive cells."""
        values = list(values)
        for row in ws.iter_rows(values_only=True):
            row = list(row)
            for i in range(len(row) - len(values) + 1):
                if row[i:i + len(values)] == values:
                    return row
        return None

    def assertHeader(self, ws, *labels):
        self.assertIsNotNone(self.find_row(ws, *labels),
                             f"header {labels} not on sheet {ws.title}")

    def assertTotal(self, ws, label, value):
        """A row starting with ``label`` whose last number equals ``value``,
        styled bold."""
        for row in ws.iter_rows():
            texts = [c for c in row if c.value not in (None, "")]
            if texts and str(texts[0].value) == label:
                nums = [c.value for c in row
                        if isinstance(c.value, (int, float, Decimal))]
                self.assertTrue(nums, f"{label} row has no figures")
                self.assertAlmostEqual(float(nums[-1]), float(value), places=2)
                self.assertTrue(texts[0].font.bold, f"{label} row is not bold")
                return
        raise AssertionError(f"no {label!r} row on sheet {ws.title}")

    def assertSheets(self, wb, *names):
        for name in names:
            self.assertIn(name, wb.sheetnames)


# ---- reading a registry report's figures outside RegistryCase -------------
def render_report(key, user, **query):
    """Render registry report ``key`` for ``user`` with GET ``query``."""
    req = RequestFactory().get("/", {k: v for k, v in query.items()
                                     if v is not None})
    req.user = user
    return registry.get(key).render(req)


_LABEL_CELLS = ("label", "line", "item", "name", "fund", "account", "bucket",
                "month", "category")


def report_lines(rendered, column=None):
    """Every row of every section as ``{label: amount}``: the row's label
    cell (label/line/item/name/...) against ``column`` (or the row's first
    Decimal cell). Section totals are included under ``"<section key>:total"``.
    Later rows win on a repeated label, so ask for a section when it matters."""
    out = {}

    def amount(cells):
        if column:
            return cells.get(column)
        for v in cells.values():
            if isinstance(v, Decimal):
                return v
        return None

    for s in rendered.sections:
        for r in getattr(s, "rows", []) or []:
            cells = r.cells
            label = next((cells[c] for c in _LABEL_CELLS if cells.get(c)), None)
            if label is not None:
                out[str(label).strip()] = amount(cells)
        if getattr(s, "total", None) is not None:
            out[f"{s.key}:total"] = amount(s.total.cells)
    return out


def statement_lines(key, user, **query):
    """``report_lines`` of registry report ``key`` rendered for ``user``."""
    return report_lines(render_report(key, user, **query))


# ---- the retired statement pages' figures, from the registry statements ----
# Tests written against the old pages' context keys read the same figures
# from the registry report that replaced each page.

def position(user, **query):
    """Statement of financial position (financial_position_v2) as the old
    page's context keys. ``balanced`` is the statement's own proof: the funds
    employed equal net assets, and net assets equal the net_assets metric."""
    from core.metrics import metrics
    r = render_report("financial_position_v2", user, **query)
    v = report_lines(r)
    bank, petty, adv = (v["Bank (funds on hand)"], v["Petty cash float"],
                        v["Staff advances (receivable)"])
    as_of = r.context.end
    out = {
        "as_of": as_of, "cash_on_hand": bank, "petty": petty, "advances": adv,
        "cash": bank + petty + adv, "pending": v["Receipts pending allocation"],
        "prepaid": v["Prepayments (unexpired)"], "nbv": v.get("Net book value",
                                                             Decimal(0)),
        "total_assets": v["TOTAL ASSETS"],
        "trust_receipted": v["Trust funds payable — receipted"],
        "trust_unreceipted": v["Trust funds payable — not yet receipted"],
        "trust_payable": (v["Trust funds payable — receipted"]
                          + v["Trust funds payable — not yet receipted"]),
        "loans_current": v["Loans payable — current"],
        "loans_long_term": v["Loans payable — long term"],
        "loans_payable": (v["Loans payable — current"]
                          + v["Loans payable — long term"]),
        "payables": v["Accounts payable"], "accruals": v["Accrued expenses"],
        "total_liabilities": v["TOTAL LIABILITIES"],
        "net_assets": v["NET ASSETS"], "funds": v["TOTAL FUNDS"],
        "unallocated": v["Unallocated (general) funds"],
        "allocated": v["Allocated (board-designated) funds"],
        "lines": v, "rendered": r,
    }
    out["balanced"] = (out["funds"] == out["net_assets"]
                       and out["net_assets"] == metrics.net_assets(as_of)["total"]
                       and out["total_assets"] == out["total_liabilities"]
                       + out["net_assets"])
    return out


def income_statement(user, **query):
    """Statement of income & expenditure (income_statement_v2) as the old
    page's context keys."""
    v = statement_lines("income_statement_v2", user, **query)
    return {"total_income": v["Total revenue"],
            "total_recurrent": v["Total recurrent expenditure"],
            "total_capital": v["Total capital expenditure"],
            "operating": v["Operating surplus/(deficit)"],
            "surplus": v["Net surplus/(deficit)"],
            "na_open": v["Net assets brought forward"],
            "net_transfers": v["Net inter-fund transfers"],
            "na_close": v["Net assets carried forward"],
            "depreciation": -v.get("Depreciation charged", Decimal(0)),
            "donated_assets": v.get("Assets donated in kind", Decimal(0)),
            "disposal_gain_loss": v.get("Gain/(loss) on disposals", Decimal(0)),
            "na_total": v.get("Total net assets (per Statement of Financial "
                              "Position)"),
            "lines": v}


def cash_flows(user, **query):
    """Statement of cash flows (cash_flow_v2) as the old page's keys."""
    r = render_report("cash_flow_v2", user, **query)
    v = report_lines(r)
    out = {"net_change": v["Net increase/(decrease) in cash"],
           "opening": v["Cash & bank at beginning of period"],
           "closing": v["Cash & bank at end of period"],
           "operating": v["Net cash from operating activities"],
           "investing": v["Net cash used in investing activities"],
           "financing": v["Net cash from financing activities"],
           "capital": -v["Purchase of property & equipment"],
           "loan_receipts": v["Loan receipts (borrowings)"],
           "loan_repayments": -v["Loan principal repayments"], "lines": v}
    # The statement's own proof: opening + movement equals fund cash at the
    # close (computed independently from the fund summary).
    notes = [getattr(s, "note", "") or "" for s in r.sections]
    out["ties"] = any(n.startswith("Reconciles") for n in notes)
    return out
