"""Payment register controls (payments page review): no double payments, no
payments for unapproved expenses, the approval chain enforced from the
register, final states stay final, petty cash replenishment recordable,
clearing settles the expense, whole-number cheque matching, the Outstanding
report agreeing with the reconciliation, and the page's query count."""
import datetime as dt
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from cashbook.models import Expense, PaymentInstrument, PettyCashTopUp
from cashbook.services.payments import (_instrument_number_in_narration,
                                        apply_event, register_move_refusal)
from cashbook.test_payment_lifecycle import _expense, _user
from core.models import SiteConfig
from core.roles import TREASURER
from departments.models import Department


def _inst(exp=None, status="DRAFT", **kw):
    return PaymentInstrument.objects.create(
        method=kw.pop("method", "CHEQUE"), amount=kw.pop("amount", exp.amount if exp else Decimal("100")),
        source_kind=kw.pop("source_kind", "EXPENSE"), expense=exp, status=status, **kw)


class RegisterControlTests(TestCase):
    def setUp(self):
        self.tr = _user("rc_tr", TREASURER)
        self.tr2 = _user("rc_tr2", TREASURER)
        self.client.force_login(self.tr)
        self.dept = Department.objects.create(name="Works", fund_type="LOCAL")
        self.url = reverse("payment_register")

    def _add(self, **kw):
        data = {"action": "add", "method": "CHEQUE", "source_kind": "EXPENSE",
                "amount": "5000"}
        data.update(kw)
        return self.client.post(self.url, data, follow=True)

    def _msgs(self, r):
        return [str(m) for m in r.context["messages"]]

    # ---- double payment / unapproved expenses ----
    def test_second_payment_for_same_expense_refused(self):
        e = _expense(self.dept, self.tr)
        self._add(source_id=str(e.id), instrument_number="100")
        r = self._add(source_id=str(e.id), instrument_number="101")
        self.assertEqual(PaymentInstrument.objects.filter(expense=e).count(), 1)
        self.assertIn("already being paid", " ".join(self._msgs(r)))

    def test_expense_covered_by_multi_voucher_eft_refused(self):
        a = _expense(self.dept, self.tr, amount="300")
        b = _expense(self.dept, self.tr, amount="200")
        self._add(method="EFT", source_id=f"{a.id},{b.id}", amount="500")
        inst = PaymentInstrument.objects.get()
        self.assertEqual(list(inst.extra_expenses.all()), [b])
        r = self._add(source_id=str(b.id), amount="200")
        self.assertEqual(PaymentInstrument.objects.count(), 1)
        self.assertIn("already being paid", " ".join(self._msgs(r)))

    def test_cancelled_payment_does_not_block_a_new_one(self):
        e = _expense(self.dept, self.tr)
        _inst(e, status="CANCELLED")
        self._add(source_id=str(e.id))
        self.assertEqual(PaymentInstrument.objects.filter(expense=e).count(), 2)

    def test_pending_and_rejected_expenses_refused(self):
        for status in (Expense.Status.PENDING, Expense.Status.REJECTED):
            e = _expense(self.dept, self.tr, status=status)
            r = self._add(source_id=str(e.id))
            self.assertFalse(PaymentInstrument.objects.filter(expense=e).exists())
            self.assertIn("approve it before", " ".join(self._msgs(r)))

    def test_duplicate_cheque_number_refused_leading_zeros_ignored(self):
        a = _expense(self.dept, self.tr)
        b = _expense(self.dept, self.tr)
        self._add(source_id=str(a.id), instrument_number="000412")
        r = self._add(source_id=str(b.id), instrument_number="412")
        self.assertEqual(PaymentInstrument.objects.count(), 1)
        self.assertIn("already on the register", " ".join(self._msgs(r)))

    # ---- approval chain & final states ----
    def test_draft_cannot_be_issued_or_prepared_from_register(self):
        e = _expense(self.dept, self.tr)
        p = _inst(e)
        for action in ("issue", "prepare"):
            r = self.client.post(self.url, {"action": action, "pk": p.pk,
                                            "on": "2026-07-02"}, follow=True)
            p.refresh_from_db()
            self.assertEqual(p.status, "DRAFT")
            self.assertIn("Approve this payment", " ".join(self._msgs(r)))

    def test_voided_payment_cannot_be_revived(self):
        e = _expense(self.dept, self.tr)
        p = _inst(e, status="ISSUED", date_issued=dt.date(2026, 7, 1))
        apply_event(p, "VOID", self.tr)
        for verb in ("CLEAR", "ISSUE", "APPROVE"):
            with self.assertRaises(Exception):
                apply_event(p, verb, self.tr, on=dt.date(2026, 7, 5))
        p.refresh_from_db()
        self.assertEqual(p.status, "VOIDED")
        self.assertTrue(register_move_refusal(p, "CLEAR"))

    def test_self_approval_refused_when_setting_on(self):
        cfg = SiteConfig.get()
        cfg.require_different_approver = True
        cfg.save()
        e = _expense(self.dept, self.tr)
        p = _inst(e, recorded_by=self.tr)
        self.client.post(self.url, {"action": "approve", "pk": p.pk})
        p.refresh_from_db()
        self.assertEqual(p.status, "DRAFT")
        self.client.force_login(self.tr2)
        self.client.post(self.url, {"action": "approve", "pk": p.pk})
        p.refresh_from_db()
        self.assertEqual(p.status, "APPROVED")

    def test_bad_or_future_date_refused(self):
        e = _expense(self.dept, self.tr)
        p = _inst(e, status="APPROVED")
        future = (dt.date.today() + dt.timedelta(days=3)).isoformat()
        for bad in ("17/12/2026", future):
            self.client.post(self.url, {"action": "issue", "pk": p.pk, "on": bad})
            p.refresh_from_db()
            self.assertEqual(p.status, "APPROVED", bad)

    def test_only_drafts_can_be_deleted(self):
        e = _expense(self.dept, self.tr)
        issued = _inst(e, status="ISSUED", date_issued=dt.date(2026, 7, 1))
        self.client.post(self.url, {"action": "delete", "pk": issued.pk})
        self.assertTrue(PaymentInstrument.objects.filter(pk=issued.pk).exists())
        draft = _inst(_expense(self.dept, self.tr))
        self.client.post(self.url, {"action": "delete", "pk": draft.pk})
        self.assertFalse(PaymentInstrument.objects.filter(pk=draft.pk).exists())

    # ---- petty cash ----
    def test_petty_cash_replenishment_recordable_and_tops_up_on_issue(self):
        self._add(source_kind="PETTY_CASH", payee="Petty cash", amount="3000",
                  instrument_number="PC1")
        p = PaymentInstrument.objects.get(instrument_number="PC1")
        self.client.force_login(self.tr2)
        self.client.post(self.url, {"action": "approve", "pk": p.pk})
        self.client.post(self.url, {"action": "issue", "pk": p.pk,
                                    "on": dt.date.today().isoformat()})
        p.refresh_from_db()
        self.assertEqual(p.status, "ISSUED")
        self.assertEqual(PettyCashTopUp.objects.get(instrument=p).amount, Decimal("3000"))

    # ---- clearing ----
    def test_clearing_in_register_marks_expenses_paid(self):
        a = _expense(self.dept, self.tr, amount="300")
        b = _expense(self.dept, self.tr, amount="200")
        p = _inst(a, status="ISSUED", amount=Decimal("500"), method="EFT",
                  date_issued=dt.date(2026, 7, 1))
        p.extra_expenses.add(b)
        self.client.post(self.url, {"action": "clear", "pk": p.pk, "on": "2026-07-05"})
        for e in (a, b):
            e.refresh_from_db()
            self.assertEqual(e.status, Expense.Status.PAID)
            self.assertEqual(e.paid_date, dt.date(2026, 7, 5))

    def test_actions_return_to_the_same_filters(self):
        e = _expense(self.dept, self.tr)
        p = _inst(e, status="APPROVED")
        r = self.client.post(self.url, {"action": "issue", "pk": p.pk,
                                        "return_qs": "status=APPROVED&page=2&export=csv"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("status=APPROVED", r["Location"])
        self.assertIn("page=2", r["Location"])
        self.assertNotIn("export", r["Location"])
        self.assertTrue(r["Location"].startswith("/payments/"))

    # ---- page ----
    def test_register_query_count_does_not_grow_per_row(self):
        def count():
            with CaptureQueriesContext(connection) as c:
                self.client.get(self.url)
            return len(c)
        for _ in range(3):
            _inst(_expense(self.dept, self.tr), status="ISSUED",
                  date_issued=dt.date(2026, 7, 2))
        few = count()
        for _ in range(15):
            p = _inst(_expense(self.dept, self.tr), status="ISSUED",
                      date_issued=dt.date(2026, 7, 2))
            p.extra_expenses.add(_expense(self.dept, self.tr))
        self.assertLessEqual(count() - few, 3)

    def test_picker_lists_only_payable_expenses(self):
        ok = _expense(self.dept, self.tr, description="PAYABLE-OK")
        _expense(self.dept, self.tr, description="PENDING-NO", status=Expense.Status.PENDING)
        covered = _expense(self.dept, self.tr, description="COVERED-NO")
        _inst(covered)
        r = self.client.get(self.url)
        ids = [e.id for e in r.context["payable_expenses"]]
        self.assertIn(ok.id, ids)
        self.assertNotIn(covered.id, ids)
        self.assertContains(r, "PAYABLE-OK")
        self.assertNotContains(r, "PENDING-NO")

    def test_register_filters_to_one_expense(self):
        a = _expense(self.dept, self.tr)
        b = _expense(self.dept, self.tr)
        _inst(a, instrument_number="AAA1")
        _inst(b, instrument_number="BBB2")
        r = self.client.get(self.url, {"expense": a.id})
        self.assertContains(r, "AAA1")
        self.assertNotContains(r, "BBB2")

    def test_expense_page_lists_covering_payment_and_hides_issue_link(self):
        a = _expense(self.dept, self.tr, amount="300")
        b = _expense(self.dept, self.tr, amount="200")
        p = _inst(a, status="ISSUED", amount=Decimal("500"), method="EFT",
                  instrument_number="EFT77", date_issued=dt.date(2026, 7, 1))
        p.extra_expenses.add(b)
        r = self.client.get(reverse("expense_detail", args=[b.id]))
        self.assertContains(r, "EFT77")
        self.assertContains(r, "covering several vouchers")
        self.assertNotContains(r, "Issue a payment")
        self.assertContains(r, f"?expense={b.id}")


class NumberMatchTests(TestCase):
    def test_whole_number_only(self):
        self.assertFalse(_instrument_number_in_narration("12", "PAYMENT REF 1234", set()))
        self.assertFalse(_instrument_number_in_narration("12", "ACC 5512 DEBIT", set()))
        self.assertTrue(_instrument_number_in_narration("412", "CHQ NO.000412 PAID", set()))
        self.assertTrue(_instrument_number_in_narration("000412", "CHQ412", set()))
        self.assertTrue(_instrument_number_in_narration("QGT5AB12", "MPESA QGT5AB12 OK", set()))
        self.assertFalse(_instrument_number_in_narration("QGT5AB1", "MPESA QGT5AB12 OK", set()))


class OutstandingReportTests(TestCase):
    def setUp(self):
        self.tr = _user("or_tr", TREASURER)
        self.client.force_login(self.tr)
        self.dept = Department.objects.create(name="Works", fund_type="LOCAL")
        self.url = reverse("payment_outstanding")

    def test_matches_reconciliation_rule_and_export_honours_date(self):
        from cashbook.views import unpresented_cheques_total
        chq = _inst(_expense(self.dept, self.tr), status="ISSUED", instrument_number="C1",
                    date_issued=dt.date(2026, 3, 1), date_cleared=None)
        _inst(_expense(self.dept, self.tr), status="ISSUED", method="CASH",
              instrument_number="CASH1", date_issued=dt.date(2026, 3, 1))
        r = self.client.get(self.url, {"as_of": "2026-03-31"})
        self.assertEqual(r.context["total"], chq.amount)
        self.assertEqual(r.context["total"], unpresented_cheques_total(dt.date(2026, 3, 31)))
        self.assertNotContains(r, "CASH1")
        # the export links carry the date shown on screen
        self.assertContains(r, "as_of=2026-03-31&export=xlsx")
        # before the cheque was written there is nothing outstanding
        r = self.client.get(self.url, {"as_of": "2026-02-01", "export": "csv"})
        self.assertNotIn(b"C1", r.content)


class CodexFollowUpTests(TestCase):
    def setUp(self):
        self.tr = _user("cx_tr", TREASURER)
        self.client.force_login(self.tr)
        self.dept = Department.objects.create(name="Works", fund_type="LOCAL")
        self.url = reverse("payment_register")

    def test_part_payment_does_not_mark_expense_paid(self):
        e = _expense(self.dept, self.tr, amount="500")
        p = _inst(e, status="ISSUED", amount=Decimal("100"),
                  date_issued=dt.date(2026, 7, 1))
        self.client.post(self.url, {"action": "clear", "pk": p.pk, "on": "2026-07-05"})
        e.refresh_from_db()
        self.assertEqual(e.status, Expense.Status.APPROVED)

    def test_deep_linked_expense_outside_picker_window_is_offered(self):
        from cashbook import views
        old = _expense(self.dept, self.tr, description="OLD-VOUCHER",
                       date=dt.date(2020, 1, 1))
        orig = views.payable_expenses_for_register
        try:
            # simulate a full window that excludes the old voucher
            views.payable_expenses_for_register = (
                lambda limit=300, only_id=None:
                orig(limit=None, only_id=only_id) if only_id else Expense.objects.none())
            r = self.client.get(self.url, {"for_kind": "EXPENSE", "for_id": old.id})
        finally:
            views.payable_expenses_for_register = orig
        self.assertContains(r, "OLD-VOUCHER")


class ImportAndBankAccountTests(TestCase):
    def setUp(self):
        self.tr = _user("ib_tr", TREASURER)
        self.client.force_login(self.tr)
        self.dept = Department.objects.create(name="Works", fund_type="LOCAL")
        self.url = reverse("payment_register")

    def _cheque_exp(self, voucher, status=Expense.Status.PAID, **kw):
        e = _expense(self.dept, self.tr, status=status, voucher_no=voucher, **kw)
        if status == Expense.Status.PAID:
            e.paid_date = dt.date(2026, 7, 3)
            e.save()
        return e

    def test_preview_skips_bank_matched_and_covered_and_defaults_status(self):
        from giving.models import Transaction
        paid = self._cheque_exp("000501")
        approved = self._cheque_exp("000502", status=Expense.Status.APPROVED)
        covered = self._cheque_exp("000503")
        _inst(covered, status="ISSUED", instrument_number="X9",
              date_issued=dt.date(2026, 7, 1))
        matched = self._cheque_exp("000504")
        matched.bank_transaction = Transaction.objects.create(
            date=dt.date(2026, 7, 4), amount=matched.amount, direction="DEBIT",
            channel="BANK")
        matched.save()
        rows = {r["number"]: r for r in
                self.client.get(self.url, {"import": "1"}).context["import_rows"]}
        self.assertEqual(set(rows), {"000501", "000502"})
        self.assertEqual(rows["000501"]["cleared"], dt.date(2026, 7, 3))
        self.assertIsNone(rows["000502"]["cleared"])

    def test_import_only_ticked_rows_with_history_and_chosen_status(self):
        a = self._cheque_exp("000601")
        b = self._cheque_exp("000602")
        self.client.post(self.url, {"action": "sync", "pick": f"e{a.pk}",
                                    f"num_e{a.pk}": "601", f"st_e{a.pk}": "CLEARED",
                                    f"on_e{a.pk}": "2026-07-03"})
        inst = PaymentInstrument.objects.get(expense=a)
        self.assertEqual(inst.instrument_number, "601")
        self.assertEqual(inst.status, "CLEARED")
        self.assertEqual(inst.date_cleared, dt.date(2026, 7, 3))
        self.assertIn("Imported from records", inst.events.first().comment)
        self.assertFalse(PaymentInstrument.objects.filter(expense=b).exists())

    def test_payments_default_to_the_default_bank_account(self):
        from statements.models import BankAccount
        acct = BankAccount.objects.create(name="Main", is_default=True)
        BankAccount.objects.create(name="Dev")
        p = _inst(_expense(self.dept, self.tr))
        self.assertEqual(p.bank_account, acct)
        cash = _inst(_expense(self.dept, self.tr), method="CASH")
        self.assertIsNone(cash.bank_account)
