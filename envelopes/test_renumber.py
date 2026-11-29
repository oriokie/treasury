"""Bulk correction of receipt (serial) numbers on posted envelopes."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.roles import AUDITOR, TREASURER
from envelopes.models import Envelope

SAB = dt.date(2026, 11, 21)


def _user(username, role):
    u = User.objects.create_user(username, password="x")
    u.groups.add(Group.objects.get_or_create(name=role)[0])
    return u


class RenumberTests(TestCase):
    def setUp(self):
        self.tr = _user("rn_tr", TREASURER)
        self.client.force_login(self.tr)
        self.url = reverse("envelope_renumber")

    def _env(self, no, date=SAB):
        return Envelope.objects.create(
            date=date, receipt_no=no, contributor_name="SOMEONE",
            channel="CASH", total=Decimal("10"), recorded_by=self.tr)

    def _post(self, **kw):
        data = {"from": SAB.isoformat(), "mode": "replace", "where": "start"}
        data.update(kw)
        return self.client.post(self.url, data)

    def test_replace_preview_changes_nothing(self):
        a, b = self._env("20601"), self._env("20602")
        r = self._post(stage="preview", find="206", replace="266")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([(p["old"], p["new"]) for p in r.context["plan"]],
                         [("20601", "26601"), ("20602", "26602")])
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.receipt_no, b.receipt_no), ("20601", "20602"))

    def test_replace_apply_renames_whole_sabbath(self):
        a, b = self._env("20601"), self._env("20602")
        other = self._env("30001")
        r = self._post(stage="apply", find="206", replace="266")
        self.assertEqual(r.status_code, 302)
        a.refresh_from_db(); b.refresh_from_db(); other.refresh_from_db()
        self.assertEqual((a.receipt_no, b.receipt_no, other.receipt_no),
                         ("26601", "26602", "30001"))
        self.assertTrue(a.history.filter(receipt_no="26601").exists())

    def test_ticked_ids_limit_scope(self):
        a, b = self._env("20601"), self._env("20602")
        self.client.post(self.url, {
            "stage": "apply", "mode": "replace", "find": "206", "replace": "266",
            "where": "start", "ids": [a.pk], "from": SAB.isoformat()})
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.receipt_no, b.receipt_no), ("26601", "20602"))

    def test_collision_with_untouched_receipt_blocks_everything(self):
        a, b = self._env("20601"), self._env("20602")
        self._env("26602", date=SAB - dt.timedelta(days=7))
        r = self._post(stage="apply", find="206", replace="266")
        self.assertEqual(r.status_code, 200)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.receipt_no, b.receipt_no), ("20601", "20602"))
        self.assertEqual(r.context["problem_count"], 1)

    def test_paste_pairs_supports_swap_and_shift(self):
        a, b = self._env("100"), self._env("200")
        r = self._post(stage="apply", mode="map", pairs="100 200\n200,100")
        self.assertEqual(r.status_code, 302)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.receipt_no, b.receipt_no), ("200", "100"))

    def test_paste_pairs_unknown_receipt_blocks(self):
        a = self._env("100")
        r = self._post(stage="apply", mode="map", pairs="100 101\n999 998")
        self.assertEqual(r.status_code, 200)
        a.refresh_from_db()
        self.assertEqual(a.receipt_no, "100")

    def test_duplicate_new_numbers_blocked(self):
        a, b = self._env("1"), self._env("2")
        r = self._post(stage="apply", mode="map", pairs="1 9\n2 9")
        self.assertEqual(r.status_code, 200)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.receipt_no, b.receipt_no), ("1", "2"))

    def test_read_only_user_cannot_renumber(self):
        a = self._env("20601")
        self.client.force_login(_user("rn_aud", AUDITOR))
        r = self._post(stage="apply", find="206", replace="266")
        self.assertIn(r.status_code, (302, 403))
        a.refresh_from_db()
        self.assertEqual(a.receipt_no, "20601")

    def test_sabbath_page_offers_fix_serials(self):
        self._env("20601")
        r = self.client.get(reverse("envelope_sabbath_entries", args=[SAB.isoformat()]))
        self.assertContains(r, "Fix serials")
