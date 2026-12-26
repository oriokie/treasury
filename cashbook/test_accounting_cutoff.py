"""Cash-basis settlement, fees and reversals over an accounting year boundary."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from cashbook.models import Accrual, AdvanceTopUp, Expense, Payable, PettyCashTopUp, StaffAdvance
from cashbook.services import advances, payables, treasury_position as position
from core.models import PeriodLock
from departments.models import Department
from ledger.models import JournalEntry
from ledger.services import posting


DEC = date(2026, 12, 31)
JAN = date(2027, 1, 1)


class AccountingCutoffTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.user = User.objects.create_user("accounts_cutoff", is_superuser=True)
        self.fund = Department.objects.create(name="Facilities", fund_type="LOCAL")

    def lock(self):
        PeriodLock.objects.create(year=2026, month=12, locked_by=self.user)

    def check_posting(self, expense, amount, key):
        entry = JournalEntry.objects.get(source_type="expense", source_id=expense.pk)
        self.assertEqual(entry.date, expense.date)
        self.assertCountEqual(entry.lines.values_list("account__system_key", "debit", "credit"),
                              [(key, amount, 0), ("CASH", 0, amount)])

    def test_invoice_and_accrued_cost_post_only_as_cash_leaves(self):
        for model, report in [(Payable, position.open_payables_total), (Accrual, position.open_accruals_total)]:
            bill = model.objects.create(date=DEC, amount=D("123.45"), description="Water",
                                        department=self.fund, category="UTILITIES", recorded_by=self.user)
            self.assertEqual(bill.balance_asof(date(2026, 12, 30)), 0)
            self.assertEqual(report(DEC), D("123.45"))
            for bad in ("1.999", "Infinity", "NaN", "-1", "123.46"):
                with self.assertRaises(ValidationError):
                    payables.settle(bill, on=DEC, amount=bad, user=self.user)
            self.assertFalse(bill.payments.exists())
            first = payables.settle(bill, on=DEC, amount="23.44", user=self.user)
            last = payables.settle(bill, on=JAN, user=self.user)
            self.assertEqual((bill.settled, bill.settled_on), (True, JAN))
            self.assertEqual(report(DEC), D("100.01"))
            self.assertEqual(report(JAN), 0)
            self.check_posting(first, D("23.44"), "EXP_UTILITIES")
            self.check_posting(last, D("100.01"), "EXP_UTILITIES")
            payables.unlink_payment(last, user=self.user)
            self.assertEqual(report(JAN), D("100.01"))
            self.check_posting(last, D("100.01"), "EXP_UTILITIES")
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), D("-46.88"))
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=JAN), D("-246.90"))

    def test_closed_month_blocks_new_and_unlinked_payment(self):
        bill = Payable.objects.create(date=DEC, amount=D("100"), description="Fuel",
                                      department=self.fund, recorded_by=self.user)
        first = payables.settle(bill, amount="50", user=self.user, on=DEC)
        self.lock()
        with self.assertRaises(ValidationError):
            payables.settle(bill, user=self.user, on=DEC)
        with self.assertRaises(ValidationError):
            payables.unlink_payment(first, user=self.user)
        payables.settle(bill, user=self.user, on=JAN)
        self.assertEqual(position.open_payables_total(DEC), 50)

    def advance(self, petty=False):
        return StaffAdvance.objects.create(
            staff_name="Grace K.", department=self.fund, amount=D("150"), date_issued=DEC,
            purpose="Youth camp", method="CASH", from_petty_cash=petty, issued_by=self.user)

    def spend(self, adv, day, amount, charge=0):
        return advances.record_advance_expense(adv, date=day, desc="Bus", amount=amount, charge=charge,
                                               category="TRANSPORT", user=self.user)

    def test_petty_advance_spending_and_charge_do_not_take_cash_twice(self):
        PettyCashTopUp.objects.create(date=DEC, amount=500, recorded_by=self.user)
        adv = self.advance(petty=True)
        self.assertEqual(position.petty_balance_asof(DEC), 350)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), 0)
        exp, error = self.spend(adv, JAN, "120.49", "1.02")
        self.assertIsNone(error)
        self.assertEqual(position.outstanding_advances_total(DEC), 150)
        self.assertEqual(position.outstanding_petty_advances_total(JAN), D("28.49"))
        self.assertEqual(position.petty_balance_asof(JAN), 350)
        self.check_posting(exp, D("120.49"), "EXP_TRANSPORT")
        self.check_posting(exp.charges.get(), D("1.02"), "EXP_BANK_CHARGE")
        posting.rebuild()
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), 0)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=JAN), D("-121.51"))

    def test_future_topup_cannot_finance_earlier_expense_or_hide_an_overdraft(self):
        adv = self.advance()
        AdvanceTopUp.objects.create(advance=adv, date=JAN, amount=100, issued_by=self.user)
        self.assertEqual(position.outstanding_bank_advances_total(DEC), 50)
        for amount, charge in [("51", 0), ("40", "-10"), ("10.001", 0), ("NaN", 0)]:
            exp, error = self.spend(adv, DEC, amount, charge)
            self.assertTrue(error)
            self.assertIsNone(exp)
        self.lock()
        self.assertTrue(self.spend(adv, DEC, 1)[1])
        self.assertFalse(adv.expenses.exists())
        self.assertIsNone(self.spend(adv, JAN, "100.01")[1])
        self.assertEqual(position.outstanding_bank_advances_total(JAN), D("49.99"))

    def test_correcting_an_advance_moves_the_charge_and_cannot_reopen_december(self):
        from django.contrib.auth.models import Group
        from departments.models import DepartmentLeadership
        leader = User.objects.create_user("leader_cutoff")
        leader.groups.add(Group.objects.get_or_create(name="Leader")[0])
        DepartmentLeadership.objects.create(user=leader, department=self.fund)
        self.client.force_login(leader)
        adv = self.advance()
        url = f"/leader/advances/{adv.pk}/"
        self.client.post(url, {"date": DEC.isoformat(), "description": "Transport",
                               "amount": "75.50", "charge": "0.50", "category": "TRANSPORT"})
        exp = adv.expenses.get(category="TRANSPORT")
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), -76)
        payload = {"action": "edit_expense", "expense_id": exp.pk, "amount": "80.50"}
        self.client.post(url, {**payload, "date": JAN.isoformat()})
        exp.refresh_from_db()
        fee = exp.charges.get()
        self.assertEqual((exp.paid_date, fee.date, fee.paid_date), (JAN, JAN, JAN))
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), 0)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=JAN), -81)
        self.lock()
        self.client.post(url, {**payload, "date": DEC.isoformat()})
        self.assertEqual(posting.fund_balance_from_ledger(self.fund, end=DEC), 0)

    def test_bulk_import_rejects_whole_file_when_one_expense_is_locked(self):
        from io import BytesIO
        import openpyxl
        from django.contrib.auth.models import Group
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.user.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.client.force_login(self.user)
        adv = self.advance()
        wb = openpyxl.Workbook()
        wb.active.append(["Date", "Description", "Amount", "Charge"])
        wb.active.append([JAN, "Bus", 55, 0.5])
        wb.active.append([DEC, "Lunch", 20, 0])
        data = BytesIO()
        wb.save(data)
        self.lock()
        url = f"/advances/{adv.pk}/import/"
        resp = self.client.post(url, {"file": SimpleUploadedFile("expenses.xlsx", data.getvalue())})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(adv.expenses.exists())
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), 0)
        PeriodLock.objects.all().delete()
        self.client.post(url, {"file": SimpleUploadedFile("expenses.xlsx", data.getvalue())})
        self.assertEqual(adv.expenses.count(), 3)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), D("-75.50"))

    def test_sending_charge_and_top_up_undo(self):
        from django.contrib.auth.models import Group
        self.user.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.client.force_login(self.user)
        adv = self.advance()
        url = f"/advances/{adv.pk}/topup/"
        self.client.post(url, {"date": JAN.isoformat(), "amount": "25.30", "charge": "1.23"})
        topup = adv.topups.get()
        self.assertEqual(position.outstanding_bank_advances_total(DEC), 150)
        self.assertEqual(position.outstanding_bank_advances_total(JAN), D("175.30"))
        self.check_posting(topup.charge_expense, D("1.23"), "EXP_BANK_CHARGE")
        self.client.post(f"{url}{topup.pk}/reverse/")
        self.assertFalse(adv.topups.exists())
        self.assertEqual(position.outstanding_bank_advances_total(JAN), 150)
        self.assertEqual(posting.fund_balance_from_ledger(self.fund), 0)
