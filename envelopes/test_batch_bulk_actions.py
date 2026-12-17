"""Recommendation #50d: approve, return and post several envelope batches at
once from the review queue.

Each ticked batch must go through the same service call as its own detail page,
so every per-batch rule still holds; one failure must not stop the rest.
"""
import datetime as dt

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import SiteConfig
from core.roles import ASSISTANT, AUDITOR, TREASURER
from departments.models import Department
from envelopes.models import Envelope, EnvelopeBatch
from envelopes.services import batches as bsvc

SAB = dt.date(2026, 6, 6)   # a Saturday


class BulkBatchActionTests(TestCase):
    def setUp(self):
        self.maker = User.objects.create_user("bb_mk", password="x")
        self.maker.groups.add(Group.objects.get_or_create(name=ASSISTANT)[0])
        self.tr = User.objects.create_user("bb_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.fund = Department.objects.create(name="Camp Meeting", fund_type="LOCAL")
        self.client.force_login(self.tr)
        self._n = 0

    def _batch(self, status="REVIEW", sab=SAB):
        self._n += 1
        batch, _ = bsvc.get_or_create_draft(self.maker, None, sab)
        bsvc.autosave_rows(batch, [
            {"line_no": 1, "receipt_no": f"BB{self._n}", "contributor_name": f"Giver {self._n}",
             "channel": "CASH", "manual_total": "100",
             "amounts": {str(self.fund.id): "100"}}])
        self.assertFalse(bsvc.submit_batch(batch, self.maker))
        if status == "APPROVED":
            self.assertFalse(bsvc.approve_batch(batch, self.tr))
        batch.refresh_from_db()
        return batch

    def _bulk(self, action, batches, **extra):
        return self.client.post(reverse("envelope_batch_bulk"), {
            "action": action, "batch": [b.pk for b in batches], **extra}, follow=True)

    def _status(self, b):
        b.refresh_from_db()
        return b.status

    def test_approve_many(self):
        a = self._batch()
        b = self._batch(sab=SAB + dt.timedelta(days=7))
        self._bulk("approve", [a, b])
        self.assertEqual(self._status(a), "APPROVED")
        self.assertEqual(self._status(b), "APPROVED")

    def test_post_many(self):
        a = self._batch("APPROVED")
        b = self._batch("APPROVED", sab=SAB + dt.timedelta(days=7))
        r = self._bulk("post", [a, b])
        self.assertEqual(self._status(a), "POSTED")
        self.assertEqual(self._status(b), "POSTED")
        self.assertEqual(Envelope.objects.count(), 2)
        self.assertContains(r, "Posted 2 batches")

    def test_return_needs_a_reason(self):
        a = self._batch()
        self._bulk("return", [a])
        self.assertEqual(self._status(a), "REVIEW")
        self._bulk("return", [a], reason="Receipt 4 is missing")
        self.assertEqual(self._status(a), "RETURNED")
        a.refresh_from_db()
        self.assertEqual(a.return_reason, "Receipt 4 is missing")

    def test_wrong_status_is_skipped_and_named_others_still_go(self):
        review = self._batch()
        approved = self._batch("APPROVED", sab=SAB + dt.timedelta(days=7))
        r = self._bulk("post", [review, approved])
        self.assertEqual(self._status(approved), "POSTED")
        self.assertEqual(self._status(review), "REVIEW")
        self.assertContains(r, f"#{review.pk}:")

    def test_per_batch_rules_still_apply(self):
        cfg = SiteConfig.get()
        cfg.require_different_approver = True
        cfg.save()
        own, _ = bsvc.get_or_create_draft(self.tr, None, SAB)
        bsvc.autosave_rows(own, [
            {"line_no": 1, "receipt_no": "OWN1", "contributor_name": "Own Giver",
             "channel": "CASH", "manual_total": "50", "amounts": {str(self.fund.id): "50"}}])
        self.assertFalse(bsvc.submit_batch(own, self.tr))
        other = self._batch(sab=SAB + dt.timedelta(days=7))
        r = self._bulk("approve", [own, other])
        self.assertEqual(self._status(own), "REVIEW")
        self.assertEqual(self._status(other), "APPROVED")
        self.assertContains(r, "You created this batch")

    def test_assistant_and_auditor_cannot_bulk_act(self):
        a = self._batch()
        for role, name in ((ASSISTANT, "bb_as2"), (AUDITOR, "bb_au")):
            u = User.objects.create_user(name, password="x")
            u.groups.add(Group.objects.get_or_create(name=role)[0])
            self.client.force_login(u)
            self.client.post(reverse("envelope_batch_bulk"),
                             {"action": "approve", "batch": [a.pk]})
            self.assertEqual(self._status(a), "REVIEW")

    def test_queue_shows_checkboxes_for_treasurer_only(self):
        a = self._batch()
        r = self.client.get(reverse("envelope_batch_list"))
        self.assertContains(r, 'id="bulkForm"')
        self.assertContains(r, f'value="{a.pk}" form="bulkForm"')
        self.client.force_login(self.maker)
        r = self.client.get(reverse("envelope_batch_list"))
        self.assertNotContains(r, 'id="bulkForm"')

    def test_unknown_action_changes_nothing(self):
        a = self._batch()
        self._bulk("delete", [a])
        self.assertEqual(self._status(a), "REVIEW")
