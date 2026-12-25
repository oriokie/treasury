"""Stale review requests must never re-open or rewrite a posted batch."""
from django.core.exceptions import ValidationError

from envelopes.models import EnvelopeBatch, Envelope
from envelopes.services import batches as svc
from envelopes.test_batches import _Seed, SAB
from giving.models import Transaction


class StaleBatchWorkflowTests(_Seed):
    def setUp(self):
        super().setUp()
        self.batch = EnvelopeBatch.objects.create(sabbath_date=SAB, created_by=self.assistant)
        self.rows = [{"contributor_name": "Jane", "receipt_no": "AUDIT-ENV", "manual_total": "10",
                      "amounts": {str(self.tithe.pk): "10"}}]
        svc.autosave_rows(self.batch, self.rows)

    def test_stale_autosave_cannot_rewrite_reviewed_rows(self):
        stale = EnvelopeBatch.objects.get(pk=self.batch.pk)
        self.assertFalse(svc.submit_batch(self.batch, self.assistant))
        with self.assertRaisesRegex(ValidationError, "no longer editable"):
            svc.autosave_rows(stale, [{**self.rows[0], "receipt_no": "DIFFERENT"}])
        self.assertEqual(self.batch.rows.get().receipt_no, "AUDIT-ENV")

    def test_stale_review_actions_cannot_reopen_posted_batch(self):
        self.assertFalse(svc.submit_batch(self.batch, self.assistant))
        stale = EnvelopeBatch.objects.get(pk=self.batch.pk)
        self.assertFalse(svc.approve_batch(self.batch, self.treasurer))
        self.assertEqual(svc.post_batch(self.batch, self.treasurer), ([], 1))
        self.assertTrue(svc.approve_batch(stale, self.treasurer))
        self.assertTrue(svc.return_batch(stale, self.treasurer, "stale return"))
        self.assertTrue(svc.reject_batch(stale, self.treasurer, "stale reject"))
        self.assertTrue(svc.submit_batch(stale, self.assistant))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, EnvelopeBatch.Status.POSTED)
        self.assertEqual(Envelope.objects.count(), 1)
        self.assertEqual(Transaction.objects.count(), 1)
