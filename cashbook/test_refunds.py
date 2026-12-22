"""The refunds register, bank credits claimed as refunds, and the rules that
keep a refund right when its expense changes."""
import datetime as dt
import io
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Claimant, Expense, ExpenseRefund, PettyCashTopUp
from cashbook.services.claimants import create as create_claimant, statement
from cashbook.services.treasury_position import petty_balance_asof
from core.models import PeriodLock
from departments.models import Department
from giving.models import Transaction
from ledger.models import JournalLine
from ledger.services.posting import ensure_chart
from reports.services.balances import fund_balance


def _user(name, role):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=role)[0])
    return u


class RefundBase(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _user("rf_tr", "Treasurer")
        self.client.force_login(self.tr)
        self.fund = Department.objects.create(
            name="Youth", fund_type="LOCAL", category="MINISTRY",
            opening_balance=Decimal("20000"), show_in_expenses=True)
        self.other = Department.objects.create(
            name="Choir", fund_type="LOCAL", category="MINISTRY",
            opening_balance=Decimal("20000"), show_in_expenses=True)
        self.exp = self._expense(amount="5000", description="Camp food",
                                 claimant="Mary Wanjiku")

    def _expense(self, amount="1000", day=dt.date(2026, 6, 2), status="PAID", **kw):
        kw.setdefault("department", self.fund)
        kw.setdefault("description", "Item")
        return Expense.objects.create(
            date=day, amount=Decimal(amount), category="MATERIALS", status=status,
            recorded_by=self.tr, approved_by=self.tr, **kw)

    def _refund(self, exp=None, amount="800", day=dt.date(2026, 6, 5), **kw):
        return ExpenseRefund.objects.create(
            expense=exp or self.exp, amount=Decimal(amount), date=day,
            recorded_by=self.tr, **kw)

    def _credit(self, amount="800", day=dt.date(2026, 6, 6), **kw):
        return Transaction.objects.create(
            date=day, channel="BANK", direction="CREDIT", amount=Decimal(amount),
            allocation_status="REVIEW", confirmed=True,
            core_ref=kw.pop("core_ref", "RF1"), **kw)

    def _post(self, exp=None, **data):
        exp = exp or self.exp
        return self.client.post(reverse("expense_refund", args=[exp.pk]),
                                {"date": "2026-06-05", "amount": "800",
                                 "method": "CASH", **data}, follow=True)

    def _ledger(self, fund):
        """The fund's net cash in the general ledger."""
        rows = JournalLine.objects.filter(department=fund, account__system_key="CASH")
        return sum((r.debit - r.credit for r in rows), Decimal(0))


class RecordingTests(RefundBase):
    def test_expense_in_a_locked_month_can_still_be_refunded_later(self):
        PeriodLock.objects.create(year=2026, month=6, locked_by=self.tr)
        self._post(date="2026-07-03")
        self.assertEqual(self.exp.refunds.get().date, dt.date(2026, 7, 3))

    def test_refund_cannot_be_dated_in_a_locked_month(self):
        PeriodLock.objects.create(year=2026, month=7, locked_by=self.tr)
        self._post(date="2026-07-03")
        self.assertFalse(self.exp.refunds.exists())

    def test_bad_date_or_amount_is_refused_not_guessed(self):
        self._post(date="2026-13-40")
        self._post(amount="abc")
        self._post(date=(dt.date.today() + dt.timedelta(days=2)).isoformat())
        self.assertFalse(self.exp.refunds.exists())

    def test_petty_choice_raises_the_float(self):
        before = petty_balance_asof(dt.date(2026, 6, 30))
        self._post(method="PETTY", reference="SLIP 4")
        r = self.exp.refunds.get()
        self.assertTrue(r.to_petty_cash)
        self.assertEqual((r.method, r.reference), ("CASH", "SLIP 4"))
        self.assertEqual(petty_balance_asof(dt.date(2026, 6, 30)) - before, 800)

    def test_bank_money_cannot_go_into_the_tin(self):
        self._post(method="BANK", to_petty_cash="on")
        self.assertFalse(self.exp.refunds.exists())

    def test_edit(self):
        r = self._refund()
        self.client.post(reverse("expense_refund_edit", args=[self.exp.pk, r.pk]),
                         {"date": "2026-06-07", "amount": "5000", "method": "MPESA",
                          "note": "all of it"})
        r.refresh_from_db()
        self.assertEqual((r.amount, r.method, r.note), (5000, "MPESA", "all of it"))
        self.assertEqual(fund_balance(self.fund), 20000)
        self.assertEqual(self._ledger(self.fund), 0)
        self.client.post(reverse("expense_refund_edit", args=[self.exp.pk, r.pk]),
                         {"date": "2026-06-07", "amount": "5001", "method": "MPESA"})
        r.refresh_from_db()
        self.assertEqual(r.amount, 5000)

    def test_assistant_records_but_does_not_edit_or_remove(self):
        self.client.force_login(_user("rf_as", "Assistant"))
        self._post()
        r = self.exp.refunds.get()
        self.client.post(reverse("expense_refund_edit", args=[self.exp.pk, r.pk]),
                         {"date": "2026-06-07", "amount": "1", "method": "CASH"})
        self.client.post(reverse("expense_refund_delete", args=[self.exp.pk, r.pk]))
        self.assertEqual(self.exp.refunds.get().amount, 800)


class ExpenseChangesTests(RefundBase):
    def _edit(self, **changes):
        e = self.exp
        data = {"date": e.date.isoformat(), "department": e.department_id,
                "description": e.description, "amount": str(e.amount),
                "category": e.category, "expenditure_type": e.expenditure_type,
                "funding_source": e.funding_source, "method": e.method,
                "claimant": e.claimant, "status": e.status}
        return self.client.post(reverse("expense_edit", args=[e.pk]), {**data, **changes})

    def test_expense_cannot_drop_below_what_was_refunded(self):
        self._refund()
        r = self._edit(amount="500")
        self.assertContains(r, "has been refunded")
        r = self._edit(date="2026-06-06")
        self.assertContains(r, "A refund on this expense is dated")
        self.exp.refresh_from_db()
        self.assertEqual((self.exp.amount, self.exp.date), (5000, dt.date(2026, 6, 2)))

    def test_refund_journal_follows_the_expense(self):
        self._refund()
        self.assertEqual(self._ledger(self.fund), -4200)
        self.exp.department = self.other
        self.exp.save()
        self.assertEqual(self._ledger(self.fund), 0)
        self.assertEqual(self._ledger(self.other), -4200)
        self.exp.status = "PENDING"
        self.exp.save()
        self.assertEqual(self._ledger(self.other), 0)

    def test_locked_refund_month_blocks_reposting_from_the_expense(self):
        self._refund(day=dt.date(2026, 7, 2))
        PeriodLock.objects.create(year=2026, month=7, locked_by=self.tr)
        self._edit(department=self.other.pk)
        self._edit(category="TRANSPORT")
        self._edit(amount="4000")
        self.client.post(reverse("expense_approve", args=[self.exp.pk]),
                         {"action": "reject"})
        for action in ("reject", "delete"):
            self.client.post(reverse("expense_bulk"),
                             {"action": action, "ids": [self.exp.pk]})
        self.exp.refresh_from_db()
        self.assertEqual((self.exp.department, self.exp.category, self.exp.amount,
                          self.exp.status), (self.fund, "MATERIALS", 5000, "PAID"))
        self.assertEqual(self._ledger(self.fund), -4200)
        # a change that posts nothing is still allowed
        self._edit(description="Camp food and tea")
        self.exp.refresh_from_db()
        self.assertEqual(self.exp.description, "Camp food and tea")

    def test_float_ignores_a_refund_whose_expense_no_longer_counts(self):
        PettyCashTopUp.objects.create(date=dt.date(2026, 6, 1), amount=Decimal("6000"),
                                      recorded_by=self.tr)
        self.exp.paid_from_petty_cash = True
        self.exp.save()
        self._refund(to_petty_cash=True)
        self.assertEqual(petty_balance_asof(dt.date(2026, 6, 30)), 1800)
        self.exp.status = "PENDING"
        self.exp.save()
        self.assertEqual(petty_balance_asof(dt.date(2026, 6, 30)), 6000)


class BankCreditTests(RefundBase):
    def test_new_refund_from_a_credit_counts_once(self):
        t = self._credit(payer_name="MARY WANJIKU")
        page = self.client.get(reverse("refund_from_bank", args=[t.pk]))
        self.assertContains(page, "Camp food")
        self.assertContains(page, "same name")
        self.client.post(reverse("refund_from_bank", args=[t.pk]), {"expense": self.exp.pk})
        r = self.exp.refunds.get()
        self.assertEqual((r.bank_transaction, r.amount, r.date, r.method),
                         (t, 800, t.date, "BANK"))
        t.refresh_from_db()
        self.assertEqual(t.allocation_status, "MANUAL")
        self.assertTrue(t.excluded_from_income)
        self.assertEqual(fund_balance(self.fund), 15800)
        self.assertFalse(JournalLine.objects.filter(
            entry__source_type="transaction", entry__source_id=t.pk).exists())
        # a later save of the credit must not bring its journal back
        t.save()
        self.assertFalse(JournalLine.objects.filter(
            entry__source_type="transaction", entry__source_id=t.pk).exists())

    def test_matching_an_existing_refund_adds_nothing(self):
        r = self._refund(method="BANK")
        t = self._credit()
        self.assertContains(self.client.get(reverse("refund_list") + "?start=&end="),
                            reverse("refund_from_bank", args=[t.pk]))
        self.client.post(reverse("refund_from_bank", args=[t.pk]), {"refund": r.pk})
        r.refresh_from_db()
        self.assertEqual(r.bank_transaction, t)
        self.assertEqual(ExpenseRefund.objects.count(), 1)
        self.assertEqual(fund_balance(self.fund), 15800)

    def test_only_expenses_with_room_are_offered(self):
        self._refund(amount="4500")
        t = self._credit()
        r = self.client.get(reverse("refund_from_bank", args=[t.pk]))
        self.assertNotContains(r, "Camp food")
        self.client.post(reverse("refund_from_bank", args=[t.pk]), {"expense": self.exp.pk})
        t.refresh_from_db()
        self.assertEqual(t.allocation_status, "REVIEW")
        self.assertEqual(self.exp.refunds.count(), 1)

    def test_removing_the_refund_requeues_the_credit(self):
        t = self._credit()
        self.client.post(reverse("refund_from_bank", args=[t.pk]), {"expense": self.exp.pk})
        r = self.exp.refunds.get()
        self.client.post(reverse("expense_refund_delete", args=[self.exp.pk, r.pk]))
        t.refresh_from_db()
        self.assertEqual(t.allocation_status, "REVIEW")
        self.assertFalse(t.excluded_from_income)

    def test_linked_amount_is_the_banks_and_the_credit_is_protected(self):
        t = self._credit()
        self.client.post(reverse("refund_from_bank", args=[t.pk]), {"expense": self.exp.pk})
        r = self.exp.refunds.get()
        self.client.post(reverse("expense_refund_edit", args=[self.exp.pk, r.pk]),
                         {"amount": "1", "date": "2026-06-08", "note": "change"})
        r.refresh_from_db()
        self.assertEqual((r.amount, r.note), (800, "change"))
        self.client.post(reverse("transaction_reverse", args=[t.pk]))
        t.refresh_from_db()
        self.assertFalse(t.is_reversed)

    def test_not_giving_in_the_sabbath_reconciliation(self):
        from envelopes.reconcile import reconcile_sabbath as build
        t = self._credit()
        t.refresh_from_db()
        self.assertIn("800", str(build(t.service_sabbath)))
        self.client.post(reverse("refund_from_bank", args=[t.pk]), {"expense": self.exp.pk})
        self.assertNotIn("800", str(build(t.service_sabbath)))

    def test_queue_offers_it(self):
        t = self._credit()
        self.assertContains(self.client.get(reverse("queue")),
                            reverse("refund_from_bank", args=[t.pk]))


class SeeingRefundsTests(RefundBase):
    def setUp(self):
        super().setUp()
        create_claimant("Mary Wanjiku", user=self.tr)
        self.exp.refresh_from_db()
        self._refund(note="unspent change")
        choir = self._expense(amount="900", description="Robes", department=self.other)
        self._refund(choir, amount="100", to_petty_cash=True)
        self.url = reverse("refund_list") + "?start=2026-06-01&end=2026-06-30"

    def test_register_and_filters(self):
        r = self.client.get(self.url)
        self.assertContains(r, "Camp food")
        self.assertContains(r, "Robes")
        self.assertEqual(r.context["totals"]["total"], 900)
        self.assertEqual(r.context["totals"]["petty"], 100)
        for q, n in (("&to=PETTY", 1), ("&to=CASH", 1), (f"&fund={self.fund.pk}", 1),
                     ("&q=unspent", 1), (f"&q=%23{self.exp.pk}", 1), ("&q=zzz", 0)):
            self.assertEqual(self.client.get(self.url + q).context["totals"]["n"], n, q)

    def test_excel(self):
        import openpyxl
        r = self.client.get(self.url + "&export=xlsx")
        cells = [c for row in openpyxl.load_workbook(io.BytesIO(r.content)).active.values
                 for c in row]
        self.assertIn("Camp food", cells)
        self.assertIn("Petty cash", cells)

    def test_shown_on_the_expense_list_and_statement(self):
        r = self.client.get(reverse("expense_list") + "?start=2026-06-01&end=2026-06-30")
        self.assertContains(r, "800.00 back")
        self.assertContains(r, 'id="navRefunds"')
        c = Claimant.objects.get(name="Mary Wanjiku")
        self.assertEqual(statement(c)["refunded"], 800)
        self.assertContains(self.client.get(reverse("claimant_detail", args=[c.pk])),
                            "refunded")

    def test_expense_page(self):
        r = self.client.get(reverse("expense_detail", args=[self.exp.pk]))
        self.assertContains(r, "Net cost to Youth")
        self.assertContains(r, "4,200.00")
        ref = self.exp.refunds.get()
        r = self.client.get(reverse("expense_detail", args=[self.exp.pk])
                            + f"?edit_refund={ref.pk}")
        self.assertContains(r, "Save refund")
        self.assertContains(r, 'max="5000.00"')

    def test_auditor_reads_and_leader_is_kept_out(self):
        self.client.force_login(_user("rf_au", "Auditor"))
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        r = self.client.get(reverse("expense_detail", args=[self.exp.pk]))
        self.assertNotContains(r, 'id="refundForm"')
        self.client.force_login(_user("rf_ld", "Leader"))
        self.assertEqual(self.client.get(self.url).status_code, 302)
