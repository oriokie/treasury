"""Fixes from the envelope ledger page review (/envelopes/ledger/).

Server side:
* A nameless row that carries money is flagged (NO_NAME) instead of being
  passed as an "unused spare" and deleted at submit by drop_empty_rows,
  which silently lost a keyed envelope.
* Another open batch's blank spare rows (pre-numbered, no name) no longer
  "claim" a receipt number, so an empty draft can't block a real one.
* The Excel template and "This sheet" downloads work with more than 26
  columns (they used chr(65 + i), which openpyxl rejects past "Z").

Page side (checked against the rendered template, like the other ledger
tests): comma-tolerant amount parsing, no autosave on page load, escaped
attribute values, the cell-padding override, and the pin width cap.
"""
import datetime as dt
import io
import json
from decimal import Decimal

import openpyxl
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.roles import ASSISTANT
from departments.models import Department
from envelopes.models import EnvelopeBatch, EnvelopeBatchRow
from envelopes.services import batches as bsvc

SAB = dt.date(2026, 6, 6)


def _assistant(username="lr_asst"):
    u = User.objects.create_user(username, password="x")
    u.groups.add(Group.objects.get_or_create(name=ASSISTANT)[0])
    return u


class NamelessRowWithMoneyTests(TestCase):
    def setUp(self):
        self.u = _assistant()
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")

    def test_validate_row_flags_money_without_a_name(self):
        code, detail, _ = bsvc.validate_row(
            contributor_name="", receipt_no="R1",
            amounts={str(self.tithe.id): "300"}, manual_total=Decimal("300"))
        self.assertEqual(code, bsvc.ERR_NO_NAME)
        self.assertIn("name", detail)

    def test_total_alone_without_a_name_is_flagged(self):
        code, _, _ = bsvc.validate_row(
            contributor_name="", receipt_no="R1", amounts={},
            manual_total=Decimal("300"))
        self.assertEqual(code, bsvc.ERR_NO_NAME)

    def test_blank_spare_row_is_still_clean(self):
        code, _, _ = bsvc.validate_row(
            contributor_name="", receipt_no="R9", amounts={}, manual_total=None)
        self.assertEqual(code, "")

    def test_submit_is_blocked_instead_of_dropping_the_row(self):
        batch, _ = bsvc.get_or_create_draft(self.u, None, SAB)
        bsvc.autosave_rows(batch, [
            {"receipt_no": "A1", "contributor_name": "JANE", "manual_total": "100",
             "amounts": {str(self.tithe.id): "100"}},
            {"receipt_no": "A2", "contributor_name": "", "manual_total": "300",
             "amounts": {str(self.tithe.id): "300"}},
        ])
        problems = bsvc.submit_batch(batch, self.u)
        self.assertTrue(problems)
        batch.refresh_from_db()
        self.assertEqual(batch.status, EnvelopeBatch.Status.DRAFT)
        self.assertEqual(batch.rows.count(), 2)   # nothing was deleted

    def test_autosave_reports_the_error_to_the_grid(self):
        self.client.force_login(self.u)
        r = self.client.post(reverse("envelope_batch_autosave"), json.dumps({
            "date": SAB.isoformat(), "batch_id": None,
            "rows": [{"receipt_no": "A2", "contributor_name": "",
                      "manual_total": "300",
                      "amounts": {str(self.tithe.id): "300"}}],
        }), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["errors"]["1"]["code"], bsvc.ERR_NO_NAME)


class SpareRowsDoNotClaimReceiptsTests(TestCase):
    def setUp(self):
        self.a = _assistant("lr_a")
        self.b = _assistant("lr_b")
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")

    def _row(self, rno, name, amt="100"):
        return {"receipt_no": rno, "contributor_name": name,
                "manual_total": amt if name else "",
                "amounts": {str(self.tithe.id): amt} if name else {}}

    def test_other_batchs_blank_rows_are_not_a_clash(self):
        idle, _ = bsvc.get_or_create_draft(self.a, None, SAB)
        bsvc.autosave_rows(idle, [self._row("500", ""), self._row("501", "")])
        real, _ = bsvc.get_or_create_draft(self.b, None, SAB)
        bsvc.autosave_rows(real, [self._row("500", "JANE")])
        self.assertEqual(bsvc.find_duplicate_receipts(real), {})

    def test_other_batchs_named_rows_still_clash(self):
        other, _ = bsvc.get_or_create_draft(self.a, None, SAB)
        bsvc.autosave_rows(other, [self._row("500", "PETER")])
        real, _ = bsvc.get_or_create_draft(self.b, None, SAB)
        bsvc.autosave_rows(real, [self._row("500", "JANE")])
        self.assertIn("500", bsvc.find_duplicate_receipts(real))


