"""Every input path that writes dated money honours the Controls period locks.

Each test locks a month, tries the path against an entry dated in it, and checks
nothing changed; most also confirm the same action still works in an open month,
so the guard is not a blanket refusal.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.models import PeriodLock, SabbathClose, blocked_reasons
from core.roles import TREASURER
from departments.models import Department
from envelopes.models import Envelope
from giving.models import Transaction
from loans.models import Lender, Loan
from loans.services import loans as loan_svc

LOCKED = dt.date(2026, 3, 14)
OPEN = dt.date(2026, 4, 11)


def _treasurer(name="cc_tr"):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
    return u


class Base(TestCase):
    def setUp(self):
        self.user = _treasurer()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(
            name="CcFund", slug="cc-fund", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, active=True,
            show_in_expenses=True, selectable=True)
        PeriodLock.objects.create(year=LOCKED.year, month=LOCKED.month,
                                  locked_by=self.user)


class BlockedReasonsTests(Base):
    def test_matches_entry_blocked_per_date(self):
        from core.models import entry_blocked
        closed = dt.date(2026, 4, 18)
        SabbathClose.objects.create(sabbath=closed, closed_by=self.user)
        dates = [LOCKED, OPEN, closed, None]
        got = blocked_reasons(dates)
        for d in (LOCKED, OPEN, closed):
            self.assertEqual(got.get(d), entry_blocked(d))
        self.assertNotIn(closed, blocked_reasons([closed], check_sabbath=False))

    def test_constant_queries(self):
        days = [dt.date(2026, m, 1) for m in range(1, 13)]
        with self.assertNumQueries(2):
            blocked_reasons(days)


class ExpenseBatchTests(Base):
    def _post(self, when):
        return self.client.post(reverse("expense_batch"), {
            "date": when.isoformat(), "department": self.fund.pk,
            "method": "CASH", "category": "OTHER",
            "line_description": ["Pens"], "line_amount": ["100"],
            "line_category": [""], "line_charge": [""],
        })

    def test_locked_month_is_refused(self):
        self._post(LOCKED)
        self.assertEqual(Expense.objects.count(), 0)

    def test_line_date_override_into_locked_month_is_refused(self):
        self.client.post(reverse("expense_batch"), {
            "date": OPEN.isoformat(), "department": self.fund.pk,
            "method": "CASH", "category": "OTHER",
            "line_description": ["Pens"], "line_amount": ["100"],
            "line_category": [""], "line_charge": [""],
            "line_date": [LOCKED.isoformat()],
        })
        self.assertEqual(Expense.objects.count(), 0)

    def test_open_month_still_saves(self):
        self._post(OPEN)
        self.assertEqual(Expense.objects.count(), 1)


class ExpenseApproveTests(Base):
    def _exp(self, when):
        return Expense.objects.create(
            date=when, department=self.fund, description="Chairs",
            amount=Decimal("500"), category="OTHER", method="CASH",
            status=Expense.Status.PENDING, recorded_by=self.user)

    def test_locked_expense_cannot_be_approved(self):
        e = self._exp(LOCKED)
        self.client.post(reverse("expense_approve", args=[e.pk]), {"action": "approve"})
        e.refresh_from_db()
        self.assertEqual(e.status, Expense.Status.PENDING)

    def test_open_expense_can_be_approved(self):
        e = self._exp(OPEN)
        self.client.post(reverse("expense_approve", args=[e.pk]), {"action": "approve"})
        e.refresh_from_db()
        self.assertEqual(e.status, Expense.Status.APPROVED)


class PrepaymentTests(Base):
    def test_locked_prepayment_is_refused(self):
        self.client.post(reverse("prepayment_create"), {
            "date": LOCKED.isoformat(), "description": "Insurance",
            "amount": "1200", "department": self.fund.pk, "category": "OTHER",
            "months": "12", "start_date": LOCKED.isoformat()})
        self.assertEqual(Expense.objects.count(), 0)


class ExpenseSpreadsheetTests(Base):
    def _xlsx(self, rows, header):
        import io
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Expenses"
        ws.append(header)
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "x.xlsx"
        return buf

    def test_import_skips_locked_rows_only(self):
        f = self._xlsx(
            [[LOCKED.isoformat(), self.fund.name, "Locked row", 100],
             [OPEN.isoformat(), self.fund.name, "Open row", 200]],
            ["Date", "Fund", "Description", "Amount"])
        r = self.client.post(reverse("expense_import"), {"file": f})
        plan = {p["description"]: p for p in r.context["plan"]}
        self.assertFalse(plan["Locked row"]["ok"])
        self.assertTrue(plan["Open row"]["ok"])
        self.client.post(reverse("expense_import"), {"apply": "1"})
        self.assertEqual(list(Expense.objects.values_list("description", flat=True)),
                         ["Open row"])

    def test_apply_rechecks_locks_after_the_preview(self):
        f = self._xlsx([[OPEN.isoformat(), self.fund.name, "Later locked", 50]],
                       ["Date", "Fund", "Description", "Amount"])
        self.client.post(reverse("expense_import"), {"file": f})
        PeriodLock.objects.create(year=OPEN.year, month=OPEN.month, locked_by=self.user)
        self.client.post(reverse("expense_import"), {"apply": "1"})
        self.assertEqual(Expense.objects.count(), 0)

    def test_recategorise_skips_locked_expenses(self):
        locked = Expense.objects.create(
            date=LOCKED, department=self.fund, description="a", amount=Decimal("1"),
            category="OTHER", method="CASH", status=Expense.Status.PAID,
            recorded_by=self.user)
        open_ = Expense.objects.create(
            date=OPEN, department=self.fund, description="b", amount=Decimal("1"),
            category="OTHER", method="CASH", status=Expense.Status.PAID,
            recorded_by=self.user)
        f = self._xlsx([[locked.pk, "TRANSPORT"], [open_.pk, "TRANSPORT"]],
                       ["ID", "New category (edit this)"])
        self.client.post(reverse("expense_recategorize"), {"file": f})
        locked.refresh_from_db()
        open_.refresh_from_db()
        self.assertEqual(locked.category, "OTHER")
        self.assertEqual(open_.category, "TRANSPORT")


class EnvelopeMoveTests(Base):
    def _env(self, no, date):
        return Envelope.objects.create(
            date=date, receipt_no=no, contributor_name="SOMEONE", channel="CASH",
            total=Decimal("10"), recorded_by=self.user)

    def test_single_move_out_of_locked_month_refused(self):
        e = self._env("A1", LOCKED)
        self.client.post(reverse("envelope_reassign", args=[e.pk]),
                         {"sabbath": OPEN.isoformat()})
        e.refresh_from_db()
        self.assertEqual(e.date, LOCKED)

    def test_single_move_into_locked_month_refused(self):
        e = self._env("A2", OPEN)
        self.client.post(reverse("envelope_reassign", args=[e.pk]),
                         {"sabbath": LOCKED.isoformat()})
        e.refresh_from_db()
        self.assertEqual(e.date, OPEN)

    def test_single_move_between_open_dates_works(self):
        e = self._env("A3", OPEN)
        target = OPEN + dt.timedelta(days=7)
        self.client.post(reverse("envelope_reassign", args=[e.pk]),
                         {"sabbath": target.isoformat()})
        e.refresh_from_db()
        self.assertEqual(e.date, target)

    def test_bulk_move_leaves_frozen_receipts_alone(self):
        frozen = self._env("B1", LOCKED)
        free = self._env("B2", OPEN)
        target = OPEN + dt.timedelta(days=7)
        self.client.post(reverse("envelope_bulk_reassign"),
                         {"sabbath": target.isoformat(),
                          "ids": [frozen.pk, free.pk]})
        frozen.refresh_from_db()
        free.refresh_from_db()
        self.assertEqual(frozen.date, LOCKED)
        self.assertEqual(free.date, target)

    def test_bulk_move_into_closed_sabbath_refused(self):
        closed = OPEN + dt.timedelta(days=7)
        SabbathClose.objects.create(sabbath=closed, closed_by=self.user)
        free = self._env("B3", OPEN)
        self.client.post(reverse("envelope_bulk_reassign"),
                         {"sabbath": closed.isoformat(), "ids": [free.pk]})
        free.refresh_from_db()
        self.assertEqual(free.date, OPEN)


class BankCreditControlTests(Base):
    def _credit(self, when, ref, status="REVIEW", dept=None):
        return Transaction.objects.create(
            date=when, channel="BANK", direction="CREDIT", amount=Decimal("100"),
            reference=ref, allocation_status=status, confirmed=True, department=dept)

    def test_bulk_allocate_skips_locked(self):
        locked = self._credit(LOCKED, "L1")
        free = self._credit(OPEN, "F1")
        self.client.post(reverse("queue_bulk_allocate"), {
            "txn": [locked.pk, free.pk], "department": str(self.fund.pk)})
        locked.refresh_from_db()
        free.refresh_from_db()
        self.assertEqual(locked.allocation_status, "REVIEW")
        self.assertIsNone(locked.department_id)
        self.assertEqual(free.department_id, self.fund.pk)

    def test_queue_csv_import_skips_locked(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        locked = self._credit(LOCKED, "L2")
        free = self._credit(OPEN, "F2")
        csv = (f"id,allocate_to_fund\n{locked.pk},{self.fund.name}\n"
               f"{free.pk},{self.fund.name}\n").encode()
        self.client.post(reverse("queue_import"),
                         {"file": SimpleUploadedFile("q.csv", csv)})
        locked.refresh_from_db()
        free.refresh_from_db()
        self.assertEqual(locked.allocation_status, "REVIEW")
        self.assertEqual(free.department_id, self.fund.pk)

    def test_mark_processed_skips_locked(self):
        locked = self._credit(LOCKED, "L3", "AUTO", self.fund)
        free = self._credit(OPEN, "F3", "AUTO", self.fund)
        plan = [{"status": "ok", "reference": t.reference, "amount": None,
                 "txn_ids": [t.pk], "matches": [], "detail": ""}
                for t in (locked, free)]
        s = self.client.session
        s["mark_processed_plan"] = plan
        s.save()
        self.client.post(reverse("mark_processed_import"), {"apply": "1"})
        locked.refresh_from_db()
        free.refresh_from_db()
        self.assertFalse(locked.manual_receipt)
        self.assertTrue(free.manual_receipt)

    def test_held_gifts_confirm_skips_locked(self):
        locked = Transaction.objects.create(
            date=LOCKED, channel="BANK", direction="CREDIT", amount=Decimal("100"),
            reference="L4", allocation_status="AUTO", confirmed=False,
            department=self.fund)
        free = Transaction.objects.create(
            date=OPEN, channel="BANK", direction="CREDIT", amount=Decimal("100"),
            reference="F4", allocation_status="AUTO", confirmed=False,
            department=self.fund)
        self.client.post(reverse("held_gifts_review"), {"confirm_all": "1"})
        locked.refresh_from_db()
        free.refresh_from_db()
        self.assertFalse(locked.confirmed)
        self.assertTrue(free.confirmed)

    def test_reconcile_apply_skips_locked_credit(self):
        locked = self._credit(LOCKED, "L5", "AUTO", self.fund)
        self.client.post(reverse("reconcile_apply"),
                         {"mark_receipted": [locked.pk], "date": OPEN.isoformat()})
        locked.refresh_from_db()
        self.assertFalse(locked.excluded_from_income)
        self.assertEqual(locked.department_id, self.fund.pk)


class LoanControlTests(Base):
    def setUp(self):
        super().setUp()
        self.lender = Lender.objects.create(name="CC LENDER")
        self.loan = Loan.objects.create(
            lender=self.lender, fund=self.fund, loan_date=OPEN,
            principal_amount=Decimal("1000"))
        loan_svc.record_receipt(self.loan, date=OPEN, amount=Decimal("1000"),
                                user=self.user)

    def test_service_refuses_locked_dates(self):
        from django.core.exceptions import ValidationError
        for call in (
            lambda: loan_svc.record_receipt(self.loan, date=LOCKED, amount=Decimal("5"),
                                            user=self.user),
            lambda: loan_svc.record_repayment(self.loan, date=LOCKED,
                                              amount=Decimal("5"), user=self.user),
            lambda: loan_svc.record_interest(self.loan, date=LOCKED,
                                             amount=Decimal("5"), user=self.user),
        ):
            with self.assertRaises(ValidationError):
                call()

    def test_bank_intake_is_not_blocked(self):
        # A prevalidated monthly exception does not authorize a drawdown
        # before the loan existed. The real matcher selects a dated loan.
        from django.core.exceptions import ValidationError
        with self.assertRaisesMessage(ValidationError, "cannot predate"):
            loan_svc.record_receipt(self.loan, date=LOCKED, amount=Decimal("5"),
                                    user=None, enforce_period_lock=False)
        earlier, created = loan_svc.loan_for_receipt(self.lender, self.fund, LOCKED)
        self.assertTrue(created)
        self.assertNotEqual(earlier, self.loan)
        txn = loan_svc.record_receipt(
            earlier, date=LOCKED, amount=Decimal("5"), user=None,
            enforce_period_lock=False)
        self.assertIsNotNone(txn)
        self.assertEqual(txn.loan, earlier)
        self.assertEqual(self.loan.outstanding_asof(LOCKED), 0)

    def test_actual_automatic_intake_rechecks_the_lock(self):
        from types import SimpleNamespace
        from django.core.exceptions import ValidationError
        before = Loan.objects.count()
        with self.assertRaises(ValidationError):
            loan_svc.intake_bank_receipt(SimpleNamespace(fund=self.fund), date=LOCKED,
                amount=Decimal("5"), reference="Sample", phone="", name="Test lender",
                raw_narration="Kijani")
        self.assertEqual(Loan.objects.count(), before)

    def test_explicit_monthly_exception_cannot_change_a_closed_year(self):
        from core.models import YearEndClose, FundCarryForward
        from django.core.exceptions import ValidationError
        close = YearEndClose.objects.create(year=OPEN.year, closed_by=self.user)
        FundCarryForward.objects.create(close=close, department=self.fund, closing_balance=1000)
        with self.assertRaises(ValidationError):
            loan_svc.record_receipt(self.loan, date=OPEN, amount=Decimal("5"),
                                    user=None, enforce_period_lock=False)
        self.assertEqual(self.loan.outstanding_asof(OPEN), 1000)

    def test_repayment_view_refuses_locked(self):
        before = Expense.objects.count()
        r = self.client.post(reverse("loan_repay", args=[self.loan.pk]), {
            "date": LOCKED.isoformat(), "amount": "100", "method": "CASH"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Expense.objects.count(), before)

    def test_repayment_in_open_month_works(self):
        loan_svc.record_repayment(self.loan, date=OPEN, amount=Decimal("100"),
                                  user=self.user)
        self.assertEqual(Expense.objects.filter(category="LOAN_REPAYMENT").count(), 1)


class AssetControlTests(Base):
    def test_depreciation_run_cannot_post_into_locked_month(self):
        from assets.models import DepreciationRun
        from assets.services import runs
        run = DepreciationRun.objects.create(
            year=LOCKED.year, month=LOCKED.month,
            run_date=dt.date(LOCKED.year, LOCKED.month, 31))
        with self.assertRaises(ValueError):
            runs.post_run(run)
        run.refresh_from_db()
        self.assertEqual(run.status, DepreciationRun.Status.DRAFT)
