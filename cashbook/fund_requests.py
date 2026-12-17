"""Leader expense claims and advance requests (C1, C3): the leader's screens
and the treasurer's queue. The rules live in services.fund_requests."""
import datetime as dt
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect
from django.views import View
from django.views.generic import TemplateView

from core import roles
from core.permissions import ReadAccessMixin, TreasurerRequiredMixin
from leaders.permissions import LeaderRequiredMixin, allowed_departments

from .models import Expense, FundRequest
from .services import fund_requests as svc
from .services.receipts import validate_receipt_upload

MAX_FILES = 5


class FundRequestForm(forms.Form):
    kind = forms.ChoiceField(choices=FundRequest.Kind.choices, widget=forms.RadioSelect)
    department = forms.ModelChoiceField(queryset=None, label="Fund")
    amount = forms.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    description = forms.CharField(max_length=200, label="What it is for")
    category = forms.ChoiceField(choices=[("", "Not sure")] + list(Expense.Category.choices),
                                 required=False)
    spent_on = forms.DateField(required=False, label="Date spent",
                               widget=forms.DateInput(attrs={"type": "date"}))
    needed_by = forms.DateField(required=False, label="Needed by",
                                widget=forms.DateInput(attrs={"type": "date"}))
    claimant = forms.CharField(max_length=120, required=False, label="Pay whom",
                               help_text="Leave blank to be paid yourself.")
    pay_to = forms.CharField(max_length=120, required=False, label="How to pay",
                             help_text="An M-Pesa number, or bank details.")
    phone = forms.CharField(max_length=20, required=False, label="Phone for SMS updates")

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = allowed_departments(user).order_by("name")
        self.fields["department"].empty_label = "Choose a fund"
        for name, f in self.fields.items():
            if name != "kind":
                f.widget.attrs.setdefault("class", "field")
        attrs = {"amount": {"inputmode": "decimal", "placeholder": "0.00"},
                 "description": {"placeholder": "e.g. Snacks for youth day"},
                 "claimant": {"placeholder": "You", "autocomplete": "name"},
                 "pay_to": {"placeholder": "07XX XXX XXX or bank details"},
                 "phone": {"placeholder": "07XX XXX XXX", "inputmode": "tel",
                           "autocomplete": "tel"}}
        for name, a in attrs.items():
            self.fields[name].widget.attrs.update(a)

    def clean(self):
        cd = super().clean()
        today = dt.date.today()
        if cd.get("kind") == FundRequest.Kind.CLAIM:
            if not cd.get("spent_on"):
                self.add_error("spent_on", "When was the money spent?")
            elif cd["spent_on"] > today:
                self.add_error("spent_on", "A claim is for money already spent.")
            cd["needed_by"] = None
        elif cd.get("kind") == FundRequest.Kind.ADVANCE:
            cd["spent_on"] = None
        return cd


def _files(request):
    files = request.FILES.getlist("files")[:MAX_FILES]
    for f in files:
        err = validate_receipt_upload(f)
        if err:
            return None, err
    return files, None


def _fields(cd):
    return {k: cd.get(k) or ("" if k in ("category", "pay_to", "phone") else None)
            for k in ("department", "amount", "description", "category", "spent_on",
                      "needed_by", "pay_to", "phone")}


# --- leader --------------------------------------------------------------------

