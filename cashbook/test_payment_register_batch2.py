"""Payments review, second batch (items 16–31): links in from payables,
transfers, suppliers, members, the debit queue, reconciliation and the
dashboard; report permissions; value date; reject/expire; draft editing;
status tabs, totals and ageing; bulk approve and clear."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, PaymentEvent, PaymentInstrument
from cashbook.test_payment_lifecycle import _expense, _user
from cashbook.test_payment_register_controls import _inst
from core.models import SiteConfig
from core.roles import TREASURER
from departments.models import Department


class Batch2Tests(TestCase):
    def setUp(self):
        self.tr = _user("b2_tr", TREASURER)
        self.tr2 = _user("b2_tr2", TREASURER)
        self.client.force_login(self.tr)
        self.dept = Department.objects.create(name="Works", fund_type="LOCAL")
        self.url = reverse("payment_register")

    def _msgs(self, r):
        return " ".join(str(m) for m in r.context["messages"])

    # ---- 29, 30: tabs, totals, ageing ----
    def test_tabs_counts_totals_and_stale_flag(self):
        _inst(_expense(self.dept, self.tr), amount=Decimal("100"))            # draft
        _inst(_expense(self.dept, self.tr), status="APPROVED", amount=Decimal("200"))
        old = dt.date.today() - dt.timedelta(days=200)
        _inst(_expense(self.dept, self.tr), status="ISSUED", amount=Decimal("300"),
              instrument_number="STALE1", date_issued=old)
        r = self.client.get(self.url)
        tabs = {t["key"]: t["n"] for t in r.context["tabs"]}
        self.assertEqual(tabs["_awaiting"], 1)
        self.assertEqual(tabs["_ready"], 1)
        self.assertEqual(tabs["_outstanding"], 1)
        self.assertEqual(r.context["list_totals"]["t"], Decimal("600"))
        self.assertContains(r, "Stale · 200d")
        r = self.client.get(self.url, {"status": "_stale"})
        self.assertEqual(r.context["list_totals"]["n"], 1)
        r = self.client.get(self.url, {"status": "_ready"})
        self.assertEqual(r.context["list_totals"]["t"], Decimal("200"))

    def test_filter_form_keeps_tab_and_edit_keeps_inactive_bank(self):
        from statements.models import BankAccount
        r = self.client.get(self.url, {"status": "_ready"})
        self.assertContains(r, '<option value="_ready" selected>')
        old = BankAccount.objects.create(name="Old Bank", active=False)
        BankAccount.objects.create(name="Main", is_default=True)
        _inst(_expense(self.dept, self.tr), bank_account=old)
        r = self.client.get(self.url)
        self.assertContains(r, 'selected>Old Bank (inactive)</option>')

    # ---- 27: expire / reject ----
    def test_expire_outstanding_and_reject_draft(self):
        p = _inst(_expense(self.dept, self.tr), status="ISSUED",
                  date_issued=dt.date.today() - dt.timedelta(days=200))
        self.client.post(self.url, {"action": "expire", "pk": p.pk,
                                    "on": dt.date.today().isoformat()})
        p.refresh_from_db()
        self.assertEqual(p.status, "EXPIRED")
        d = _inst(_expense(self.dept, self.tr))
        self.client.post(self.url, {"action": "reject", "pk": d.pk})
        d.refresh_from_db()
        self.assertEqual(d.status, "REJECTED")

    # ---- 28: edit drafts ----
    def test_edit_draft_only_and_logged(self):
        e = _expense(self.dept, self.tr, amount="5000")
        d = _inst(e, payee="Wrong", amount=Decimal("5000"))
        self.client.post(self.url, {"action": "edit", "pk": d.pk, "payee": "Right Ltd",
                                    "amount": "4500", "instrument_number": "777",
                                    "method": "EFT", "date_issued": "",
                                    "date_payment": "2026-07-09"})
        d.refresh_from_db()
        self.assertEqual((d.payee, d.amount, d.instrument_number, d.method),
                         ("Right Ltd", Decimal("4500"), "777", "EFT"))
        self.assertEqual(d.date_payment, dt.date(2026, 7, 9))
        self.assertTrue(d.events.filter(event=PaymentEvent.Event.EDIT).exists())
        # more than the expense is refused
        r = self.client.post(self.url, {"action": "edit", "pk": d.pk, "payee": "x",
                                        "amount": "9000"}, follow=True)
        d.refresh_from_db()
        self.assertEqual(d.amount, Decimal("4500"))
        self.assertIn("exceeds", self._msgs(r))
        # not once approved
        d.status = "APPROVED"; d.save()
        self.client.post(self.url, {"action": "edit", "pk": d.pk, "payee": "Late",
                                    "amount": "4500"})
        d.refresh_from_db()
        self.assertEqual(d.payee, "Right Ltd")

    # ---- 31: bulk ----
    def test_bulk_approve_skips_own_when_required(self):
        cfg = SiteConfig.get(); cfg.require_different_approver = True; cfg.save()
        mine = _inst(_expense(self.dept, self.tr), recorded_by=self.tr)
        theirs = _inst(_expense(self.dept, self.tr), recorded_by=self.tr2)
        r = self.client.post(self.url, {"action": "bulk_approve",
                                        "pks": [mine.pk, theirs.pk]}, follow=True)
        mine.refresh_from_db(); theirs.refresh_from_db()
        self.assertEqual((mine.status, theirs.status), ("DRAFT", "APPROVED"))
        self.assertIn("Skipped 1", self._msgs(r))

    def test_bulk_clear_marks_expenses_paid_and_skips_wrong_state(self):
        a = _expense(self.dept, self.tr)
        pa = _inst(a, status="ISSUED", date_issued=dt.date(2026, 7, 1))
        pb = _inst(_expense(self.dept, self.tr), status="APPROVED")
        self.client.post(self.url, {"action": "bulk_clear", "on": "2026-07-10",
                                    "pks": [pa.pk, pb.pk]})
        pa.refresh_from_db(); pb.refresh_from_db(); a.refresh_from_db()
        self.assertEqual(pa.status, "CLEARED")
        self.assertEqual(pa.date_cleared, dt.date(2026, 7, 10))
        self.assertEqual(pb.status, "APPROVED")
        self.assertEqual(a.status, Expense.Status.PAID)

    # ---- 25: value date on create ----
    def test_value_date_recorded(self):
        e = _expense(self.dept, self.tr)
        self.client.post(self.url, {"action": "add", "method": "EFT", "source_kind": "EXPENSE",
                                    "source_id": str(e.id), "amount": "5000",
                                    "date_payment": "2026-07-04"})
        self.assertEqual(PaymentInstrument.objects.get(expense=e).date_payment,
                         dt.date(2026, 7, 4))

    # ---- 16, 20: supplier / transfer prefill, vendor page ----
    def test_supplier_and_transfer_prefill(self):
        r = self.client.get(self.url, {"for_kind": "SUPPLIER", "payee": "Acme Ltd"})
        self.assertEqual(r.context["prefill_payee"], "Acme Ltd")
        from cashbook.models import FundTransfer
        other = Department.objects.create(name="Youth", fund_type="LOCAL")
        t = FundTransfer.objects.create(date=dt.date(2026, 7, 1), source=self.dept,
                                        destination=other, amount=Decimal("700"),
                                        recorded_by=self.tr)
        r = self.client.get(self.url, {"for_kind": "TRANSFER", "for_id": t.id})
        self.assertEqual(r.context["prefill_kind"], "TRANSFER")
        self.assertEqual(r.context["prefill_amount"], Decimal("700"))

    def test_vendor_page_lists_payments(self):
        from vendors.models import Vendor
        v = Vendor.objects.create(name="Acme Ltd")
        e = _expense(self.dept, self.tr, vendor=v)
        _inst(e, status="ISSUED", instrument_number="VEN1",
              date_issued=dt.date(2026, 7, 1))
        _inst(None, source_kind="SUPPLIER", payee="ACME LTD", instrument_number="VEN2",
              status="ISSUED", date_issued=dt.date(2026, 7, 2))
        r = self.client.get(reverse("vendor_detail", args=[v.pk]))
        self.assertContains(r, "VEN1")
        self.assertContains(r, "VEN2")
        self.assertContains(r, "for_kind=SUPPLIER")

    def test_member_page_lists_payments_to_them(self):
        from members.models import Member
        m = Member.objects.create(name="Jane Wanjiku")
        e = _expense(self.dept, self.tr, claimant="jane wanjiku")
        _inst(e, status="ISSUED", instrument_number="MEM1",
              date_issued=dt.date(2026, 7, 1))
        r = self.client.get(reverse("member_detail", args=[m.pk]))
        self.assertContains(r, "MEM1")

    def test_payable_payment_offers_issue_link(self):
        e = _expense(self.dept, self.tr)
        e.method = Expense.Method.BANK
        e.save()
        self.assertTrue(e.needs_payment_instrument)
        _inst(e)
        self.assertFalse(e.needs_payment_instrument)

    # ---- 18, 22, 23 ----
    def test_reconciliation_links_unpresented_to_outstanding_report(self):
        from statements.models import BankReconciliation
        _inst(_expense(self.dept, self.tr), status="ISSUED",
              date_issued=dt.date(2026, 6, 1))
        rec = BankReconciliation.objects.create(statement_date=dt.date(2026, 6, 30),
                                                bank_balance=Decimal("0"), created_by=self.tr)
        r = self.client.get(f"/reconciliations/{rec.id}/")
        self.assertContains(r, reverse("payment_outstanding") + "?as_of=2026-06-30")

    def test_dashboard_shows_payment_signals(self):
        _inst(_expense(self.dept, self.tr))
        _inst(_expense(self.dept, self.tr), status="ISSUED",
              date_issued=dt.date.today() - dt.timedelta(days=45))
        r = self.client.get(reverse("dashboard"))
        labels = [a["label"] for a in r.context["attention"]]
        self.assertIn("payment(s) awaiting approval", labels)
        self.assertIn("payment(s) outstanding over 30 days", labels)

    def test_view_payments_right_opens_reports(self):
        """Someone given only the "view payments" right (not a staff role)
        could open the register but was turned away from its reports."""
        from unittest import mock
        from core import roles
        u = User.objects.create_user("viewer", password="x")
        self.assertFalse(roles.is_staff_role(u))
        self.client.force_login(u)
        with mock.patch("core.rights.user_rights", lambda user: {"view_payments"}):
            for name in ("payment_outstanding", "payment_analysis"):
                r = self.client.get(reverse(name))
                self.assertEqual(r.status_code, 200, name)
        r = self.client.get(reverse("payment_outstanding"))
        self.assertEqual(r.status_code, 302)
