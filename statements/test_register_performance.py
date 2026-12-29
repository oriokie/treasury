"""Regression checks for statement browsing, uploads and exception review."""
import csv
import datetime as dt
import io
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.roles import TREASURER
from giving.models import Transaction
from statements.models import BankAccount
from statements.models_register import RegisterException, StatementLine
from statements.services import register


class RegisterWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("statement-review")
        cls.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        cls.account = BankAccount.objects.create(name="Operations")
        cls.other = BankAccount.objects.create(name="School")
        cls.today = dt.date.today()

    def setUp(self):
        self.client.force_login(self.user)

    def lines(self, n):
        StatementLine.objects.bulk_create([
            StatementLine(account=self.account, date=self.today,
                          credit=Decimal("1.25"), bank_balance=Decimal("1.25") * i,
                          payer_name="Choir" if i % 2 else "Youth",
                          core_ref=f"REF-{i}", dedup_key=f"KEY-{i}")
            for i in range(1, n + 1)
        ])

    def test_date_window_survives_paging_and_search_keeps_hidden_movements(self):
        self.lines(205)
        url = reverse("bank_register")
        first = self.client.get(url)
        self.assertContains(first, f'end={self.today.isoformat()}&amp;page=2')
        self.assertEqual(len(first.context["rows"]), 100)
        self.assertEqual(first.context["closing"], Decimal("256.25"))
        query = {"account": self.account.pk, "q": "CHOIR", "page": 2}
        second = self.client.get(url, query)
        self.assertEqual(second.context["row_count"], 103)
        self.assertEqual([row["running"] for row in second.context["rows"]],
                         [Decimal("251.25"), Decimal("253.75"), Decimal("256.25")])
        self.assertEqual(second.context["summary"]["lines"], 205)
        # A core reference need not be part of the stored dedup key.
        hit = self.client.get(url, {"q": "REF-204"})
        self.assertEqual(hit.context["rows"][0]["running"], Decimal("255.00"))
        download = self.client.get(url, {**query, "export": "csv"})
        rows = list(csv.reader(io.StringIO(download.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 106)  # header, opening, 103 hits, closing
        self.assertEqual(Decimal(rows[-1][7]), Decimal("256.25"))

    def test_new_exceptions_keep_history_and_rechecks_batch_existing_decisions(self):
        self.lines(65)
        result = register.recheck(self.account)
        self.assertEqual(result["opened"], 65)
        self.assertEqual(RegisterException.history.filter(history_type="+").count(), 65)
        exc = RegisterException.objects.first()
        register.resolve(exc, user=self.user, resolution="Checked on paper", ignore=True)
        with CaptureQueriesContext(connection) as queries:
            repeat = register.recheck(self.account)
        self.assertLess(len(queries), 20)
        self.assertEqual(repeat["opened"], 0)
        self.assertEqual(repeat["open"], 64)
        Transaction.objects.bulk_create([
            Transaction(date=self.today, channel="BANK", bank_account=self.account,
                        amount=Decimal("1.25"), core_ref=f"REF-{i}")
            for i in range(1, 66)
        ])
        with CaptureQueriesContext(connection) as queries:
            matched = register.recheck(self.account)
        self.assertLess(len(queries), 20)
        self.assertEqual(matched["matched"], 65)
        self.assertEqual(matched["auto_closed"], 64)
        exc.refresh_from_db()
        self.assertEqual(exc.status, RegisterException.Status.IGNORED)
        self.assertEqual(exc.resolution, "Checked on paper")

    def test_exceptions_skip_register_diagnostics_and_page_unreferenced_entries(self):
        self.lines(2)
        register.recheck(self.account)
        register.resolve(RegisterException.objects.first(), user=self.user, resolution="Verified")
        Transaction.objects.bulk_create([
            Transaction(date=self.today, channel="BANK", amount=5, bank_account=account)
            for account in [self.account] * 51 + [self.other]
        ])
        with patch.object(register, "summary", side_effect=AssertionError("full scan")):
            response = self.client.get(reverse("bank_register_exceptions"),
                                       {"account": self.account.pk, "status": "", "unchecked": 2})
        self.assertEqual(len(response.context["rows"]), 2)
        self.assertEqual(response.context["summary"]["missing_in_ledger"], 1)
        self.assertEqual(response.context["unchecked_page"].paginator.count, 51)
        self.assertEqual(len(response.context["unverifiable"]), 1)
        self.assertEqual(response.context["unverifiable"][0].bank_account_id, self.account.pk)

    def test_upload_respects_picker_over_original_link_and_can_be_repeated(self):
        url = reverse("bank_register_import") + f"?account={self.account.pk}"
        raw = b"Date,Narration,Credit,Debit,Balance\n2026-10-01,Test,125.75,,125.75\n"
        for _ in range(2):
            response = self.client.post(url, {
                "account": self.other.pk, "file": SimpleUploadedFile("sheet.csv", raw)})
            self.assertRedirects(response, reverse("bank_register") + f"?account={self.other.pk}",
                                 fetch_redirect_response=False)
        self.assertEqual(StatementLine.objects.get().account_id, self.other.pk)

    def test_batch_form_is_separate_from_row_forms(self):
        self.lines(2)
        register.recheck(self.account)
        html = self.client.get(reverse("bank_register_exceptions")).content.decode()
        start = html.index('id="bulkForm"')
        self.assertLess(html.index("</form>", start), html.index('name="take_to_books"'))
        self.assertIn('form="bulkForm"', html)
        self.assertNotIn('class="fundWrap"', html)  # credits cannot be bank charges
