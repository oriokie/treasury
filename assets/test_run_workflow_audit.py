"""Monthly depreciation drafts and journal posting must be all-or-nothing."""
import datetime as dt
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from assets.models import DepreciationLine, DepreciationRun, FixedAsset
from assets.services import runs
from core.models import PeriodLock
from departments.models import Department
from ledger.models import Account, JournalEntry
from ledger.services import posting


class DepreciationWorkflowAuditTests(TestCase):
    def setUp(self):
        self.fund = Department.objects.create(name="Equipment", fund_type="LOCAL")
        self.asset = FixedAsset.objects.create(name="Computer", acquired_on=dt.date(2023, 1, 1),
                                                in_service_on=dt.date(2023, 1, 1),
                                                cost=Decimal("60000"), rate=Decimal("10"),
                                                method="STRAIGHT", department=self.fund)
        self.year = dt.date.today().year
        self.month = dt.date.today().month
        posting.ensure_chart()

    def test_generation_failure_keeps_existing_draft(self):
        run = runs.generate_run(self.year, self.month)
        original = list(run.lines.values_list("amount", flat=True))
        self.assertTrue(original)
        with mock.patch.object(DepreciationLine.objects, "bulk_create", side_effect=RuntimeError("failure")):
            with self.assertRaisesRegex(RuntimeError, "failure"):
                runs.generate_run(self.year, self.month)
        run.refresh_from_db()
        self.assertEqual(list(run.lines.values_list("amount", flat=True)), original)
        self.assertEqual(run.total_charge, sum(original))

    def test_cannot_generate_in_locked_month(self):
        tr = User.objects.create_user("run_audit")
        PeriodLock.objects.create(year=self.year, month=self.month, locked_by=tr)
        with self.assertRaisesRegex(ValueError, "locked"):
            runs.generate_run(self.year, self.month)
        self.assertFalse(DepreciationRun.objects.exists())

    def test_posted_run_does_not_renumber_on_stale_retry(self):
        run = runs.generate_run(self.year, self.month)
        stale = DepreciationRun.objects.get(pk=run.pk)
        runs.post_run(run)
        number = run.journal.number
        runs.post_run(stale)
        stale.refresh_from_db()
        self.assertEqual(stale.journal.number, number)
        self.assertEqual(JournalEntry.objects.filter(source_type="asset_depr").count(), 1)

    def test_posted_status_write_failure_rolls_back_journal(self):
        run = runs.generate_run(self.year, self.month)
        with mock.patch.object(DepreciationRun, "save", side_effect=RuntimeError("failure")):
            with self.assertRaisesRegex(RuntimeError, "failure"):
                runs.post_run(run)
        run.refresh_from_db()
        self.assertEqual(run.status, DepreciationRun.Status.DRAFT)
        self.assertFalse(JournalEntry.objects.filter(source_type="asset_depr").exists())

    def test_missing_ledger_account_cannot_mark_positive_run_posted(self):
        run = runs.generate_run(self.year, self.month)
        self.assertGreater(run.total_charge, Decimal(0))
        Account.objects.get(system_key="DEPRECIATION_EXPENSE").delete()
        with self.assertRaisesRegex(ValueError, "could not be posted"):
            runs.post_run(run)
        run.refresh_from_db()
        self.assertEqual(run.status, DepreciationRun.Status.DRAFT)
        self.assertIsNone(run.journal_id)
