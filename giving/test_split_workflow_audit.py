"""Money entered through configured splits is never lost, duplicated or negative."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from departments.models import Department
from giving.models import AllocationRule, SplitComponent, SplitFund, Transaction


class SplitWorkflowAuditTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("split_audit", password="x", is_superuser=True)
        self.u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.client.force_login(self.u)
        self.sf = SplitFund.objects.create(name="Quartered offering")
        self.funds = [Department.objects.create(name=f"Fund {i}", fund_type="LOCAL")
                      for i in range(4)]
        for fund in self.funds:
            SplitComponent.objects.create(split_fund=self.sf, department=fund, percent=25)

    def test_split_never_creates_negative_or_zero_amount_legs(self):
        self.assertEqual(self.sf.split(Decimal("0.02")), [
            (self.funds[0], Decimal("0.01")), (self.funds[1], Decimal("0.01"))])
        self.assertEqual(self.sf.split(Decimal("0.01")), [(self.funds[0], Decimal("0.01"))])

    def test_split_conserves_every_cent(self):
        for cents in range(1, 101):
            amount = Decimal(cents) / 100
            parts = self.sf.split(amount)
            self.assertEqual(sum((value for _, value in parts), Decimal(0)), amount)
            self.assertTrue(all(value > 0 for _, value in parts))

    def test_empty_and_negative_component_configurations_are_refused(self):
        comp = self.sf.components.first()
        comp.percent = Decimal("-25")
        comp.save()
        another = self.sf.components.last()
        another.percent = Decimal("75")
        another.save()
        with self.assertRaisesRegex(ValidationError, "outside 0–100%"):
            self.sf.split(Decimal("100"))
        self.sf.components.all().delete()
        with self.assertRaisesRegex(ValidationError, "no component funds"):
            self.sf.split(Decimal("100"))

    def test_live_bank_ingest_preserves_tiny_gifts(self):
        from statements.services.ingest import ingest_event
        AllocationRule.objects.create(reference="quartered", split_fund=self.sf,
                                      source=AllocationRule.Source.SEED)
        first, outcome = ingest_event(date=dt.date.today(), amount=Decimal("0.02"),
                                     direction=Transaction.Direction.CREDIT,
                                     reference="quartered", phone="254700001234", name="Giver",
                                     raw_narration="quartered", core_ref="TINY-GIFT")
        self.assertEqual(outcome, "created")
        self.assertIsNotNone(first)
        amounts = list(Transaction.objects.filter(core_ref__startswith="TINY-GIFT")
                       .values_list("amount", flat=True))
        self.assertEqual(amounts, [Decimal("0.01"), Decimal("0.01")])

    def test_queue_allocates_one_cent_without_creating_siblings(self):
        txn = Transaction.objects.create(date=dt.date.today(), channel=Transaction.Channel.BANK,
            direction=Transaction.Direction.CREDIT, amount=Decimal("0.01"), core_ref="ONE-CENT",
            allocation_status=Transaction.Status.REVIEW)
        response = self.client.post(reverse("queue_claim", args=[txn.pk]), {
            "department": f"sf:{self.sf.pk}"})
        self.assertEqual(response.status_code, 302)
        txn.refresh_from_db()
        self.assertEqual(txn.allocation_status, Transaction.Status.MANUAL)
        self.assertEqual(txn.department_id, self.funds[0].pk)
        self.assertEqual(Transaction.objects.filter(core_ref__startswith="ONE-CENT").count(), 1)
