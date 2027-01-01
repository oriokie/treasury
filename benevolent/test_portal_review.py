"""Regression checks for the parts of the workflow shared with the office."""
import csv
import datetime as dt
from decimal import Decimal
from io import BytesIO, StringIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from openpyxl import load_workbook

from cashbook.models import Expense
from departments.models import Department
from giving.models import Transaction
from members.models import Member

from .models import (BenevolentCase, BenevolentContribution, BenevolentEventType,
                     BenevolentNotification, BenevolentScheme, BenevolentSettings,
                     MemberAccount, NotificationEvent, PortalRequest, SchemeMembership)
from .services import bulk_sms, cases, notify, portal, reporting, solvency
from .test_portal_pages import PortalPageTestBase
from .test_solvency import SolvencyFixture


class PortalReviewTests(PortalPageTestBase):
    def setUp(self):
        super().setUp()
        self.office = Client()
        self.office.force_login(self.treasurer)
        self.queue = reverse("portal_admin_queue")

    def request_for(self, submit=True, **kwargs):
        return portal.create_request(self.account, kind="CORRECTION",
                                     subject="Check receipt", submit=submit, **kwargs)

    def test_an_unsent_draft_is_private_even_after_withdrawal(self):
        draft = self.request_for(False)
        live = self.request_for()
        for status in ("open", "all", "DRAFT", ""):
            self.assertNotContains(self.office.get(self.queue, {"status": status}), draft.reference)
        detail = reverse("portal_admin_review", args=[draft.pk])
        self.assertEqual(self.office.get(detail).status_code, 404)
        self.assertEqual(self.office.post(detail, {"action": "approve"}).status_code, 404)
        self.assertNotContains(self.office.get(reverse("portal_admin_review", args=[live.pk])),
                               draft.reference)
        with self.assertRaises(ValidationError):
            portal.approve_request(draft, user=self.treasurer)
        portal.withdraw_request(draft)
        self.assertNotContains(self.office.get(self.queue, {"status": "all"}), draft.reference)

    def test_closed_and_open_queue_filters_and_reference_search(self):
        req = self.request_for()
        portal.decline_request(req, user=self.treasurer, reason="Already allocated")
        self.assertNotContains(self.office.get(self.queue), req.reference)
        self.assertContains(self.office.get(self.queue, {"q": req.reference, "status": "all"}),
                            req.reference)
        self.assertNotContains(self.office.get(self.queue, {"q": "ZZZ", "status": "all"}),
                               req.reference)

    def test_stale_review_cannot_decide_a_changed_or_withdrawn_request(self):
        req = self.request_for()
        stale = PortalRequest.objects.get(pk=req.pk)
        url = reverse("portal_admin_review", args=[req.pk])
        revision = self.office.get(url).context["revision"]
        portal.request_more_information(req, user=self.treasurer, message="Can you confirm?")
        with self.assertRaises(ValidationError):
            portal.approve_request(req, user=self.treasurer)
        self.client.post(reverse("portal_request_detail", args=[req.pk]),
                         {"action": "reply", "body": "Confirmed"})
        req.refresh_from_db()
        self.assertEqual(req.status, "SUBMITTED")
        self.assertEqual(req.messages.count(), 2)
        self.office.post(url, {"action": "approve", "revision": revision})
        req.refresh_from_db()
        self.assertEqual(req.status, "SUBMITTED")
        portal.withdraw_request(req)
        with self.assertRaises(ValidationError):
            portal.approve_request(stale, user=self.treasurer)
        with self.assertRaises(ValidationError):
            portal.add_message(req, body="Late message", from_member=True)
        self.assertEqual(req.messages.count(), 2)

    def test_event_must_belong_to_selected_membership_and_errors_keep_input(self):
        fund = Department.objects.create(name="Other fund", fund_type="LOCAL")
        scheme = BenevolentScheme.objects.create(name="Other", code="OTH", fund=fund,
                                                 created_by=self.treasurer, status="ACTIVE")
        SchemeMembership.objects.create(scheme=scheme, member=self.ruth, joined_on=dt.date.today())
        event = BenevolentEventType.objects.create(scheme=scheme, name="Medical", code="MED")
        url = reverse("portal_request_new", args=["ASSISTANCE"])
        response = self.client.post(url, {"event_type": event.pk, "membership": self.membership.pk,
                                          "subject": "Keep my input", "action": "submit"})
        self.assertContains(response, "selected scheme")
        self.assertContains(response, "Keep my input")
        self.assertFalse(self.account.requests.exists())

    def test_failed_office_decision_leaves_event_and_case_unchanged(self):
        req = portal.create_request(self.account, kind="ASSISTANCE", subject="Help", submit=True)
        url = reverse("portal_admin_review", args=[req.pk])
        for amount in ["invalid", "-1", "0.001"]:
            self.office.post(url, {"action": "approve", "amount": amount,
                                   "event_type": self.bereavement.pk})
            req.refresh_from_db()
            self.assertIsNone(req.case_id)
            self.assertIsNone(req.event_type_id)
        self.office.post(url, {"action": "approve", "amount": "500",
                               "event_type": self.bereavement.pk})
        self.office.post(url, {"action": "approve", "amount": "500"})
        self.assertEqual(BenevolentCase.objects.count(), 1)
        req.refresh_from_db()
        self.assertEqual(req.case.claimed_amount, Decimal("500"))
        self.assertEqual(req.case.status, "DRAFT")

    def test_documents_are_bound_to_the_request_and_downloaded_privately(self):
        req, other = self.request_for(), self.request_for()
        url = reverse("portal_request_detail", args=[req.pk])
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            def attach(content):
                self.client.post(url, {"action": "upload", "documents":
                                 SimpleUploadedFile("scan.pdf", content, content_type="application/pdf")})
            attach(b"This is text")
            self.assertEqual(req.documents.count(), 0)
            attach(b"%PDF-1.4 example")
            doc = req.documents.get()
            self.assertEqual(self.office.get(reverse("portal_admin_review", args=[other.pk]),
                                             {"document": doc.pk}).status_code, 404)
            r = self.office.get(reverse("portal_admin_review", args=[req.pk]), {"document": doc.pk})
            self.assertIn("no-store", r["Cache-Control"])
            self.assertIn("attachment", r["Content-Disposition"])
            self.assertTrue(b"".join(r.streaming_content).startswith(b"%PDF"))
            req.refresh_from_db()
            portal.decline_request(req, user=self.treasurer, reason="Resolved")
            attach(b"%PDF-1.5")
            self.assertEqual(req.documents.count(), 1)

    def credit(self, amount, reference, membership=None, **overrides):
        values = dict(date=dt.date.today(), channel="BANK", department=self.fund, member=self.ruth,
                      amount=Decimal(amount), reference=reference, confirmed=True, direction="CREDIT")
        values.update(overrides)
        return BenevolentContribution.objects.create(
            scheme=self.scheme, transaction=Transaction.objects.create(**values),
            membership=membership, kind="DONATION" if membership is None else "DUES",
            recorded_by=self.treasurer, note="Office only")

    def test_same_receipts_in_member_list_statement_and_both_downloads(self):
        other = Member.objects.create(name="Private Beneficiary")
        membership = SchemeMembership.objects.create(member=other, scheme=self.scheme,
                                                       joined_on=dt.date.today())
        self.credit(300, "June-1", membership)
        self.credit(120, "June-2")
        self.credit(200, "July", self.membership)
        self.credit(190, "June-3", self.membership, excluded_from_income=True)
        self.credit(140, "June-4", self.membership, direction="DEBIT")
        self.credit(160, "June-5", self.membership, is_reversed=True)
        params = {"scheme": self.scheme.pk, "q": "June", "year": dt.date.today().year}
        for view in ("portal_contributions", "portal_statement"):
            r = self.client.get(reverse(view), params)
            self.assertEqual(r.context["total"], 420)
            self.assertEqual(r.context["count"], 2)
            self.assertContains(r, self.scheme.name)
            self.assertIn("no-store", r["Cache-Control"])
            self.assertNotContains(r, "Office only")
        url = reverse("portal_statement")
        for fmt in ("csv", "xlsx"):
            r = self.client.get(url, dict(params, export=fmt))
            if fmt == "xlsx":
                rows = list(load_workbook(BytesIO(r.content), data_only=True).active.values)
            else:
                rows = list(csv.reader(StringIO(r.content.decode("utf-8-sig"))))
            contents = str(rows)
            self.assertIn("June-1", contents)
            self.assertIn("June-2", contents)
            self.assertNotIn("July", contents)
            self.assertNotIn("Office only", contents)
            self.assertNotIn(other.name, contents)
        self.assertEqual(self.client.get(reverse("portal_home")).context["rows"][0]["contributed"], 620)

    def test_bad_filter_cannot_broaden_results_or_break_the_page(self):
        self.credit(100, "Donation")
        for bad in ["0", "unknown", "9" * 26]:
            for field in ["year", "scheme"]:
                response = self.client.get(reverse("portal_statement"), {field: bad})
                self.assertEqual(response.context["count"], 0)
        response = self.office.get(reverse("benevolent_contribution_list"), {"scheme": "invalid"})
        self.assertEqual(response.context["total"], 0)

    def test_receipt_correction_prefills_a_member_owned_payment(self):
        row = self.credit(99, "Receipt", self.membership)
        r = self.client.get(reverse("portal_request_new", args=["CORRECTION"]),
                            {"contribution": row.pk})
        self.assertContains(r, f"receipt #{row.pk}")

    @patch("core.services.sms.send_sms")
    def test_portal_only_preference_and_retry_never_send_sms(self, sms):
        notify.install_default_templates()
        self.account.preferred_channel = MemberAccount.Channel.NONE
        self.account.save()
        req = self.request_for()
        portal.request_more_information(req, user=self.treasurer, message="Tell us more")
        note = BenevolentNotification.objects.get(event=NotificationEvent.PORTAL_REQUEST_UPDATED)
        self.assertEqual(note.channel, "PORTAL")
        self.assertContains(self.client.get(reverse("portal_notifications")), req.reference)
        note.status, note.channel = "FAILED", "SMS"
        note.save()
        notify.retry_failed()
        note.refresh_from_db()
        self.assertEqual(note.status, "SKIPPED")
        result = bulk_sms.send_bulk_sms([(self.membership, "Active")], "Welcome", scheme=self.scheme)
        self.assertEqual(result.opted_out, 1)
        sms.assert_not_called()

    def test_disabled_alert_and_unmatched_contact_do_not_send(self):
        cfg = BenevolentSettings.get()
        self.account.notify_dues_reminders = False
        self.account.contact_phone = "254711111111"
        self.account.save()
        self.assertEqual(notify._member_delivery("ARREARS_REMINDER", self.membership, cfg), {})
        self.assertIn("PORTAL", notify._member_delivery("CASE_RECEIVED", self.membership, cfg))
        self.client.post(reverse("portal_profile"), {"contact_phone": "xyz", "preferred_channel": "NONE"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.contact_phone, "254711111111")


class CommitmentTests(SolvencyFixture):
    def test_authorisation_reserved_once_through_partial_and_full_payment(self):
        self._fund(5000)
        case = self._approved_case(5000)
        self.assertEqual(solvency.fund_position(self.scheme).available_after_committed, 0)
        self.assertTrue(solvency.can_fund_payout(self.scheme, 5000, case=case).ok)
        payout = cases.record_payout(case, amount=2000, user=self.clerk)
        pos = solvency.fund_position(self.scheme)
        self.assertEqual((pos.committed_unapproved, pos.available_after_committed), (2000, 0))
        with self.assertRaises(ValidationError):
            cases.cancel_case(case, user=self.clerk)
        with self.assertRaises(ValidationError):
            cases.close_case(case, user=self.clerk)
        with self.assertRaises(ValidationError):
            cases.record_payout(case, amount=3001, user=self.clerk)
        for amount in (2000, 3000):
            if amount == 3000:
                payout = cases.record_payout(case, amount=3000, user=self.clerk)
            expense = payout.expense
            expense.status, expense.approved_by = Expense.Status.APPROVED, self.treasurer
            expense.save()
            pos = solvency.fund_position(self.scheme)
            self.assertEqual(pos.available_after_committed, 0)
        self.assertEqual(pos.balance, 0)
        self.assertEqual(pos.approved_unpaid, 0)

    def test_approved_case_with_full_funding_passes_hard_overdraft_check(self):
        cfg = BenevolentSettings.get()
        cfg.block_overdrawn_payouts = True
        cfg.save()
        self._fund(5000)
        case = self._approved_case(5000)
        self.client.force_login(self.treasurer)
        self.client.post(reverse("benevolent_case_payout", args=[case.pk]),
                         {"amount": "5000", "date": dt.date.today(), "method": "CASH"})
        self.assertEqual(case.payouts.count(), 1)

    def test_stale_approval_cannot_raise_a_voucher_on_cancelled_case(self):
        case = self._approved_case(5000)
        stale = BenevolentCase.objects.get(pk=case.pk)
        cases.cancel_case(case, user=self.clerk)
        with self.assertRaises(ValidationError):
            cases.record_payout(stale, amount=5000, user=self.clerk)

    def test_open_cases_drilldown_excludes_cancelled_and_protects_unpaid(self):
        live = self._approved_case(4000)
        closed = self._approved_case(3000)
        cases.cancel_case(closed, user=self.clerk)
        self.client.force_login(self.treasurer)
        response = self.client.get(reverse("benevolent_case_list"), {
            "scheme": self.scheme.pk, "status": "open"})
        self.assertContains(response, live.number)
        self.assertNotContains(response, closed.number)
        with self.assertRaises(ValidationError):
            cases.close_case(live, user=self.treasurer, require_settled=True)

    def test_forecast_uses_only_six_complete_months_and_starts_next_year(self):
        end = dt.date(2026, 12, 31)
        for month in range(6, 13):
            Transaction.objects.create(date=dt.date(2026, month, 1), channel="BANK",
                                       department=self.fund, member=self.mem.member,
                                       amount=Decimal(100), confirmed=True, direction="CREDIT")
        with patch.object(reporting, "payouts_total", return_value=Decimal(300)) as payouts:
            forecast = solvency.forecast_scheme(self.scheme, months=2, as_of=end)
        payouts.assert_called_once_with(dt.date(2026, 7, 1), end, self.scheme)
        self.assertEqual(forecast.months[0].inflow, 100)
        self.assertEqual(forecast.months[0].outflow, 50)
        self.assertEqual([m.month for m in forecast.months], ["2027-01", "2027-02"])

    def test_partial_month_skipped_and_leap_day_included(self):
        window = (dt.date(2023, 9, 1), dt.date(2024, 2, 29))
        for as_of in (dt.date(2024, 3, 16), dt.date(2024, 2, 29)):
            self.assertEqual(solvency._completed_months(as_of, 6), window)

    def test_prefetch_keeps_payout_reads_constant(self):
        case = self._approved_case(5000)
        cases.record_payout(case, amount=500, user=self.clerk)
        with self.assertNumQueries(3):
            row = reporting.commitments_by_scheme([self.scheme])[self.scheme.pk]
        self.assertEqual(row, [5000, 500, 0])
