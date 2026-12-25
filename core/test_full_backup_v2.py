"""The full backup carries the uploaded files, and the data export carries
every table.

**The full backup was the database alone.** Every figure came back on restore,
but not the documents behind them — expense receipts, payment slips, imported
statements, asset, loan and vendor papers, benevolent case attachments. The
database only stores their names, so a rebuilt server had every attachment
link broken. The download is now one .zip with the database and the files,
and restore takes that .zip back.

**The data export was a hand-kept list of sheets.** Most features added since
it was written never got one, and the Pledges sheet read a field Pledge has
never had, so it raised on its first row and a blanket `except: pass` dropped
it from every export. Every table now gets a sheet, driven by the models, and a
sheet that fails is named on the Contents sheet instead of vanishing.
"""
import io
import json
import os
import shutil
import tempfile
import zipfile
from decimal import Decimal
from unittest import mock

import openpyxl
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from core import roles
from core.services import backup as bk
from core.services import excel_tables


class _MediaMixin:
    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        os.makedirs(os.path.join(self.media, "receipts", "2026"))
        with open(os.path.join(self.media, "receipts", "2026", "r1.pdf"), "wb") as fh:
            fh.write(b"%PDF-1.4 receipt")


class FullBackupArchiveTests(_MediaMixin, TestCase):

    def _archive(self, include_files=True):
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(bk, "database_backup_bytes",
                                  return_value=("treasury-backup-x.sqlite3",
                                                b"SQLite format 3\x00" + b"0" * 5000)):
            name, data = bk.full_backup_bytes(include_files=include_files)
        return name, zipfile.ZipFile(io.BytesIO(data))

    def test_the_archive_holds_the_database_and_the_files(self):
        name, zf = self._archive()
        self.assertTrue(name.endswith(".zip"))
        names = zf.namelist()
        self.assertIn("database/treasury-backup-x.sqlite3", names)
        self.assertIn("media/receipts/2026/r1.pdf", names)
        self.assertIn("README.txt", names)

    def test_the_manifest_says_what_it_is(self):
        _, zf = self._archive()
        manifest = json.loads(zf.read("manifest.json"))
        self.assertEqual(manifest["format"], bk.FULL_BACKUP_FORMAT)
        self.assertEqual(manifest["files"]["count"], 1)
        self.assertIn("giving.Transaction", manifest["tables"])

    def test_files_can_be_left_out(self):
        _, zf = self._archive(include_files=False)
        self.assertFalse([n for n in zf.namelist() if n.startswith("media/")])

    def test_missing_media_file_does_not_publish_a_partial_backup(self):
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(bk, "database_backup_bytes",
                                  return_value=("treasury-backup-x.sqlite3", b"db")), \
                mock.patch.object(bk, "_media_files",
                                  return_value=[(os.path.join(self.media, "missing.pdf"), "missing.pdf")]):
            with self.assertRaisesMessage(RuntimeError, "could not read media/missing.pdf"):
                bk.full_backup_archive(folder=work)
            self.assertEqual(os.listdir(work), [])

    def test_the_download_is_the_archive(self):
        user = User.objects.create_user("tess-full", password="office-pass-1")
        user.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
        client = Client()
        client.force_login(user)
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(bk, "database_backup_bytes",
                                  return_value=("treasury-backup-x.sqlite3", b"db")):
            response = client.get(reverse("backup_database"))
            body = b"".join(response.streaming_content)
        self.assertEqual(response.status_code, 200)
        self.assertIn("treasury-full-backup-", response["Content-Disposition"])
        self.assertIn("media/receipts/2026/r1.pdf",
                      zipfile.ZipFile(io.BytesIO(body)).namelist())


