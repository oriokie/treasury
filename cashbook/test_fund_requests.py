"""C1 + C3: leaders raise expense claims and advance requests; the treasurer
approves, returns or pays them through the normal screens; the leader is told
at each step."""
import datetime as dt
import shutil
import tempfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import Notification, SiteConfig
from core.roles import ASSISTANT, LEADER, TREASURER
from departments.models import Department, DepartmentLeadership

from .models import Expense, ExpenseAttachment, FundRequest, StaffAdvance
from .services import fund_requests as svc

TODAY = dt.date.today()
MEDIA = tempfile.mkdtemp()


def receipt(name="r.jpg"):
    return SimpleUploadedFile(name, b"\xff\xd8\xff fake jpeg", content_type="image/jpeg")


@override_settings(MEDIA_ROOT=MEDIA)
class FundRequestTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cfg = SiteConfig.get()
        cfg.require_expense_approval = True
        cfg.enforce_fund_balance = False
        cfg.sms_enabled = False
        cfg.save()
        self.tr = User.objects.create_user("fr_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.lead = User.objects.create_user("fr_ld", password="x", first_name="Ann",
                                             last_name="Leader")
        self.lead.groups.add(Group.objects.get_or_create(name=LEADER)[0])
        self.fund = Department.objects.create(
            name="Youth", slug="fr-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        self.other = Department.objects.create(
            name="Choir", slug="fr-choir", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)
        DepartmentLeadership.objects.create(user=self.lead, department=self.fund)

    def _raise(self, kind="CLAIM", dept=None, files=True, **extra):
        self.client.force_login(self.lead)
        data = {"kind": kind, "department": (dept or self.fund).pk, "amount": "1500",
                "description": "Snacks for youth day", "category": "",
                "spent_on": TODAY.isoformat() if kind == "CLAIM" else "",
                "needed_by": "", "claimant": "", "pay_to": "0712345678",
                "phone": "0712345678", **extra}
        if files:
            data["files"] = [receipt()]
        return self.client.post(reverse("leader_requests"), data)

    # --- leader --------------------------------------------------------------

    def test_leader_raises_claim_with_receipt(self):
        r = self._raise()
        req = FundRequest.objects.get()
        self.assertRedirects(r, reverse("leader_request_detail", args=[req.pk]))
        self.assertEqual(req.status, FundRequest.Status.SUBMITTED)
        self.assertEqual(req.claimant, "Ann Leader")
        self.assertEqual(req.attachments.count(), 1)
        self.assertFalse(Expense.objects.exists())  # nothing in the books yet
        self.assertTrue(Notification.objects.filter(recipient=self.tr, kind="APPROVAL").exists())

    def test_claim_needs_a_receipt_and_a_past_date(self):
        self._raise(files=False)
        self.assertFalse(FundRequest.objects.exists())
        self._raise(spent_on=(TODAY + dt.timedelta(days=3)).isoformat())
        self.assertFalse(FundRequest.objects.exists())

    def test_advance_request_needs_no_receipt(self):
        self._raise(kind="ADVANCE", files=False, needed_by=TODAY.isoformat())
        self.assertEqual(FundRequest.objects.get().kind, "ADVANCE")

    def test_leader_cannot_request_against_a_fund_they_do_not_lead(self):
        self._raise(dept=self.other)
        self.assertFalse(FundRequest.objects.exists())

    def test_leader_sees_only_own_requests(self):
        self._raise()
        req = FundRequest.objects.get()
        other = User.objects.create_user("fr_ld2", password="x")
        other.groups.add(Group.objects.get(name=LEADER))
        DepartmentLeadership.objects.create(user=other, department=self.fund)
        self.client.force_login(other)
        self.assertEqual(self.client.get(
            reverse("leader_request_detail", args=[req.pk])).status_code, 404)

    def test_withdraw_and_cannot_withdraw_after_approval(self):
        self._raise()
        req = FundRequest.objects.get()
        svc.approve(req, self.tr)
        self.client.post(reverse("leader_request_detail", args=[req.pk]), {"action": "cancel"})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.APPROVED)

    # --- treasurer -----------------------------------------------------------

    def test_return_needs_reason_and_tells_leader_then_resubmit(self):
        self._raise()
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        url = reverse("fund_request_act", args=[req.pk])
        self.client.post(url, {"action": "return", "note": ""})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.SUBMITTED)
        self.client.post(url, {"action": "return", "note": "Receipt is blurry"})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.RETURNED)
        self.assertTrue(Notification.objects.filter(
            recipient=self.lead, message__icontains="Receipt is blurry").exists())
        self.client.force_login(self.lead)
        self.client.post(reverse("leader_request_detail", args=[req.pk]), {
            "action": "resubmit", "kind": "CLAIM", "department": self.fund.pk,
            "amount": "1400", "description": "Snacks", "spent_on": TODAY.isoformat(),
            "files": [receipt("clear.jpg")]})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.SUBMITTED)
        self.assertEqual(req.amount, Decimal("1400"))
        self.assertEqual(req.attachments.count(), 2)

    def test_claim_flows_through_expense_to_paid(self):
        self._raise()
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        self.client.post(reverse("fund_request_act", args=[req.pk]), {"action": "approve"})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.APPROVED)
        r = self.client.get(reverse("expense_create") + f"?fund_request={req.pk}")
        self.assertContains(r, 'id="fundRequestBanner"')
        self.assertEqual(r.context["form"].initial["amount"], Decimal("1500"))
        self.client.post(reverse("expense_create"), {
            "fund_request": req.pk, "date": TODAY.isoformat(), "department": self.fund.pk,
            "description": "Snacks for youth day", "amount": "1500",
            "category": "STATIONERY", "expenditure_type": "RECURRENT",
            "claimant": "Ann Leader", "payee": "", "method": "MPESA", "voucher_no": "",
            "charge": ""})
        req.refresh_from_db()
        exp = req.expense
        self.assertIsNotNone(exp)
        self.assertEqual(exp.status, Expense.Status.PENDING)
        self.assertEqual(ExpenseAttachment.objects.filter(expense=exp).count(), 1)
        self.assertEqual(req.status, FundRequest.Status.APPROVED)
        exp.status = Expense.Status.PAID
        exp.save()
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.PAID)
        self.assertTrue(Notification.objects.filter(
            recipient=self.lead, message__icontains="has been paid").exists())

    def test_rejected_expense_returns_the_claim(self):
        self._raise()
        req = FundRequest.objects.get()
        exp = Expense.objects.create(date=TODAY, department=self.fund, description="x",
                                     amount=Decimal("1500"), recorded_by=self.tr)
        svc.link_expense(req, exp, self.tr)
        exp.status = Expense.Status.REJECTED
        exp.save()
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.RETURNED)
        self.assertIsNone(req.expense_id)

    def test_advance_issued_marks_request_paid(self):
        self._raise(kind="ADVANCE", files=False, needed_by=TODAY.isoformat())
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        r = self.client.get(reverse("advance_new") + f"?fund_request={req.pk}")
        self.assertContains(r, 'id="fundRequestBanner"')
        self.client.post(reverse("advance_new"), {
            "fund_request": req.pk, "staff_name": "Ann Leader", "department": self.fund.pk,
            "amount": "1500", "date_issued": TODAY.isoformat(), "method": "MPESA",
            "purpose": "Trip"})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.PAID)
        self.assertEqual(req.advance, StaffAdvance.objects.get())

    # --- review follow-ups ---------------------------------------------------

    def _expense_post(self, req):
        return self.client.post(reverse("expense_create"), {
            "fund_request": req.pk, "date": TODAY.isoformat(), "department": self.fund.pk,
            "description": "Snacks for youth day", "amount": "1500",
            "category": "STATIONERY", "expenditure_type": "RECURRENT",
            "claimant": "Ann Leader", "payee": "", "method": "MPESA", "voucher_no": "",
            "charge": ""})

    def test_turning_an_advance_into_a_claim_needs_a_receipt(self):
        self._raise(kind="ADVANCE", files=False, needed_by=TODAY.isoformat())
        req = FundRequest.objects.get()
        self.client.post(reverse("leader_request_detail", args=[req.pk]), {
            "action": "resubmit", "kind": "CLAIM", "department": self.fund.pk,
            "amount": "1500", "description": "Snacks", "spent_on": TODAY.isoformat()})
        req.refresh_from_db()
        self.assertEqual(req.kind, FundRequest.Kind.ADVANCE)

    def test_paying_a_waiting_request_needs_an_approver(self):
        self._raise()
        req = FundRequest.objects.get()
        asst = User.objects.create_user("fr_as", password="x")
        asst.groups.add(Group.objects.get_or_create(name=ASSISTANT)[0])
        self.client.force_login(asst)
        self._expense_post(req)
        req.refresh_from_db()
        self.assertIsNone(req.expense_id)
        self.assertFalse(Expense.objects.exists())

    def test_requester_cannot_pay_own_request(self):
        self.tr.groups.add(Group.objects.get(name=LEADER))
        DepartmentLeadership.objects.create(user=self.tr, department=self.other)
        self._raise()
        req = FundRequest.objects.get()
        req.requested_by = self.tr
        req.save()
        self.client.force_login(self.tr)
        self._expense_post(req)
        self.assertFalse(Expense.objects.exists())
        with self.assertRaises(svc.RequestError):
            svc.link_advance(req, StaffAdvance(pk=1), self.tr)

    def test_a_claim_paid_twice_leaves_one_expense(self):
        self._raise()
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        stale = FundRequest.objects.get(pk=req.pk)
        self._expense_post(req)
        self.assertEqual(Expense.objects.count(), 1)
        # A second treasurer working from the page loaded before the first save.
        exp2 = Expense(date=TODAY, department=self.fund, description="dup",
                       amount=Decimal("1500"), recorded_by=self.tr)
        exp2.save()
        with self.assertRaises(svc.RequestError):
            svc.link_expense(stale, exp2, self.tr)

    def test_second_payment_form_for_a_paid_claim_saves_nothing(self):
        # Two treasurers open the payment form; the first saves. The second
        # submit must be refused, not saved as an unrelated expense.
        self._raise()
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        self._expense_post(req)
        self.assertEqual(Expense.objects.count(), 1)
        self._expense_post(req)
        self.assertEqual(Expense.objects.count(), 1)

    def test_second_advance_form_for_a_paid_request_saves_nothing(self):
        self._raise(kind="ADVANCE", files=False, needed_by=TODAY.isoformat())
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        data = {"fund_request": req.pk, "staff_name": "Ann Leader",
                "department": self.fund.pk, "amount": "1500",
                "date_issued": TODAY.isoformat(), "method": "MPESA", "purpose": "Trip"}
        self.client.post(reverse("advance_new"), data)
        self.client.post(reverse("advance_new"), data)
        self.assertEqual(StaffAdvance.objects.count(), 1)

    def test_stale_resubmit_or_cancel_cannot_undo_a_payment(self):
        self._raise()
        req = FundRequest.objects.get()
        stale = FundRequest.objects.get(pk=req.pk)        # leader's page, pre-payment
        self.client.force_login(self.tr)
        self._expense_post(req)
        req.refresh_from_db()
        exp_id = req.expense_id
        self.assertIsNotNone(exp_id)
        with self.assertRaises(svc.RequestError):
            svc.resubmit(stale, user=self.lead, description="changed")
        with self.assertRaises(svc.RequestError):
            svc.cancel(stale)
        with self.assertRaises(svc.RequestError):
            svc.approve(stale, self.tr)
        req.refresh_from_db()
        self.assertEqual(req.expense_id, exp_id)
        self.assertNotEqual(req.description, "changed")

    def test_treasurer_cannot_approve_own_request(self):
        DepartmentLeadership.objects.create(user=self.tr, department=self.fund)
        req = svc.submit(user=self.tr, kind="ADVANCE", department=self.fund,
                         amount=Decimal("10"), description="x", claimant="")
        with self.assertRaises(svc.RequestError):
            svc.approve(req, self.tr)

    def test_leader_cannot_act_as_treasurer(self):
        self._raise()
        req = FundRequest.objects.get()
        self.client.post(reverse("fund_request_act", args=[req.pk]), {"action": "approve"})
        req.refresh_from_db()
        self.assertEqual(req.status, FundRequest.Status.SUBMITTED)

    def test_sms_sent_when_enabled_and_phone_given(self):
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.save()
        self._raise()
        req = FundRequest.objects.get()
        with mock.patch("core.services.sms.send_sms") as sms:
            svc.approve(req, self.tr, "ok")
        sms.assert_called_once()
        self.assertIn("approved", sms.call_args[0][1])

    def test_my_requests_page_summary_and_returned_list(self):
        self._raise()
        req = FundRequest.objects.get()
        self.client.force_login(self.tr)
        self.client.post(reverse("fund_request_act", args=[req.pk]),
                         {"action": "return", "note": "Receipt is blurry"})
        self.client.force_login(self.lead)
        r = self.client.get(reverse("leader_requests"))
        self.assertContains(r, 'id="leaderRequestSummary"')
        self.assertContains(r, 'id="leaderRequestsReturned"')
        self.assertContains(r, "Receipt is blurry")
        self.assertContains(r, reverse("leader_request_detail", args=[req.pk]))
        self.assertEqual(r.context["summary"]["returned"], 1)
        self.assertContains(r, 'class="field"')
        # the edit-and-resend page shares the form
        d = self.client.get(reverse("leader_request_detail", args=[req.pk]))
        self.assertContains(d, 'id="reqKind"')

    def test_summary_counts_all_requests_and_pays_by_payment_year(self):
        from django.utils import timezone
        S = FundRequest.Status
        rows = [FundRequest(kind="CLAIM", department=self.fund, amount=Decimal("10"),
                            description=f"r{i}", claimant="Ann", requested_by=self.lead,
                            status=S.PAID, paid_at=timezone.now()) for i in range(101)]
        FundRequest.objects.bulk_create(rows)
        old = FundRequest.objects.create(kind="CLAIM", department=self.fund, amount=Decimal("7"),
                                         description="old", claimant="Ann", requested_by=self.lead,
                                         status=S.RETURNED)
        FundRequest.objects.filter(pk=old.pk).update(created_at=timezone.now() - dt.timedelta(days=900))
        carried = FundRequest.objects.create(kind="CLAIM", department=self.fund, amount=Decimal("5"),
                                             description="dec", claimant="Ann", requested_by=self.lead,
                                             status=S.PAID, paid_at=timezone.now())
        FundRequest.objects.filter(pk=carried.pk).update(
            created_at=timezone.now() - dt.timedelta(days=400))
        self.client.force_login(self.lead)
        r = self.client.get(reverse("leader_requests"))
        self.assertEqual(r.context["summary"]["returned"], 1)
        self.assertIn(old, r.context["returned"])
        self.assertEqual(r.context["summary"]["paid"], 102)
        self.assertEqual(r.context["summary"]["paid_amt"], Decimal("1015"))

    def test_my_requests_page_empty_state(self):
        self.client.force_login(self.lead)
        r = self.client.get(reverse("leader_requests"))
        self.assertContains(r, "haven't sent any requests yet")
        self.assertNotContains(r, 'id="leaderRequestSummary"')

    def test_inbox_and_nav(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.inbox_enabled = True
        cfg.save()
        self._raise()
        self.client.force_login(self.tr)
        r = self.client.get(reverse("inbox"))
        self.assertContains(r, "Leader requests")
        self.assertContains(r, 'id="navFundRequests"')
        self.client.force_login(self.lead)
        r = self.client.get(reverse("leader_dashboard"), follow=True)
        self.assertContains(r, 'id="navLeaderRequests"')
        self.assertContains(r, 'id="leaderRequestPrompt"')