class LeaderRequestListView(LeaderRequiredMixin, TemplateView):
    """The leader's own requests, and the form to raise a new one."""
    template_name = "leaders/requests.html"

    def get_context_data(self, form=None, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        last = FundRequest.objects.filter(requested_by=user).first()
        ctx["form"] = form or FundRequestForm(user=user, initial={
            "kind": self.request.GET.get("kind") or FundRequest.Kind.CLAIM,
            "department": self.request.GET.get("dept") or None,
            "phone": last.phone if last else "",
            "pay_to": last.pay_to if last else ""})
        rows = list(FundRequest.objects.filter(requested_by=user)
                    .select_related("department").prefetch_related("attachments")[:100])
        ctx["requests"] = rows
        ctx["can_request"] = allowed_departments(user).exists()
        S = FundRequest.Status
        # The four questions a leader comes here to answer, at a glance. Worked
        # out over all their requests, not just the 100 listed below.
        from django.db.models import Count, Q, Sum
        mine = FundRequest.objects.filter(requested_by=user)
        year = dt.date.today().year
        agg = mine.aggregate(
            waiting=Count("id", filter=Q(status=S.SUBMITTED)),
            waiting_amt=Sum("amount", filter=Q(status=S.SUBMITTED)),
            approved=Count("id", filter=Q(status=S.APPROVED)),
            approved_amt=Sum("amount", filter=Q(status=S.APPROVED)),
            returned=Count("id", filter=Q(status=S.RETURNED)),
            # by when it was paid, so a December request paid in January
            # counts in January's year
            paid=Count("id", filter=Q(status=S.PAID, paid_at__year=year)),
            paid_amt=Sum("amount", filter=Q(status=S.PAID, paid_at__year=year)))
        ctx["summary"] = {k: (v or 0) for k, v in agg.items()}
        ctx["summary"]["year"] = year
        ctx["returned"] = list(mine.filter(status=S.RETURNED).select_related("department"))
        return ctx

    def post(self, request):
        form = FundRequestForm(request.POST, user=request.user)
        files, err = _files(request)
        if err:
            form.is_valid()
            form.add_error(None, err)
        if err or not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        cd = form.cleaned_data
        if cd["kind"] == FundRequest.Kind.CLAIM and not files:
            form.add_error(None, "Attach the receipt for a claim (a photo is fine).")
            return self.render_to_response(self.get_context_data(form=form))
        req = svc.submit(user=request.user, kind=cd["kind"], claimant=cd.get("claimant"),
                         files=files, **_fields(cd))
        messages.success(request, f"{req.get_kind_display()} sent to the treasurer. You'll "
                                  f"be told here{' and by SMS' if req.phone else ''} when "
                                  f"it is approved, returned or paid.")
        return redirect("leader_request_detail", pk=req.pk)


class LeaderRequestDetailView(LeaderRequiredMixin, TemplateView):
    template_name = "leaders/request_detail.html"

    def _req(self):
        return get_object_or_404(FundRequest.objects.select_related("department", "decided_by"),
                                 pk=self.kwargs["pk"], requested_by=self.request.user)

    def get_context_data(self, form=None, **kwargs):
        ctx = super().get_context_data(**kwargs)
        req = self._req()
        ctx["req"] = req
        if req.editable_by_leader:
            ctx["form"] = form or FundRequestForm(user=self.request.user, initial={
                "kind": req.kind, "department": req.department_id, "amount": req.amount,
                "description": req.description, "category": req.category,
                "spent_on": req.spent_on, "needed_by": req.needed_by,
                "claimant": req.claimant, "pay_to": req.pay_to, "phone": req.phone})
        return ctx

    def post(self, request, pk):
        req = self._req()
        action = request.POST.get("action")
        try:
            if action == "cancel":
                svc.cancel(req)
                messages.success(request, "Request withdrawn.")
            elif action == "resubmit":
                form = FundRequestForm(request.POST, user=request.user)
                files, err = _files(request)
                if err or not form.is_valid():
                    if err:
                        form.add_error(None, err)
                    return self.render_to_response(self.get_context_data(form=form))
                cd = form.cleaned_data
                svc.resubmit(req, user=request.user, kind=cd["kind"],
                             claimant=(cd.get("claimant") or req.claimant), files=files,
                             **_fields(cd))
                messages.success(request, "Request updated and sent to the treasurer.")
            else:
                messages.error(request, "Unknown action.")
        except svc.RequestError as exc:
            messages.error(request, str(exc))
        return redirect("leader_request_detail", pk=req.pk)


# --- treasurer -----------------------------------------------------------------

class FundRequestListView(ReadAccessMixin, TemplateView):
    template_name = "cashbook/fund_requests.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        status = self.request.GET.get("status") or "open"
        qs = FundRequest.objects.select_related("department", "requested_by", "expense",
                                                "advance")
        if status == "open":
            qs = qs.filter(status__in=FundRequest.OPEN)
        elif status in FundRequest.Status.values:
            qs = qs.filter(status=status)
        qs = qs.order_by("created_at") if status == "open" else qs
        ctx["page"] = Paginator(qs, 50).get_page(self.request.GET.get("page"))
        ctx["status"] = status
        ctx["statuses"] = FundRequest.Status.choices
        ctx["can_act"] = roles.can_approve(self.request.user)
        return ctx


class FundRequestDetailView(ReadAccessMixin, TemplateView):
    template_name = "cashbook/fund_request_detail.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        req = get_object_or_404(FundRequest.objects.select_related(
            "department", "requested_by", "decided_by", "expense", "advance"),
            pk=self.kwargs["pk"])
        ctx["req"] = req
        user = self.request.user
        ctx["can_act"] = roles.can_approve(user)
        ctx["can_record"] = roles.can_enter_data(user)
        ctx["own"] = req.requested_by_id == user.pk
        return ctx


class FundRequestActionView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        req = get_object_or_404(FundRequest, pk=pk)
        action = request.POST.get("action")
        note = request.POST.get("note", "")
        try:
            if action == "approve":
                svc.approve(req, request.user, note)
                messages.success(request, "Approved. The leader has been told. Record "
                                          "the payment when it is made.")
            elif action == "return":
                svc.return_request(req, request.user, note)
                messages.success(request, "Returned to the leader with your note.")
            else:
                messages.error(request, "Unknown action.")
        except svc.RequestError as exc:
            messages.error(request, str(exc))
        return redirect("fund_request_detail", pk=req.pk)


def request_from_query(request, kind):
    """The open request named by ?fund_request= (or the POSTed field), if it
    is of the right kind and not yet linked."""
    raw = request.GET.get("fund_request") or request.POST.get("fund_request") or ""
    if not raw.isdigit():
        return None
    req = FundRequest.objects.filter(pk=raw, kind=kind, status__in=FundRequest.OPEN).first()
    if req and (req.expense_id or req.advance_id):
        return None
    return req


def request_to_pay(request, kind):
    """For saving a payment: the request the form names, whatever its state
    now. None only when the form names no request. A request that was paid
    or closed since the form opened is returned as it is, so the locked
    check in ``link_expense``/``link_advance`` refuses it rather than the
    payment being saved as if no request had been named."""
    raw = (request.POST.get("fund_request") or request.GET.get("fund_request") or "").strip()
    if not raw:
        return None
    req = FundRequest.objects.filter(pk=raw, kind=kind).first() if raw.isdigit() else None
    if req is None:
        raise svc.RequestError("The request this payment was for no longer exists.")
    return req

