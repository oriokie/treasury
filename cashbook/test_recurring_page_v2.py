"""The recurring expenses page: cheque numbers, not paying anybody twice, and
the pages themselves (list, schedule, export, copy)."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core import roles
from core.models import SiteConfig
from departments.models import Department

from .models import Expense, PaymentInstrument, RecurringExpense
from .services import recurring as rec


def _treasurer(name="rc-tess"):
    user = User.objects.create_user(name, password="office-pass-1")
    user.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
    return user


class _Base(TestCase):
    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = False
        cfg.enforce_fund_balance = False
        cfg.save()
        self.user = _treasurer()
        self.fund = Department.objects.create(
            name="Pastoral RC", slug="pastoral-rc",
            fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY)
        self.today = dt.date.today()
        self.due = self.today + dt.timedelta(days=20)
        self.sched = RecurringExpense.objects.create(
            description="Caretaker allowance", department=self.fund,
            amount=Decimal("6000"), claimant="John Kamau",
            frequency=RecurringExpense.Frequency.MONTHLY,
            day_of_month=self.due.day, start_date=self.due,
            method=Expense.Method.CHEQUE, created_by=self.user)
        self.client = Client()
        self.client.force_login(self.user)

    def _hand_payment(self, date, **kw):
        fields = dict(date=date, department=self.fund, description="Allowance",
                      amount=Decimal("6000"), claimant="john kamau",
                      status=Expense.Status.APPROVED, recorded_by=self.user)
        fields.update(kw)
        return Expense.objects.create(**fields)


class ChequeNumberTests(_Base):
    def test_a_cheque_payment_needs_its_number(self):
        with self.assertRaisesMessage(ValueError, "cheque number"):
            rec.record_payment(self.sched, self.due, on=self.today, user=self.user)
        self.assertFalse(Expense.objects.filter(recurring=self.sched).exists())

    def test_the_cheque_goes_on_the_payments_register(self):
        exp, inst = rec.record_payment(self.sched, self.due, on=self.today,
                                       user=self.user, reference="004512")
        self.assertEqual(exp.method, "CHEQUE")
        self.assertEqual(inst.instrument_number, "004512")
        self.assertEqual(inst.status, "ISSUED")
        self.assertEqual(inst.expense, exp)
        self.assertEqual(inst.amount, Decimal("6000"))

    def test_a_number_already_on_the_register_is_refused(self):
        rec.record_payment(self.sched, self.due, on=self.today, user=self.user,
                           reference="4512")
        nxt = rec.upcoming_instalments(self.sched, 2)[0]
        with self.assertRaisesMessage(ValueError, "already on the payments register"):
            rec.record_payment(self.sched, nxt, on=self.today, user=self.user,
                               reference="004512")

    def test_cash_needs_no_number_and_is_paid_now(self):
        exp, inst = rec.record_payment(self.sched, self.due, on=self.today,
                                       user=self.user, method="CASH")
        self.assertIsNone(inst)
        self.assertEqual(exp.status, "PAID")
        self.assertEqual(exp.paid_date, self.today)

    def test_pending_expense_keeps_the_cheque_as_a_draft(self):
        cfg = SiteConfig.get(); cfg.require_expense_approval = True; cfg.save()
        clerk = User.objects.create_user("rc-clerk", password="x")
        exp, inst = rec.record_payment(self.sched, self.due, on=self.today,
                                       user=clerk, reference="777")
        self.assertEqual(exp.status, "PENDING")
        self.assertEqual(inst.status, "DRAFT")
        self.assertEqual(inst.instrument_number, "777")

    def test_payment_date_cannot_be_in_the_future(self):
        with self.assertRaisesMessage(ValueError, "future"):
            rec.record_payment(self.sched, self.due, on=self.today + dt.timedelta(days=1),
                               user=self.user, reference="1")

    def test_view_refuses_cheque_without_number(self):
        self.client.post(reverse("recurring_pay_early", args=[self.sched.pk]),
                         {"due_date": self.due.isoformat(), "method": "CHEQUE"})
        self.assertFalse(Expense.objects.filter(recurring=self.sched).exists())

    def test_view_records_cheque(self):
        self.client.post(reverse("recurring_pay_early", args=[self.sched.pk]),
                         {"due_date": self.due.isoformat(), "method": "CHEQUE",
                          "reference": "CHQ-88", "pay_date": self.today.isoformat()})
        exp = Expense.objects.get(recurring=self.sched)
        self.assertEqual(exp.payments.get().instrument_number, "CHQ-88")


class PayingARaisedInstalmentTests(_Base):
    def setUp(self):
        super().setUp()
        self.sched.start_date = self.today - dt.timedelta(days=40)
        self.sched.day_of_month = self.sched.start_date.day
        self.sched.save()
        rec.generate_schedule(self.sched, self.today, self.user)
        self.exp = Expense.objects.filter(recurring=self.sched).first()

    def test_generated_cheque_instalment_needs_a_number(self):
        with self.assertRaisesMessage(ValueError, "cheque number"):
            rec.pay_instalment(self.exp, user=self.user)

    def test_issue_cheque_then_refuse_a_second_payment(self):
        inst = rec.pay_instalment(self.exp, reference="9001", user=self.user)
        self.assertEqual(inst.status, "ISSUED")
        with self.assertRaisesMessage(ValueError, "already being paid"):
            rec.pay_instalment(self.exp, reference="9002", user=self.user)

    def test_it_is_listed_as_awaiting_until_paid(self):
        self.assertIn(self.exp, rec.awaiting_payment(self.sched))
        rec.pay_instalment(self.exp, reference="9001", user=self.user)
        self.assertNotIn(self.exp, rec.awaiting_payment(self.sched))

    def test_view_pays_it(self):
        self.client.post(reverse("recurring_pay_instalment", args=[self.exp.pk]),
                         {"method": "CHEQUE", "reference": "5150"})
        self.assertEqual(self.exp.payments.get().instrument_number, "5150")


class AlreadyPaidByHandTests(_Base):
    def test_record_payment_spots_a_hand_payment(self):
        hand = self._hand_payment(self.due - dt.timedelta(days=3))
        with self.assertRaises(rec.PossibleDuplicate) as cm:
            rec.record_payment(self.sched, self.due, on=self.today, user=self.user,
                               reference="1")
        self.assertEqual(cm.exception.matches, [hand])
        self.assertFalse(Expense.objects.filter(recurring=self.sched).exists())

    def test_it_can_be_paid_anyway_when_it_is_a_different_payment(self):
        self._hand_payment(self.due - dt.timedelta(days=3))
        exp, _ = rec.record_payment(self.sched, self.due, on=self.today,
                                    user=self.user, reference="1",
                                    allow_duplicate=True)
        self.assertEqual(exp.recurring, self.sched)

    def test_different_amount_or_person_is_not_a_duplicate(self):
        self._hand_payment(self.due, amount=Decimal("500"))
        self._hand_payment(self.due, claimant="Someone Else")
        self._hand_payment(self.due, status=Expense.Status.REJECTED)
        self._hand_payment(self.due - dt.timedelta(days=40))
        self.assertFalse(rec.possible_duplicates(self.sched, self.due).exists())

    def test_generation_holds_it_back_then_linking_settles_it(self):
        self.sched.start_date = self.today - dt.timedelta(days=5)
        self.sched.day_of_month = self.sched.start_date.day
        self.sched.save()
        due = self.sched.start_date
        hand = self._hand_payment(due - dt.timedelta(days=2))
        held = []
        n = rec.generate_schedule(self.sched, self.today, self.user, held=held)
        self.assertEqual(n, 0)
        self.assertEqual(held[0][1], due)
        rec.link_existing(self.sched, due, hand)
        hand.refresh_from_db()
        self.assertEqual(hand.recurring_due_date, due)
        self.assertEqual(rec.generate_schedule(self.sched, self.today, self.user), 0)
        self.assertNotIn(due, rec.upcoming_instalments(self.sched, 3))
        self.assertEqual(Expense.objects.filter(recurring=self.sched).count(), 1)

    def test_generate_anyway(self):
        self.sched.start_date = self.today - dt.timedelta(days=5)
        self.sched.day_of_month = self.sched.start_date.day
        self.sched.save()
        due = self.sched.start_date
        self._hand_payment(due)
        self.client.post(reverse("recurring_generate"),
                         {"schedule": self.sched.pk, "force_date": due.isoformat()})
        self.assertTrue(Expense.objects.filter(recurring=self.sched,
                                               recurring_due_date=due).exists())

    def test_view_redirects_to_the_schedule_with_a_warning(self):
        self._hand_payment(self.due)
        r = self.client.post(reverse("recurring_pay_early", args=[self.sched.pk]),
                             {"due_date": self.due.isoformat(), "reference": "1"})
        self.assertRedirects(r, reverse("recurring_detail", args=[self.sched.pk]),
                             fetch_redirect_response=False)
        self.assertFalse(Expense.objects.filter(recurring=self.sched).exists())
        body = self.client.get(r.url).content.decode()
        self.assertIn("Same payment — link it", body)

    def test_link_view(self):
        hand = self._hand_payment(self.due)
        self.client.post(reverse("recurring_link", args=[self.sched.pk]),
                         {"expense": hand.pk, "due_date": self.due.isoformat()})
        hand.refresh_from_db()
        self.assertEqual(hand.recurring, self.sched)


class DuplicateScheduleFormTests(_Base):
    def _data(self, **kw):
        d = {"description": "Caretaker again", "department": self.fund.pk,
             "category": self.sched.category, "expenditure_type": "RECURRENT",
             "amount": "6000", "claimant": "JOHN KAMAU", "method": "CASH",
             "frequency": "MONTHLY", "day_of_month": "5",
             "start_date": self.today.isoformat(), "active": "on"}
        d.update(kw)
        return d

    def test_a_second_schedule_for_the_same_person_is_questioned(self):
        r = self.client.post(reverse("recurring_create"), self._data())
        self.assertEqual(r.status_code, 200)
        self.assertIn("pay them twice", r.content.decode())
        self.assertEqual(RecurringExpense.objects.count(), 1)
        self.client.post(reverse("recurring_create"), self._data(confirm_duplicate="on"))
        self.assertEqual(RecurringExpense.objects.count(), 2)

    def test_end_before_start_is_refused(self):
        r = self.client.post(reverse("recurring_create"), self._data(
            claimant="Other", end_date=(self.today - dt.timedelta(days=1)).isoformat()))
        self.assertIn("before the start date", r.content.decode())

    def test_copy_prefills(self):
        body = self.client.get(reverse("recurring_create") + f"?copy={self.sched.pk}").content.decode()
        self.assertIn("Caretaker allowance (copy)", body)


class PagesTests(_Base):
    def test_list_page(self):
        body = self.client.get(reverse("recurring_list")).content.decode()
        self.assertIn("Caretaker allowance", body)
        self.assertIn('id="rcPayDlg"', body)
        self.assertIn(reverse("recurring_detail", args=[self.sched.pk]), body)

    def test_detail_page(self):
        rec.record_payment(self.sched, self.due, on=self.today, user=self.user,
                           reference="4512")
        body = self.client.get(reverse("recurring_detail", args=[self.sched.pk])).content.decode()
        self.assertIn("Payment history", body)
        self.assertIn("4512", body)
        self.assertIn("early", body)

    def test_export_csv(self):
        r = self.client.get(reverse("recurring_list") + "?export=csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Caretaker allowance", r.content.decode())

    def test_quarterly_next_due_keeps_its_month(self):
        s = RecurringExpense.objects.create(
            description="Rent", department=self.fund, amount=Decimal("1"),
            frequency="QUARTERLY", day_of_month=10,
            start_date=dt.date(2020, 1, 1), created_by=self.user)
        nxt = rec.next_due(s, after=dt.date(2026, 2, 15))
        self.assertEqual(nxt, dt.date(2026, 4, 10))


class MoveAndSkipTests(_Base):
    def setUp(self):
        super().setUp()
        self.sched.method = "CASH"
        self.sched.save()

    def test_skip_drops_the_instalment_and_generation_ignores_it(self):
        rec.adjust_instalment(self.sched, self.due, action="skip", reason="On leave")
        self.assertNotIn(self.due, rec.upcoming_instalments(self.sched, 3))
        rec.generate_schedule(self.sched, self.due + dt.timedelta(days=1), self.user)
        self.assertFalse(Expense.objects.filter(recurring=self.sched).exists())
        with self.assertRaisesMessage(ValueError, "skipped"):
            rec.record_payment(self.sched, self.due, on=self.today, user=self.user)

    def test_undo_a_skip(self):
        rec.adjust_instalment(self.sched, self.due, action="skip")
        rec.adjust_instalment(self.sched, self.due, action="restore")
        self.assertIn(self.due, rec.upcoming_instalments(self.sched, 3))

    def test_moving_later_delays_generation_and_dates_the_expense(self):
        new = self.due + dt.timedelta(days=5)
        rec.adjust_instalment(self.sched, self.due, action="move", moved_to=new)
        self.assertEqual(rec.plan(self.sched, 1)[0]["date"], new)
        self.assertEqual(rec.next_due(self.sched), new)
        rec.generate_schedule(self.sched, self.due + dt.timedelta(days=1), self.user)
        self.assertFalse(Expense.objects.filter(recurring=self.sched).exists())
        rec.generate_schedule(self.sched, new, self.user)
        exp = Expense.objects.get(recurring=self.sched)
        self.assertEqual((exp.date, exp.recurring_due_date), (new, self.due))
        rec.generate_schedule(self.sched, new + dt.timedelta(days=3), self.user)
        self.assertEqual(Expense.objects.filter(recurring=self.sched).count(), 1)

    def test_moving_earlier_raises_it_sooner(self):
        new = self.today - dt.timedelta(days=1)
        rec.adjust_instalment(self.sched, self.due, action="move", moved_to=new)
        n = rec.generate_schedule(self.sched, self.today, self.user)
        self.assertEqual(n, 1)
        exp = Expense.objects.get(recurring=self.sched)
        self.assertEqual((exp.date, exp.recurring_due_date), (new, self.due))
        rec.generate_schedule(self.sched, self.due + dt.timedelta(days=1), self.user)
        self.assertEqual(Expense.objects.filter(recurring=self.sched).count(), 1)

    def test_cannot_adjust_a_paid_instalment(self):
        rec.record_payment(self.sched, self.due, on=self.today, user=self.user)
        with self.assertRaisesMessage(ValueError, "already been recorded"):
            rec.adjust_instalment(self.sched, self.due, action="skip")

    def test_views(self):
        new = self.due + dt.timedelta(days=2)
        self.client.post(reverse("recurring_adjust", args=[self.sched.pk]),
                         {"due_date": self.due.isoformat(), "action": "move",
                          "moved_to": new.isoformat(), "reason": "Holiday"})
        body = self.client.get(reverse("recurring_detail", args=[self.sched.pk])).content.decode()
        self.assertIn("Moved from", body)
        self.client.post(reverse("recurring_adjust", args=[self.sched.pk]),
                         {"due_date": self.due.isoformat(), "action": "skip"})
        body = self.client.get(reverse("recurring_detail", args=[self.sched.pk])).content.decode()
        self.assertIn("Skipped", body)
        list_body = self.client.get(reverse("recurring_list")).content.decode()
        self.assertIn("Change next date", list_body)


class ReviewFollowUpTests(_Base):
    def _raised(self):
        self.sched.start_date = self.today - dt.timedelta(days=40)
        self.sched.day_of_month = self.sched.start_date.day
        self.sched.save()
        rec.generate_schedule(self.sched, self.today, self.user)
        return Expense.objects.filter(recurring=self.sched).first()

    def test_transfer_without_reference_is_still_recorded(self):
        exp = self._raised()
        inst = rec.pay_instalment(exp, method="BANK", user=self.user)
        self.assertIsNotNone(inst)
        self.assertEqual(inst.instrument_number, "")
        self.assertNotIn(exp, rec.awaiting_payment(self.sched))
        with self.assertRaises(ValueError):
            rec.pay_instalment(exp, method="BANK", user=self.user)

    def test_high_value_needs_two_approvals_before_paying(self):
        cfg = SiteConfig.get(); cfg.dual_approval_threshold = Decimal("5000"); cfg.save()
        exp = self._raised()
        exp.status = "APPROVED"; exp.approved_by = self.user; exp.save()
        with self.assertRaisesMessage(ValueError, "two treasurers"):
            rec.pay_instalment(exp, reference="1", user=self.user)
        self.assertFalse(exp.payments.exists())

    def test_high_value_cheque_by_treasurer_stays_pending(self):
        cfg = SiteConfig.get(); cfg.dual_approval_threshold = Decimal("5000"); cfg.save()
        exp, inst = rec.record_payment(self.sched, self.due, on=self.today,
                                       user=self.user, reference="55")
        self.assertEqual(exp.status, "PENDING")
        self.assertEqual(inst.status, "DRAFT")

    def test_undoing_a_skip_after_generation_raises_it_again(self):
        self.sched.method = "CASH"
        self.sched.start_date = self.today - dt.timedelta(days=40)
        self.sched.day_of_month = self.sched.start_date.day
        self.sched.save()
        first = self.sched.start_date
        rec.adjust_instalment(self.sched, first, action="skip")
        rec.generate_schedule(self.sched, self.today, self.user)
        self.assertFalse(Expense.objects.filter(recurring=self.sched, recurring_due_date=first).exists())
        self.sched.refresh_from_db()
        rec.adjust_instalment(self.sched, first, action="restore")
        rec.generate_schedule(self.sched, self.today, self.user)
        self.assertTrue(Expense.objects.filter(recurring=self.sched, recurring_due_date=first).exists())
