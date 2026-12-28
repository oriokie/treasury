from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, PaymentInstrument
from cashbook.services.payments import suggest_instrument_for_debit, suggest_instruments_for_debits
from departments.models import Department
from giving.models import Transaction
from giving.test_atomicity import _tr
from statements.models import BankAccount


class ChequePickerTests(TestCase):
    def setUp(self):
        self.user = _tr()
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Supplies")
        self.day = date(2026, 7, 10)
        self.bank = BankAccount.objects.create(name="Main")
        self.debit = Transaction.objects.create(
            date=self.day, bank_account=self.bank, channel="BANK", direction="DEBIT",
            amount=Decimal("2100.25"), raw_narration="CHQ No.000412", allocation_status="REVIEW")
        self.url = reverse("debit_matches", args=[self.debit.pk])
        self.resolve = reverse("debit_resolve", args=[self.debit.pk])

    def expense(self, days, **kwargs):
        return Expense.objects.create(**{
            "date": self.day - timedelta(days=days), "amount": self.debit.amount,
            "department": self.fund, "method": "CHEQUE", "description": "Books",
            "recorded_by": self.user, "status": "PAID", **kwargs})

    def choices(self, q=""):
        return self.client.get(self.url, {"q": q}).json()["choices"]

    def instrument(self, exp, **kwargs):
        return PaymentInstrument.objects.create(**{
            "expense": exp, "status": "ISSUED", "method": "CHEQUE",
            "payee": "Book shop", "instrument_number": "412", "amount": self.debit.amount,
            "bank_account": self.bank, "date_issued": self.day - timedelta(days=7), **kwargs})

    def test_number_total_and_payment_date_outrank_recent_partial_or_future(self):
        partial = self.expense(0, amount=1500)
        older = self.expense(15)
        recent = self.expense(45, paid_date=self.day - timedelta(days=1))
        numbered = self.expense(60, voucher_no="000412")
        future = self.expense(-1)
        self.expense(1, status="REJECTED")
        self.expense(1, bank_transaction=self.debit)
        choices = self.choices()
        self.assertEqual([r["ids"] for r in choices],
                         [[e.pk] for e in [numbered, recent, older, future, partial]])
        self.assertEqual(choices[0]["label"], "Cheque number and total")
        self.assertEqual(choices[-1]["label"], "")
        self.assertEqual(self.choices("000412"), [choices[0]])

    def test_exact_and_search_reach_past_three_hundred(self):
        exact = self.expense(90)
        old = self.expense(100, amount=100, description="Unique stationery")
        Expense.objects.bulk_create([
            Expense(date=self.day, amount=200, department=self.fund, recorded_by=self.user)
            for _ in range(310)])
        self.assertEqual(self.choices()[0]["ids"], [exact.pk])
        self.assertEqual(self.choices("stationery")[0]["ids"], [old.pk])

    def test_register_payment_is_one_choice_and_cannot_be_partially_cleared(self):
        a = self.expense(10, amount=1000)
        b = self.expense(10, amount=Decimal("1100.25"), description="Paper")
        other = self.expense(1, amount=Decimal("1100.25"))
        inst = self.instrument(a)
        inst.extra_expenses.add(b)
        first = self.choices()[0]
        self.assertEqual(first["ids"], [a.pk, b.pk])
        self.assertEqual(self.choices("Paper"), [first])
        self.assertEqual(self.choices("412"), [first])
        self.assertEqual(self.choices("000412"), [first])
        self.assertEqual(self.choices("2,100.25"), [first])
        self.client.post(self.resolve, {"kind": "match", "expense": [a.pk, other.pk]})
        inst.refresh_from_db()
        self.assertEqual(inst.status, "ISSUED")
        self.client.post(self.resolve, {"kind": "match", "expense": first["ids"]})
        inst.refresh_from_db()
        self.assertEqual(inst.status, "CLEARED")
        self.assertEqual(Expense.objects.filter(bank_transaction=self.debit).count(), 2)

    def test_other_bank_and_one_cent_difference_never_clear(self):
        other = BankAccount.objects.create(name="Other bank")
        wrong = self.instrument(self.expense(10), bank_account=other)
        short = self.instrument(self.expense(1), amount=Decimal("2100.24"), instrument_number="413")
        self.assertEqual(self.choices(), [])
        self.assertEqual(suggest_instrument_for_debit(self.debit), (None, None))
        for inst in (wrong, short):
            self.client.post(self.resolve, {"kind": "clear_instrument", "instrument": inst.pk})
            self.client.post(self.resolve, {"kind": "match", "expense": inst.expense_id})
        self.debit.refresh_from_db()
        self.assertEqual(self.debit.allocation_status, "REVIEW")
        self.assertFalse(Expense.objects.filter(bank_transaction=self.debit).exists())

    def test_suggestions_batch_repeated_amounts_and_avoid_guessing(self):
        good = self.instrument(self.expense(5))
        self.instrument(self.expense(1), instrument_number="777")
        ambiguous = Transaction.objects.create(
            date=self.day, channel="BANK", direction="DEBIT", bank_account=self.bank,
            amount=self.debit.amount, raw_narration="ATM", allocation_status="REVIEW")
        self.debit.raw_narration += " Account 777"
        with self.assertNumQueries(1):
            result = suggest_instruments_for_debits([self.debit, ambiguous])
        self.assertEqual(result, {self.debit.pk: {"inst": good, "how": "number"}})
