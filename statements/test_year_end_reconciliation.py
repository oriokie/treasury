"""A closed December worksheet must still tell December's story in January."""
import csv
import datetime as dt
import io
import json
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, PaymentInstrument
from core.models import PeriodLock, SiteConfig
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction
from statements.models import (BankAccount, BankEvent, BankReconciliation,
                               ReconciliationMatch, StatementImport)
from statements.models_register import RegisterException, StatementLine
from statements.services import exceptions_intake, reconcile, register
from statements.services.importer import latest_cleared_balance, run_import
from statements.views import _sync_managed_recon_items, start_reconciliation

DEC = dt.date(2026, 12, 31)
JAN = dt.date(2027, 1, 2)


class YearEndBankTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("closing_officer", password="x", is_superuser=True)
        self.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(self.user)
        self.account = BankAccount.objects.create(name="Current", is_default=True)
        self.fund = Department.objects.create(name="General", fund_type="LOCAL")
        self.gift = Transaction.objects.create(
            date=DEC, direction="CREDIT", bank_account=self.account, channel="BANK",
            amount=D("1500.25"), confirmed=True, allocation_status="AUTO",
            department=self.fund, core_ref="BANK123")

    def lock(self):
        return PeriodLock.objects.create(year=2026, month=12, locked_by=self.user)

    def start(self, bank="1500.25"):
        rec = start_reconciliation(statement_date=DEC, bank_balance=D(bank), user=self.user)
        self.url = reverse("reconciliation_detail", args=[rec.pk])
        return rec

    def test_real_january_movements_do_not_change_december(self):
        instrument = PaymentInstrument.objects.create(
            method="CHEQUE", instrument_number="00177", payee="Supplier",
            amount=D("425.05"), date_issued=DEC, status="OUTSTANDING", recorded_by=self.user)
        rec = self.start("1925.30")
        self.assertTrue(rec.is_reconciled)
        before = self.client.get(self.url, {"export": "csv"}).content
        instrument.status = "CLEARED"
        instrument.date_cleared = JAN
        instrument.save()
        Transaction.objects.create(
            date=JAN, direction="CREDIT", bank_account=self.account, channel="BANK",
            amount=D("250.75"), confirmed=True, allocation_status="AUTO",
            department=self.fund)
        self.assertEqual(self.client.get(self.url, {"export": "csv"}).content, before)
        self.assertTrue(self.start("1925.30").is_reconciled)
        january = start_reconciliation(statement_date=JAN, bank_balance=D("1751.00"),
                                       user=self.user)
        self.assertTrue(january.is_reconciled)
        self.assertEqual(january.book_balance, D("1751.00"))
        self.assertFalse(january.items.exists())

    def test_locked_view_and_exports_never_recalculate_or_rewrite_saved_lines(self):
        pending = Transaction.objects.create(
            date=DEC, channel="BANK", direction="CREDIT", amount=D("432.17"),
            confirmed=True, allocation_status="REVIEW")
        rec = self.start("1932.42")
        self.assertTrue(rec.is_reconciled)
        saved = self.client.get(self.url, {"export": "csv"}).content
        self.lock()
        # Simulate a legacy integration correcting the allocation after close.
        Transaction.objects.filter(pk=pending.pk).update(department=self.fund,
                                                         allocation_status="MANUAL")
        _sync_managed_recon_items(rec)
        rec.refresh_from_db()
        self.assertEqual(rec.book_balance, D("1500.25"))
        self.assertEqual(rec.items.get().amount, D("432.17"))
        with patch("statements.views._ledger_bank_balance", side_effect=AssertionError):
            page = self.client.get(self.url)
            self.assertContains(page, "Period locked")
            self.assertNotContains(page, 'value="set_book"')
            self.assertEqual(self.client.get(self.url, {"export": "csv"}).content, saved)
            self.assertEqual(self.client.get(self.url, {"export": "xlsx"}).status_code, 200)
        self.assertTrue(rec.is_reconciled)

    def test_locked_reconciliation_cannot_be_replaced_edited_or_deleted(self):
        rec = self.start("1490.25")
        manual = rec.items.create(kind="OTHER", effect="ADD", amount=D("10"))
        lock = self.lock()
        for payload in ({"action": "set_book", "book_balance": "1.50"},
                        {"action": "delete_item", "item_id": manual.pk},
                        {"action": "add_item", "kind": "OTHER", "effect": "ADD", "amount": "1.50"},
                        {"action": "recompute_book"}):
            self.client.post(self.url, payload)
            rec.refresh_from_db()
            self.assertEqual(rec.book_balance, D("1500.25"))
            self.assertEqual(rec.items.get().pk, manual.pk)
        self.client.post(reverse("reconciliation_delete", args=[rec.pk]))
        self.assertTrue(BankReconciliation.objects.filter(pk=rec.pk).exists())
        listing = self.client.get(reverse("reconciliation_list"))
        self.assertContains(listing, "Locked")
        self.assertNotContains(listing, reverse("reconciliation_delete", args=[rec.pk]))
        response = self.client.post(reverse("reconciliation_new"),
                                    {"statement_date": DEC, "bank_balance": "0"})
        self.assertContains(response, "locked")
        with self.assertRaises(ValidationError):
            self.start()
        self.assertEqual(BankReconciliation.objects.count(), 1)
        lock.delete()
        self.client.post(self.url, {"action": "set_book", "book_balance": "1499.99"})
        rec.refresh_from_db()
        self.assertEqual(rec.book_balance, D("1499.99"))

    def test_auto_lock_setting_applies_to_sheets_balanced_at_creation(self):
        cfg = SiteConfig.get()
        cfg.auto_lock_on_reconciliation = True
        cfg.save()
        url = reverse("reconciliation_new")
        self.client.post(url, {"statement_date": DEC, "bank_balance": "1410"})
        self.assertFalse(PeriodLock.objects.exists())
        self.client.post(url, {"statement_date": DEC, "bank_balance": "1500.25"})
        self.assertTrue(PeriodLock.objects.filter(year=2026, month=12).exists())

    def test_export_preserves_cents_and_does_not_invent_a_zero_difference(self):
        rec = BankReconciliation.objects.create(
            statement_date=DEC, created_by=self.user, bank_balance=D("97225.30"))
        url = reverse("reconciliation_detail", args=[rec.pk])
        res = self.client.get(url, {"export": "csv"})
        rows = list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))
        self.assertEqual(rows[1][-1], "97225.30")
        self.assertEqual(rows[-2][-1], "")
        self.assertEqual(rows[-1][-1], "")

    def test_auto_link_never_changes_locked_expense_or_debit(self):
        exp = Expense.objects.create(date=DEC, department=self.fund, description="Rent",
                                     voucher_no="00456", amount=D("125.90"), status="APPROVED",
                                     category="MAINTENANCE", recorded_by=self.user)
        debit = Transaction.objects.create(
            date=JAN, channel="BANK", direction="DEBIT", amount=exp.amount,
            allocation_status="REVIEW", raw_narration="CHQ No.000456")
        stale = ReconciliationMatch.objects.create(
            expense=exp, transaction=debit, confidence=80, status="REVIEW")
        self.lock()
        self.client.post(reverse("auto_reconcile_confirm", args=[stale.pk]))
        exp.refresh_from_db()
        self.assertEqual(exp.status, "APPROVED")
        self.assertIsNone(exp.bank_transaction_id)
        stale.delete()
        self.assertEqual(reconcile.run_auto_reconcile(self.user)["auto"], 0)
        self.assertFalse(ReconciliationMatch.objects.exists())
        Expense.objects.filter(pk=exp.pk).update(date=JAN)
        Transaction.objects.filter(pk=debit.pk).update(date=DEC)
        self.assertEqual(reconcile.run_auto_reconcile(self.user)["auto"], 0)

    def test_unlink_and_purge_checks_entire_import_before_changing_any_links(self):
        for locked_part in ("other_line", "voucher", "payment"):
            with self.subTest(locked_part=locked_part):
                imp = StatementImport.objects.create(
                    uploaded_by=self.user, filename="bank.csv", status="DONE")
                debit = Transaction.objects.create(
                    date=JAN, channel="BANK", direction="DEBIT", statement_import=imp,
                    amount=D("82.25"), allocation_status="MANUAL", confirmed=True)
                if locked_part == "other_line":
                    Transaction.objects.create(
                        date=DEC, channel="BANK", direction="CREDIT", statement_import=imp,
                        amount=D("17.25"), allocation_status="MANUAL", confirmed=True)
                voucher = Expense.objects.create(
                    date=DEC if locked_part == "voucher" else JAN,
                    paid_date=DEC if locked_part == "payment" else JAN,
                    department=self.fund, description="Rent", amount=debit.amount,
                    method="BANK", status="PAID", bank_transaction=debit, recorded_by=self.user)
                lock = self.lock()
                self.client.post(reverse("statement_purge", args=[imp.pk]), {"unlink_expenses": "1"})
                lock.delete()
                voucher.refresh_from_db()
                imp.refresh_from_db()
                self.assertEqual(voucher.bank_transaction_id, debit.pk)
                self.assertEqual(imp.status, "DONE")
                self.assertTrue(Transaction.objects.filter(pk=debit.pk).exists())

    def test_purge_cannot_delete_december_envelope_linked_to_january_bank_credit(self):
        from envelopes.models import Envelope

        imp = StatementImport.objects.create(
            uploaded_by=self.user, filename="bank.csv", status="DONE")
        credit = Transaction.objects.create(
            date=JAN, channel="BANK", direction="CREDIT", statement_import=imp,
            amount=D("82.25"), allocation_status="MANUAL", confirmed=True)
        receipt = Envelope.objects.create(
            date=DEC, channel="BANK", bank_transaction=credit, recorded_by=self.user,
            receipt_no="DEC01", contributor_name="Example", total=credit.amount)
        self.lock()
        self.client.post(reverse("statement_purge", args=[imp.pk]))
        self.assertTrue(Envelope.objects.filter(pk=receipt.pk, bank_transaction=credit).exists())
        self.assertTrue(Transaction.objects.filter(pk=credit.pk).exists())

    def test_import_keeps_open_january_movements_and_reports_closed_lines(self):
        self.lock()
        data = (b"Posting Date,Narration,Debit Amount,Credit Amount,Running Balance\n"
                b"31-12-2026,MISSING DEPOSIT,0.00,10.00,1510.25\n"
                b"02-01-2027,REVERSAL OF WRONG CREDIT POSTED IN ERROR,1500.25,0.00,10.00\n"
                b"02-01-2027,ACTUAL JANUARY RECEIPT,0.00,40.55,50.55\n")
        imp = StatementImport.objects.create(uploaded_by=self.user, filename="bank.csv")
        run_import(imp, data, imp.filename)
        self.assertEqual(imp.failed, 2)
        self.assertIn("locked", imp.error_detail)
        self.assertEqual(Transaction.objects.get(statement_import=imp).amount, D("40.55"))
        self.gift.refresh_from_db()
        self.assertFalse(self.gift.is_reversed)

    def test_live_feed_cannot_reverse_a_closed_credit_or_backdate_a_new_one(self):
        cfg = SiteConfig.get()
        cfg.bank_feed_enabled = True
        cfg.bank_feed_auth_mode = SiteConfig.BankFeedAuth.TOKEN
        cfg.bank_feed_token = "test-secret"
        cfg.save()
        self.lock()
        for day, direction in ((JAN, "DEBIT"), (DEC, "CREDIT")):
            payload = {"TransactionId": "FEED_" + direction, "EventType": direction,
                       "TransactionDate": day.isoformat(), "Amount": "1500.25",
                       "Narration": "REVERSAL OF WRONG CREDIT" if day == JAN else "Late deposit"}
            for _ in range(2):
                self.client.post("/api/bank/cbs-events/", data=json.dumps(payload),
                                 content_type="application/json",
                                 HTTP_AUTHORIZATION="Bearer test-secret")
            event = BankEvent.objects.get(cbs_transaction_id=payload["TransactionId"])
            self.assertEqual(event.status, BankEvent.Status.FAILED)
            self.assertIn("locked", event.error)
        self.gift.refresh_from_db()
        self.assertFalse(self.gift.is_reversed)
        self.assertEqual(Transaction.objects.count(), 1)

    def test_closed_exception_cannot_post_a_backdated_fee(self):
        self.lock()
        exc = RegisterException.objects.create(
            account=self.account, kind=RegisterException.Kind.MISSING_IN_LEDGER,
            date=DEC, amount=D("-60.20"), detail="Bank charge")
        with self.assertRaises(ValidationError):
            exceptions_intake.take_to_books(exc, disposition=exceptions_intake.BANK_CHARGE,
                                            user=self.user, account=self.account, department=self.fund)
        self.assertFalse(Expense.objects.exists())
        exc.refresh_from_db()
        self.assertTrue(exc.is_open)

    def test_future_register_opening_never_becomes_decembers_closing(self):
        self.account.register_opening_balance = D("1840.55")
        self.account.register_opening_date = DEC
        self.account.save()
        self.assertEqual(register.running(self.account, end=DEC)["closing"], D("1840.55"))
        StatementLine.objects.create(
            account=self.account, date=JAN, dedup_key="JAN-1", credit=D("150.50"),
            bank_balance=D("1971.05"))
        self.assertEqual(register.running(self.account, end=DEC)["closing"], D("1840.55"))
        self.account.register_opening_date = JAN
        self.account.save()
        self.assertEqual(register.running(self.account, end=DEC)["closing"], D(0))

    def test_register_totals_and_exports_follow_the_window(self):
        StatementLine.objects.create(
            account=self.account, date=DEC, dedup_key="DEC-1", debit=D("15.50"),
            bank_balance=D("400.20"))
        StatementLine.objects.create(
            account=self.account, date=JAN, dedup_key="JAN-1", credit=D("155.50"),
            bank_balance=D("555.70"))
        url = reverse("bank_register")
        query = {"account": self.account.pk, "start": "2026-12-01", "end": DEC}
        page = self.client.get(url, query)
        self.assertEqual(page.context["summary"]["credits"], D(0))
        self.assertEqual(page.context["summary"]["debits"], D("15.50"))
        self.assertEqual(page.context["closing"], D("400.20"))
        rows = list(csv.reader(io.StringIO(self.client.get(
            url, {**query, "export": "csv"}).content.decode("utf-8-sig"))))
        self.assertEqual(rows[-1][7], "400.20")
        self.assertEqual(register.running(self.account, start=JAN)["opening"], D("400.20"))

    def test_live_cleared_uses_balance_day_before_limiting_and_supports_legacy_events(self):
        from django.utils import timezone
        older = BankEvent.objects.create(
            cbs_transaction_id="HIST", payload=json.dumps({"ClearedBalance": "501.33"}))
        old_time = timezone.make_aware(dt.datetime(2026, 12, 30, 17, 0))
        BankEvent.objects.filter(pk=older.pk).update(received_at=old_time)
        BankEvent.objects.create(
            cbs_transaction_id="DEC", balance_at=DEC, cleared_balance=D("952.99"))
        BankEvent.objects.create(
            cbs_transaction_id="JAN", balance_at=JAN, cleared_balance=D("1555.55"))
        self.assertEqual(latest_cleared_balance(limit=1, as_of=DEC)["balance"], D("952.99"))
        self.assertEqual(latest_cleared_balance(as_of=old_time.date())["balance"], D("501.33"))
        self.assertEqual(latest_cleared_balance(as_of=JAN)["balance"], D("1555.55"))

    def test_reversed_debit_and_one_cent_difference_cannot_match_or_clear(self):
        expense = Expense.objects.create(
            date=DEC, department=self.fund, amount=D("125.90"), description="Rent",
            voucher_no="00456", status="APPROVED", category="MAINTENANCE", recorded_by=self.user)
        debit = Transaction.objects.create(
            date=JAN, channel="BANK", direction="DEBIT", amount=expense.amount,
            allocation_status="REVIEW", raw_narration="CHQ No.000456", is_reversed=True)
        self.assertEqual(reconcile.run_auto_reconcile(self.user)["auto"], 0)
        debit.is_reversed = False
        debit.amount = D("125.89")
        debit.save()
        self.assertEqual(reconcile.run_auto_reconcile(self.user)["auto"], 0)
        expense.refresh_from_db()
        self.assertIsNone(expense.bank_transaction_id)

    def test_unusable_book_balance_never_updates_or_locks_the_sheet(self):
        rec = self.start()
        cfg = SiteConfig.get()
        cfg.auto_lock_on_reconciliation = True
        cfg.save()
        for value in ("", "not money", "999.999", "NaN", "Infinity"):
            self.client.post(self.url, {"action": "set_book", "book_balance": value})
            rec.refresh_from_db()
            self.assertEqual(rec.book_balance, D("1500.25"))
        self.assertFalse(PeriodLock.objects.exists())

    def test_admin_cannot_change_delete_or_move_a_locked_sheet(self):
        from django.contrib import admin
        from django.test import RequestFactory
        rec = self.start()
        self.lock()
        request = RequestFactory().get("/")
        request.user = self.user
        control = admin.site._registry[BankReconciliation]
        self.assertFalse(control.has_change_permission(request, rec))
        self.assertFalse(control.has_delete_permission(request, rec))
        self.assertTrue(control.has_view_permission(request, rec))
        with self.assertRaises(ValidationError):
            rec.full_clean()

    def test_january_rejection_cannot_unlink_a_locked_auto_match(self):
        exp = Expense.objects.create(
            date=DEC, department=self.fund, amount=D("975.50"), description="Repairs",
            voucher_no="00777", status="APPROVED", category="MAINTENANCE", recorded_by=self.user)
        debit = Transaction.objects.create(
            date=DEC, channel="BANK", direction="DEBIT", amount=exp.amount,
            allocation_status="REVIEW", raw_narration="CHQ No.000777")
        self.assertEqual(reconcile.run_auto_reconcile(self.user)["auto"], 1)
        match = ReconciliationMatch.objects.get(transaction=debit)
        self.lock()
        self.client.post(reverse("auto_reconcile_reject", args=[match.pk]))
        exp.refresh_from_db()
        match.refresh_from_db()
        self.assertEqual(exp.bank_transaction_id, debit.pk)
        self.assertEqual(match.status, "AUTO")

    def test_automatic_items_survive_a_temporary_calculation_failure(self):
        pending = Transaction.objects.create(
            date=DEC, channel="BANK", direction="CREDIT", amount=D("432.17"),
            confirmed=True, allocation_status="REVIEW")
        rec = self.start("1932.42")
        with self.assertLogs("treasury", level="ERROR"), patch(
                "reports.services.balances.pending_receipts_total", side_effect=ValueError):
            page = self.client.get(self.url)
            self.assertContains(page, "could not be refreshed")
            response = self.client.post(reverse("reconciliation_new"),
                                        {"statement_date": DEC, "bank_balance": "1500.25"})
            self.assertContains(response, "could not be calculated")
        self.assertEqual(BankReconciliation.objects.count(), 1)
        self.assertEqual(rec.items.get().amount, pending.amount)
        self.assertTrue(rec.is_reconciled)

    def test_auto_match_rechecks_a_reversed_debit_before_confirming(self):
        exp = Expense.objects.create(
            date=DEC, department=self.fund, amount=D("913.34"), description="Utilities",
            status="APPROVED", category="UTILITIES", recorded_by=self.user)
        debit = Transaction.objects.create(
            date=DEC, channel="BANK", direction="DEBIT", amount=exp.amount,
            allocation_status="REVIEW")
        self.assertEqual(reconcile.run_auto_reconcile(self.user)["review"], 1)
        match = ReconciliationMatch.objects.get(transaction=debit)
        Transaction.objects.filter(pk=debit.pk).update(is_reversed=True)
        self.client.post(reverse("auto_reconcile_confirm", args=[match.pk]))
        exp.refresh_from_db()
        self.assertIsNone(exp.bank_transaction_id)
        self.assertEqual(exp.status, "APPROVED")

    def test_default_register_export_keeps_displayed_dates_and_account(self):
        from html.parser import HTMLParser
        from urllib.parse import parse_qs, urlsplit

        class Exports(HTMLParser):
            def __init__(self):
                super().__init__()
                self.downloads = {}

            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    query = parse_qs(urlsplit(dict(attrs).get("href", "")).query)
                    if "export" in query:
                        self.downloads[query["export"][0]] = query

        page = self.client.get(reverse("bank_register"))
        parser = Exports()
        parser.feed(page.content.decode())
        for kind in ("csv", "xlsx"):
            params = parser.downloads[kind]
            self.assertEqual(params["start"], [page.context["start"].isoformat()])
            self.assertEqual(params["end"], [page.context["end"].isoformat()])
            self.assertEqual(params["account"], [str(self.account.pk)])