class WideSheetDownloadTests(TestCase):
    def setUp(self):
        self.u = _assistant("lr_wide")
        self.client.force_login(self.u)
        self.funds = [Department.objects.create(name=f"Fund {i:02d}", fund_type="LOCAL")
                      for i in range(30)]

    def test_template_with_more_than_26_columns(self):
        cols = ",".join(str(f.id) for f in self.funds)
        r = self.client.get(reverse("envelope_template") + "?cols=" + cols)
        self.assertEqual(r.status_code, 200)
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertGreater(ws.max_column, 26)

    def test_this_sheet_export_with_more_than_26_columns(self):
        r = self.client.post(reverse("envelope_ledger_export"), json.dumps({
            "sabbath": SAB.isoformat(), "cols": [str(f.id) for f in self.funds],
            "rows": [{"contributor_name": "JANE", "receipt_no": "1",
                      "amounts": {str(self.funds[-1].id): "50"}}],
        }), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertEqual(ws.cell(row=2, column=ws.max_column).value, "50")


class LedgerPageTemplateTests(TestCase):
    def setUp(self):
        self.u = _assistant("lr_page")
        self.client.force_login(self.u)
        Department.objects.create(name="Tithe", fund_type="TRUST")

    def _html(self, url=None):
        return self.client.get(url or reverse("envelope_ledger")).content.decode()

    def test_amounts_parse_with_thousands_separators(self):
        html = self._html()
        self.assertIn("function parseAmt", html)
        self.assertNotIn("parseFloat(mtotalI.value)", html)

    def test_opening_the_page_does_not_autosave(self):
        html = self._html()
        self.assertIn("if(!dirty && !force) return true;", html)
        self.assertIn("saveNow(true)", html)   # Submit still forces a save
        self.client.get(reverse("envelope_ledger"))
        self.assertFalse(EnvelopeBatch.objects.exists())

    def test_values_are_escaped_into_attributes(self):
        html = self._html()
        self.assertIn("function escAttr", html)
        self.assertIn('value="${escAttr(data.name||\'\')}"', html)

    def test_cell_padding_override_beats_shared_table_style(self):
        self.assertIn("table.xl-grid tbody td{padding:0}", self._html())

    def test_pins_are_capped_to_part_of_the_width(self):
        self.assertIn("PIN_MAX_SHARE", self._html())

    def test_draft_pill_and_url_for_resumed_batch(self):
        batch, _ = bsvc.get_or_create_draft(self.u, None, SAB)
        html = self._html(reverse("envelope_ledger_edit", args=[batch.pk]))
        self.assertIn(f"Draft #{batch.pk}", html)
        self.assertIn("function rememberBatchInUrl", html)


class FirstSaveRetryTests(TestCase):
    """A beacon sent while a page's first save is in flight has no batch id;
    it must land in the batch that page's first save created, not fork a
    duplicate. Two different pages (two sheets) must stay two batches."""

    def setUp(self):
        self.u = _assistant("lr_retry")
        self.client.force_login(self.u)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")

    def _save(self, token, name, batch_id=None, beacon=False):
        payload = {"date": SAB.isoformat(), "batch_id": batch_id,
                   "client_token": token,
                   "rows": [{"receipt_no": "1", "contributor_name": name,
                             "manual_total": "100",
                             "amounts": {str(self.tithe.id): "100"}}]}
        url = reverse("envelope_batch_autosave")
        if beacon:
            return self.client.post(url, {"payload": json.dumps(payload)}).json()
        return self.client.post(url, json.dumps(payload),
                                content_type="application/json").json()

    def test_idless_beacon_from_the_same_page_reuses_its_batch(self):
        first = self._save("page-a", "JANE")
        again = self._save("page-a", "JANE DOE", beacon=True)
        self.assertEqual(first["batch_id"], again["batch_id"])
        self.assertFalse(again["batch_created"])
        self.assertEqual(EnvelopeBatch.objects.count(), 1)
        self.assertEqual(EnvelopeBatchRow.objects.get().contributor_name, "JANE DOE")

    def test_another_page_gets_its_own_batch(self):
        a = self._save("page-a", "JANE")
        b = self._save("page-b", "PETER")
        self.assertNotEqual(a["batch_id"], b["batch_id"])
        self.assertEqual(EnvelopeBatch.objects.count(), 2)

    def test_token_of_a_submitted_batch_starts_a_new_draft(self):
        a = self._save("page-a", "JANE")
        EnvelopeBatch.objects.filter(pk=a["batch_id"]).update(
            status=EnvelopeBatch.Status.REVIEW)
        b = self._save("page-a", "JANE")
        self.assertNotEqual(a["batch_id"], b["batch_id"])


class DevelopmentGroupNumberTests(TestCase):
    """Development (building) group numbers, typed on the grid and imported
    from Excel."""

    def setUp(self):
        from departments.models import DevelopmentGroup
        self.u = _assistant("lr_grp")
        self.client.force_login(self.u)
        self.dev = Department.objects.create(
            name="Development", fund_type="LOCAL",
            category=Department.Category.DEVELOPMENT)
        self.g12 = DevelopmentGroup.objects.create(number=12, name="Bethel")

    def _autosave(self, row, batch_id=None):
        r = self.client.post(reverse("envelope_batch_autosave"), json.dumps({
            "date": SAB.isoformat(), "batch_id": batch_id, "rows": [row]}),
            content_type="application/json")
        return r.json()

    def _row(self, **kw):
        row = {"receipt_no": "77", "contributor_name": "JANE",
               "manual_total": "500", "amounts": {str(self.dev.id): "500"}}
        row.update(kw)
        return row

    def test_unknown_typed_group_is_kept_and_blocks_submit(self):
        d = self._autosave(self._row(dev_group_id=None, dev_group_number="99"))
        self.assertEqual(d["errors"]["1"]["code"], bsvc.ERR_BAD_GROUP)
        row = EnvelopeBatchRow.objects.get()
        self.assertEqual(row.dev_group_hint, "99")
        # and it comes back on reload instead of vanishing
        html = self.client.get(reverse("envelope_ledger_edit",
                                       args=[d["batch_id"]])).content.decode()
        self.assertIn('"dev_group_number": "99"', html)
        batch = EnvelopeBatch.objects.get(pk=d["batch_id"])
        self.assertTrue(bsvc.submit_batch(batch, self.u))

    def test_typed_text_is_resolved_on_the_server_too(self):
        self._autosave(self._row(dev_group_id=None, dev_group_number="G12"))
        self.assertEqual(EnvelopeBatchRow.objects.get().dev_group_id, self.g12.id)

    def test_known_group_is_clean(self):
        d = self._autosave(self._row(dev_group_id=str(self.g12.id),
                                     dev_group_number="12"))
        self.assertEqual(d["errors"], {})

    def test_hint_without_development_money_is_not_an_error(self):
        tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        d = self._autosave(self._row(dev_group_number="99",
                                     amounts={str(tithe.id): "500"}))
        self.assertEqual(d["errors"], {})

    def test_hint_text_normalises_spreadsheet_floats(self):
        self.assertEqual(bsvc.dev_group_hint_text(12.0), "12")
        self.assertEqual(bsvc.dev_group_hint_text("12.0"), "12")
        self.assertEqual(bsvc.dev_group_hint_text(" G12 "), "G12")
        self.assertEqual(bsvc.dev_group_hint_text(None), "")

    def _import(self, headers, row):
        from django.core.files.uploadedfile import SimpleUploadedFile
        wb = openpyxl.Workbook(); ws = wb.active
        ws.append(headers); ws.append(row)
        buf = io.BytesIO(); wb.save(buf)
        f = SimpleUploadedFile("g.xlsx", buf.getvalue())
        self.client.post(reverse("envelope_import"),
                         {"date": SAB.isoformat(), "file": f})
        return EnvelopeBatch.objects.filter(
            source=EnvelopeBatch.Source.IMPORT).order_by("-id").first()

    def test_import_reads_float_group_cells(self):
        batch = self._import(["Contributor Name", "Receipt No", "Development", "Group"],
                             ["JANE", "I1", 500, 12.0])
        self.assertEqual(batch.rows.get().dev_group_id, self.g12.id)

    def test_import_recognises_other_group_headings(self):
        for i, head in enumerate(["Group No.", "Building Group", "Dev Grp #",
                                  "Development Group Number"]):
            batch = self._import(["Contributor Name", "Receipt No", "Development", head],
                                 ["JANE", f"H{i}", 500, 12])
            self.assertIsNotNone(batch, head)
            self.assertEqual(batch.rows.get().dev_group_id, self.g12.id, head)

    def test_import_flags_an_unmatched_group_instead_of_dropping_it(self):
        batch = self._import(["Contributor Name", "Receipt No", "Development", "Group"],
                             ["JANE", "I2", 500, 99])
        row = batch.rows.get()
        self.assertIsNone(row.dev_group_id)
        self.assertEqual(row.dev_group_hint, "99")
        self.assertEqual(row.error, bsvc.ERR_BAD_GROUP)

    def test_group_heading_is_not_offered_as_an_unknown_fund(self):
        from envelopes import views
        self.assertTrue(views._is_group_header("Group No."))
        self.assertTrue(views._is_group_header("building group"))
        self.assertFalse(views._is_group_header("Small Groups Offering"))
        self.assertFalse(views._is_group_header("Tithe"))