class RestoreFromArchiveTests(_MediaMixin, TestCase):

    def _zip(self, extra=None, manifest=None):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("database/db.sqlite3", b"SQLite format 3\x00" + b"0" * 5000)
            zf.writestr("media/receipts/2026/r2.pdf", b"%PDF second")
            for name, data in (extra or {}).items():
                zf.writestr(name, data)
            zf.writestr("manifest.json", json.dumps(manifest or {
                "format": bk.FULL_BACKUP_FORMAT, "format_version": 1,
                "database": {"file": "database/db.sqlite3"}}))
        return buf.getvalue()

    def _restore(self, data):
        calls = []

        def fake(path, *args):
            with open(path, "rb") as fh:
                calls.append(fh.read(16))
            return True, "Database restored."
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(bk, "_restore_database_file", side_effect=fake):
            result = bk.database_restore(SimpleUploadedFile("b.zip", data))
        return result, calls

    def test_the_database_and_files_come_back(self):
        (ok, message), calls = self._restore(self._zip())
        self.assertTrue(ok, message)
        self.assertEqual(calls, [bk.SQLITE_MAGIC])
        self.assertTrue(os.path.exists(
            os.path.join(self.media, "receipts", "2026", "r2.pdf")))
        self.assertIn("1 uploaded file(s) restored", message)

    def test_an_archive_cannot_write_outside_media(self):
        (ok, message), _ = self._restore(
            self._zip(extra={"media/../../escaped.txt": b"x"}))
        self.assertTrue(ok)
        self.assertFalse(os.path.exists(
            os.path.join(os.path.dirname(self.media), "escaped.txt")))
        self.assertIn("could not be written", message)

    def test_files_are_not_touched_when_the_database_is_refused(self):
        def refuse(*args):
            return False, "That file is not a SQLite database."
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(bk, "_restore_database_file", side_effect=refuse):
            ok, _ = bk.database_restore(SimpleUploadedFile("b.zip", self._zip()))
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(
            os.path.join(self.media, "receipts", "2026", "r2.pdf")))

    def test_a_damaged_archive_is_refused_before_anything_changes(self):
        data = bytearray(self._zip())
        i = data.find(b"%PDF second")
        data[i] = ord("X")  # breaks that member's CRC
        existing = os.path.join(self.media, "receipts", "2026", "r1.pdf")
        (ok, message), calls = self._restore(bytes(data))
        self.assertFalse(ok)
        self.assertIn("damaged", message)
        self.assertEqual(calls, [])
        with open(existing, "rb") as fh:
            self.assertEqual(fh.read(), b"%PDF-1.4 receipt")

    def test_a_newer_archive_is_refused(self):
        (ok, message), calls = self._restore(self._zip(manifest={
            "format": bk.FULL_BACKUP_FORMAT, "format_version": 99,
            "database": {"file": "database/db.sqlite3"}}))
        self.assertFalse(ok)
        self.assertIn("newer version", message)
        self.assertEqual(calls, [])

    def test_an_archive_without_a_database_is_refused(self):
        (ok, message), _ = self._restore(self._zip(manifest={
            "format": bk.FULL_BACKUP_FORMAT, "format_version": 1,
            "database": {"file": "database/missing.sqlite3"}}))
        self.assertFalse(ok)
        self.assertIn("untouched", message)

    def test_any_other_zip_is_not_a_backup(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("xl/workbook.xml", "<x/>")
        ok, message = bk.database_restore(SimpleUploadedFile("a.xlsx", buf.getvalue()))
        self.assertFalse(ok)
        self.assertIn("not a SQLite database", message)


class DataExportHasEveryTableTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("tess-tables", password="office-pass-1")
        self.user.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
        self.client = Client()
        self.client.force_login(self.user)

    def _book(self):
        response = self.client.get(reverse("data_export"))
        self.assertEqual(response.status_code, 200)
        return openpyxl.load_workbook(io.BytesIO(response.content), read_only=True)

    def test_contents_comes_first_and_lists_every_sheet(self):
        book = self._book()
        self.assertEqual(book.sheetnames[0], "Contents")
        listed = {r[0] for r in book["Contents"].iter_rows(min_row=6, values_only=True)}
        for name in book.sheetnames[1:]:
            self.assertIn(name, listed)

    def test_no_sheet_failed(self):
        rows = list(self._book()["Contents"].iter_rows(min_row=6, values_only=True))
        failed = [r for r in rows if "could not be exported" in str(r[2])]
        self.assertEqual(failed, [])

    def test_every_model_has_a_sheet(self):
        listed = {r[2] for r in self._book()["Contents"]
                  .iter_rows(min_row=6, values_only=True)}
        for model in excel_tables.exported_models():
            app, plural = excel_tables.describe(model)
            with self.subTest(model=model._meta.label):
                self.assertIn(f"{app} · {plural}", listed)

    def test_features_added_later_are_covered(self):
        labels = {m._meta.label for m in excel_tables.exported_models()}
        for label in ("departments.BudgetLine", "loans.Loan", "vendors.Vendor",
                      "ledger.JournalLine", "statements.StatementLine",
                      "cashbook.RecurringExpense", "cashbook.FundRequest",
                      "envelopes.CountSession", "reports.ReportDefinition"):
            self.assertIn(label, labels)

    def test_secrets_are_left_out(self):
        labels = {m._meta.label for m in excel_tables.exported_models()}
        for label in ("accounts.TwoFactor", "accounts.PasswordResetCode",
                      "sessions.Session", "benevolent.PortalClaimCode"):
            self.assertNotIn(label, labels)
        from core.models import SiteConfig
        fields, _ = excel_tables.exported_fields(SiteConfig)
        names = {f.name for f in fields}
        for secret in ("sms_api_key", "llm_api_key", "telegram_bot_token",
                       "telegram_pin", "email_host_password",
                       "daraja_consumer_secret", "daraja_passkey",
                       "bank_feed_password"):
            self.assertNotIn(secret, names)
        self.assertIn("church_name", names)
        from vendors.models import Vendor
        self.assertIn("tax_pin",
                      {f.name for f in excel_tables.exported_fields(Vendor)[0]})
        user_fields = {f.name for f in excel_tables.exported_fields(User)[0]}
        self.assertNotIn("password", user_fields)
        self.assertIn("username", user_fields)

    def test_text_that_looks_like_a_formula_stays_text(self):
        from members.models import Member
        Member.objects.create(name="=HYPERLINK(\"http://x\",\"y\")")
        book = openpyxl.load_workbook(
            io.BytesIO(self.client.get(reverse("data_export")).content))
        ws = book["Members"]
        cell = next(c for row in ws.iter_rows(min_row=2) for c in row
                    if isinstance(c.value, str) and "HYPERLINK" in c.value.upper())
        self.assertEqual(cell.data_type, "s")

    def test_pledges_sheet_is_back(self):
        from departments.models import Department
        from members.models import Member
        from pledges.models import Pledge, PledgeCampaign
        fund = Department.objects.create(name="Building", slug="building-bk")
        campaign = PledgeCampaign.objects.create(name="Roof appeal", target_department=fund)
        Pledge.objects.create(campaign=campaign,
                              member=Member.objects.create(name="Asha Atieno"),
                              amount=Decimal("5000"))
        ws = self._book()["Pledges"]
        rows = list(ws.iter_rows(min_row=5, values_only=True))
        self.assertEqual(rows[0][1].lower(), "asha atieno")
        self.assertEqual(rows[0][3], 5000)
