"""Recommendation #50b: an optional third person for envelope batches.

With ``require_different_approver`` the maker can't approve their own batch,
but the treasurer who approved it could still post it. The new setting
``require_separate_batch_poster`` (off by default) keeps the checker and the
poster apart too, so making, checking and posting take three people.
"""
import datetime as dt

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import SiteConfig
from core.roles import ASSISTANT, TREASURER
from departments.models import Department
from envelopes.models import EnvelopeBatch
from envelopes.services import batches as bsvc

SAB = dt.date(2026, 6, 6)   # a Saturday


class SeparatePosterTests(TestCase):
    def setUp(self):
        tg = Group.objects.get_or_create(name=TREASURER)[0]
        self.maker = User.objects.create_user("sp_mk", password="x")
        self.maker.groups.add(Group.objects.get_or_create(name=ASSISTANT)[0])
        self.checker = User.objects.create_user("sp_ck", password="x")
        self.checker.groups.add(tg)
        self.poster = User.objects.create_user("sp_po", password="x")
        self.poster.groups.add(tg)
        self.fund = Department.objects.create(name="Camp Meeting", fund_type="LOCAL")

    def _approved(self):
        batch, _ = bsvc.get_or_create_draft(self.maker, None, SAB)
        bsvc.autosave_rows(batch, [
            {"line_no": 1, "receipt_no": "SP1", "contributor_name": "Jane Doe",
             "channel": "CASH", "manual_total": "500",
             "amounts": {str(self.fund.id): "500"}}])
        self.assertFalse(bsvc.submit_batch(batch, self.maker))
        self.assertFalse(bsvc.approve_batch(batch, self.checker))
        batch.refresh_from_db()
        return batch

    def _setting(self, on):
        cfg = SiteConfig.get()
        cfg.require_separate_batch_poster = on
        cfg.save()

    def test_off_by_default(self):
        self.assertFalse(SiteConfig.get().require_separate_batch_poster)

    def test_off_the_approver_may_post(self):
        batch = self._approved()
        problems, count = bsvc.post_batch(batch, self.checker)
        self.assertEqual(problems, [])
        self.assertEqual(count, 1)

    def test_on_the_approver_is_refused_and_nothing_posts(self):
        self._setting(True)
        batch = self._approved()
        problems, count = bsvc.post_batch(batch, self.checker)
        self.assertEqual(count, 0)
        self.assertIn("You approved this batch", problems[0])
        batch.refresh_from_db()
        self.assertEqual(batch.status, EnvelopeBatch.Status.APPROVED)

    def test_on_a_third_treasurer_may_post(self):
        self._setting(True)
        batch = self._approved()
        problems, count = bsvc.post_batch(batch, self.poster)
        self.assertEqual(problems, [])
        self.assertEqual(count, 1)

    def test_detail_page_explains_instead_of_offering_post(self):
        self._setting(True)
        batch = self._approved()
        self.client.force_login(self.checker)
        r = self.client.get(reverse("envelope_batch_detail", args=[batch.pk]))
        self.assertContains(r, 'id="postBlocked"')
        self.assertNotContains(r, reverse("envelope_batch_post", args=[batch.pk]))
        self.client.force_login(self.poster)
        r = self.client.get(reverse("envelope_batch_detail", args=[batch.pk]))
        self.assertContains(r, reverse("envelope_batch_post", args=[batch.pk]))

    def test_the_post_url_enforces_it_too(self):
        self._setting(True)
        batch = self._approved()
        self.client.force_login(self.checker)
        self.client.post(reverse("envelope_batch_post", args=[batch.pk]))
        batch.refresh_from_db()
        self.assertEqual(batch.status, EnvelopeBatch.Status.APPROVED)

    def test_setting_is_on_the_approvals_tab(self):
        self.client.force_login(self.poster)
        r = self.client.get(reverse("settings"))
        self.assertContains(r, 'name="require_separate_batch_poster"')
