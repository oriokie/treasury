"""A voucher reserves benefit headroom before it creates any cash movement."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError

from benevolent.services import cases
from benevolent.test_benevolent import SchemeFixture
from cashbook.models import Expense
from ledger.models import JournalEntry
from ledger.services import posting


class BenefitPostingTests(SchemeFixture):
    def test_reserved_approved_and_rejected_voucher(self):
        posting.ensure_chart()
        case = self._case()
        cases.submit_case(case, user=self.clerk)
        cases.assess_case(case, user=self.treasurer)
        cases.approve_case(case, amount=D("20000"), user=self.treasurer)
        with self.assertRaises(ValidationError):
            cases.record_payout(case, amount=D("0.001"), user=self.clerk)
        amount = D("15000.79")
        payout = cases.record_payout(case, amount=amount, user=self.clerk)
        exp = payout.expense
        entries = JournalEntry.objects.filter(source_type="expense", source_id=exp.pk)
        self.assertFalse(entries.exists())
        with self.assertRaises(ValidationError):
            cases.record_payout(case, amount=D("5000"), user=self.clerk)
        exp.status = Expense.Status.APPROVED
        exp.approved_by = self.treasurer
        exp.save()
        case.refresh_from_db()
        self.assertEqual(case.paid_total, amount)
        for rebuild in (False, True):
            if rebuild:
                posting.rebuild()
            self.assertCountEqual(entries.get().lines.values_list("account__system_key", "debit", "credit"),
                                  [("EXP_BENEVOLENCE", amount, 0), ("CASH", 0, amount)])
        exp.status = Expense.Status.REJECTED
        exp.save()
        case.refresh_from_db()
        self.assertFalse(entries.exists())
        self.assertEqual(case.available_to_voucher, D("20000"))
        self.assertEqual(case.paid_total, 0)
