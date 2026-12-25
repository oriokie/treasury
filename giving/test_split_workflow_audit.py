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
        # A preview may distinguish an unconfigured split (no rows) from a
        # malformed percentage configuration (error), but money posting must
        # treat both as refusals rather than silently dropping a gift.
        self.assertEqual(self.sf.split(Decimal("100")), [])
        with self.assertRaisesRegex(ValidationError, "no component funds"):
            self.sf.allocation_parts(Decimal("100"))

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

    def _unconfigured_rule(self):
        self.sf.components.all().delete()
        return AllocationRule.objects.create(reference="quartered", split_fund=self.sf,
                                             source=AllocationRule.Source.SEED)

    def test_unconfigured_split_live_bank_event_keeps_full_credit_in_review(self):
        from core.models import SiteConfig
        from statements.services.ingest import ingest_event
        self._unconfigured_rule()
        cfg = SiteConfig.get()
        cfg.require_import_confirmation = True
        cfg.save(update_fields=["require_import_confirmation"])
        event = dict(date=dt.date.today(), amount=Decimal("100.25"),
                     direction=Transaction.Direction.CREDIT, reference="quartered",
                     phone="254700001234", name="Giver", raw_narration="quartered",
                     core_ref="UNCONFIGURED-LIVE")
        row, outcome = ingest_event(**event)
        self.assertEqual(outcome, "created")
        self.assertIsNotNone(row)
        self.assertEqual(row.amount, Decimal("100.25"))
        self.assertEqual(row.allocation_status, Transaction.Status.REVIEW)
        self.assertTrue(row.confirmed)
        self.assertIsNone(row.department_id)
        self.assertEqual(ingest_event(**event), (None, "duplicate"))
        self.assertEqual(Transaction.objects.filter(core_ref__startswith="UNCONFIGURED-LIVE").count(), 1)

    def test_unconfigured_split_statement_import_keeps_full_credit_in_review(self):
        from statements.models import StatementImport
        from statements.services.importer import run_import
        self._unconfigured_rule()
        imp = StatementImport.objects.create(uploaded_by=self.u, filename="split.csv")
        raw = (b"Receipt No,Completion Time,Details,Paid In,Withdrawn,Balance\n"
               b"QFT11AA001,2026-06-06 09:14:00,UER2Q5NF2W~441211#quartered~"
               b"254790301470~MPESAC2B_400222~KEVIN OGEGA,100.25,,100.25\n")
        run_import(imp, raw, "split.csv")
        imp.refresh_from_db()
        self.assertEqual(imp.failed, 0)
        self.assertEqual(imp.queued_for_review, 1)
        self.assertEqual(imp.imported, 0)
        self.assertIn("no component funds", imp.error_detail)
        row = Transaction.objects.get(statement_import=imp)
        self.assertEqual(row.amount, Decimal("100.25"))
        self.assertIsNone(row.department_id)
        self.assertEqual(row.allocation_status, Transaction.Status.REVIEW)
        self.assertEqual(row.bank_receipt, "UER2Q5NF2W")

    def test_unconfigured_split_cannot_change_existing_review_allocation(self):
        from giving.services.allocation import reallocate_pending
        self._unconfigured_rule()
        txn = Transaction.objects.create(date=dt.date.today(), channel=Transaction.Channel.BANK,
            direction=Transaction.Direction.CREDIT, amount=Decimal("100"), core_ref="UNCONFIGURED-QUEUE",
            reference="quartered", allocation_status=Transaction.Status.REVIEW)
        response = self.client.post(reverse("queue_claim", args=[txn.pk]), {
            "department": f"sf:{self.sf.pk}"}, follow=True)
        self.assertContains(response, "no component funds")
        summary = reallocate_pending()
        self.assertEqual(summary["skipped_split"], 1)
        txn.refresh_from_db()
        self.assertEqual(txn.amount, Decimal("100"))
        self.assertIsNone(txn.department_id)
        self.assertEqual(txn.allocation_status, Transaction.Status.REVIEW)
        self.assertEqual(Transaction.objects.filter(core_ref__startswith="UNCONFIGURED-QUEUE").count(), 1)

    def test_unconfigured_split_cash_entry_refuses_before_writing_money(self):
        self._unconfigured_rule()
        response = self.client.post(reverse("cash_new"), {
            "date": dt.date.today().isoformat(), "channel": Transaction.Channel.CASH,
            "fund": f"s:{self.sf.pk}", "amount": "100", "reference": "quartered"})
        self.assertContains(response, "no component funds")
        self.assertEqual(Transaction.objects.filter(reference="quartered").count(), 0)


class ManualSplitIntegrityTests(TestCase):
    def setUp(self):
        self.a = Department.objects.create(name="Review A")
        self.b = Department.objects.create(name="Review B")
        self.credit = Transaction.objects.create(
            channel=Transaction.Channel.BANK, amount=Decimal("100.00"),
            date=dt.date(2026, 1, 2), department=None, confirmed=True,
            allocation_status=Transaction.Status.REVIEW, core_ref=None,
        )

    def test_second_writer_cannot_apply_a_stale_split(self):
        stale = Transaction.objects.get(pk=self.credit.pk)
        parts = [(self.a, "60.00", None), (self.b, "40.00", None)]
        self.credit.split_into(parts)
        try:
            stale.split_into(parts)
        except (ValueError, ValidationError):
            pass
        amounts = list(Transaction.objects.filter(
            department__in=[self.a, self.b]).values_list("amount", flat=True))
        self.assertEqual(sum(amounts), Decimal("100.00"), str(amounts))
        self.assertEqual(len(amounts), 2)

    def test_manual_splits_reject_subcent_legs(self):
        with self.assertRaises((ValueError, ValidationError)):
            self.credit.split_into([(self.a, "50.005", None), (self.b, "49.995", None)])
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.amount, Decimal("100.00"))
        self.assertFalse(self.credit.split_children.exists())

    def test_receipt_issued_since_page_load_blocks_split(self):
        Transaction.objects.filter(pk=self.credit.pk).update(manual_receipt=True)
        with self.assertRaisesRegex(ValueError, "receipted"):
            self.credit.split_into([(self.a, "60", None), (self.b, "40", None)])
        self.assertTrue(self.credit.manual_receipt)
        self.assertFalse(self.credit.split_children.exists())

    def test_manual_split_rejects_bad_amounts_without_writes(self):
        for bad in ("-1", "0", "NaN", "Infinity", "not money", "1e400"):
            with self.subTest(amount=bad), self.assertRaises(ValueError):
                self.credit.split_into([(self.a, "60", None), (self.b, "40", None),
                                        (self.b, bad, None)])
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.amount, Decimal("100.00"))
        self.assertFalse(self.credit.split_children.exists())

    def test_child_inherits_income_classification(self):
        self.credit.excluded_from_income = True
        self.credit.save(update_fields=["excluded_from_income"])
        first, second = self.credit.split_into([(self.a, "60", None), (self.b, "40", None)])
        self.assertTrue(first.excluded_from_income)
        self.assertTrue(second.excluded_from_income)
