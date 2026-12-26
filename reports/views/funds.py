"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from decimal import Decimal
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import TemplateView
from core.permissions import (ReportAccessMixin, TreasurerRequiredMixin,
                              RightRequiredMixin, ReportAccessMixin)
from departments.models import Department
from giving.models import Transaction
from members.models import Member
from ..exports import csv_response
import datetime as dt
from core.models import SiteConfig
from ..exports import xlsx_response
from ._shared import PeriodMixin
from reports.legacy_redirects import report_url


class FundThankSmsView(ReportAccessMixin, TemplateView):
    """Thank contributors to a fund (and its sub-accounts) for a period by SMS.

    Lumps each member's total giving across the fund and its sub-accounts within
    the selected period; the message is a customizable template. Treasurer only
    for sending; the preview is read-access."""
    template_name = "reports/fund_thank_sms.html"

    DEFAULT_TEMPLATE = ("Dear {name}, thank you for your contribution of KES {amount} "
                        "to {fund} ({period}). May God bless you. - {church}")

    def _period(self, request):
        import datetime as dt
        def _d(name, default):
            raw = request.GET.get(name) or request.POST.get(name)
            try:
                return dt.date.fromisoformat(raw) if raw else default
            except ValueError:
                return default
        today = dt.date.today()
        start = _d("start", today.replace(day=1))
        end = _d("end", today)
        return start, end

    def _recipients(self, dept, start, end):
        """[(member, total)] for members who gave to this fund or its sub-accounts
        in the period and have a phone on file."""
        from django.db.models import Sum
        from members.models import Member
        ids = [dept.id] + list(dept.subgroups.values_list("id", flat=True))
        rows = (Transaction.objects.filter(
                    department_id__in=ids, direction=Transaction.Direction.CREDIT,
                    confirmed=True, is_reversal=False, is_reversed=False,
                    excluded_from_income=False, member__isnull=False,
                    date__gte=start, date__lte=end)
                .values("member").annotate(t=Sum("amount")))
        totals = {r["member"]: r["t"] or Decimal(0) for r in rows}
        members = {m.id: m for m in Member.objects.filter(id__in=totals)}
        out = []
        for mid, total in totals.items():
            m = members.get(mid)
            if m and m.phone:
                out.append((m, total))
        out.sort(key=lambda x: x[1], reverse=True)
        return out

    def get_context_data(self, **kwargs):
        from core.models import SiteConfig
        from core.roles import is_treasurer
        ctx = super().get_context_data(**kwargs)
        dept = get_object_or_404(Department, pk=kwargs["pk"])
        start, end = self._period(self.request)
        recips = self._recipients(dept, start, end)
        ctx.update({
            "department": dept, "start": start, "end": end,
            "recipients": recips, "recipient_count": len(recips),
            "total": sum((t for _, t in recips), Decimal(0)),
            "template": self.DEFAULT_TEMPLATE,
            "church": SiteConfig.get().church_name or "",
            "can_send": is_treasurer(self.request.user) and SiteConfig.get().sms_active,
            "sms_enabled": SiteConfig.get().sms_active,
        })
        return ctx

    def post(self, request, *args, **kwargs):
        from core.roles import is_treasurer
        from core.models import SiteConfig
        from core.services.sms import send_sms, sms_first_name, _format
        if not is_treasurer(request.user):
            messages.error(request, "Only a treasurer can send the thank-you messages.")
            return redirect(report_url("report_fund", kwargs["pk"]))
        dept = get_object_or_404(Department, pk=kwargs["pk"])
        start, end = self._period(request)
        template = request.POST.get("template") or self.DEFAULT_TEMPLATE
        church = SiteConfig.get().church_name or ""
        period_str = f"{start:%d %b %Y} – {end:%d %b %Y}"
        sent = failed = 0
        for member, total in self._recipients(dept, start, end):
            msg = _format(template, name=sms_first_name(member.name) or "Friend",
                          amount=f"{total:,.0f}", fund=dept.name,
                          period=period_str, church=church)
            log = send_sms(member.phone, msg)
            if getattr(log, "status", "") == "SENT":
                sent += 1
            else:
                failed += 1
        if sent:
            messages.success(request, f"Thank-you SMS sent to {sent} contributor(s)"
                                      + (f"; {failed} failed." if failed else "."))
        else:
            messages.error(request, "No messages were sent. "
                                    + ("Check SMS settings." if failed else "No recipients with a phone."))
        return redirect(report_url("report_fund", dept.id, start=start, end=end))

class BankOpeningBalanceView(TreasurerRequiredMixin, View):
    """Set the opening bank balance straight from the Bank Position page
    (recommendation #9). The figure lives in Settings, but a treasurer only
    learns it matters when this report shows a gap, so the report asks for it.
    Saving here also marks the figure as confirmed, which is how a balance that
    really is zero stops being treated as "never set"."""

    def post(self, request):
        from decimal import Decimal, InvalidOperation
        from core.models import SiteConfig
        raw = (request.POST.get("opening_bank_balance") or "").replace(",", "").strip()
        try:
            amount = Decimal(raw)
        except InvalidOperation:
            messages.error(request, "Enter the opening bank balance as a number, "
                                    "for example 125000 or 0.")
            return redirect(report_url("report_bank_position"))
        if not amount.is_finite():
            messages.error(request, "Enter the opening bank balance as a number, "
                                    "for example 125000 or 0.")
            return redirect(report_url("report_bank_position"))
        if amount.as_tuple().exponent < -2 or abs(amount) >= Decimal("1e12"):
            messages.error(request, "Enter the balance to at most two decimal places.")
            return redirect(report_url("report_bank_position"))
        from django.db import transaction
        from core.forms import opening_cash_locked
        with transaction.atomic():
            cfg, _ = SiteConfig.objects.select_for_update().get_or_create(pk=1)
            if opening_cash_locked():
                messages.error(request, "A completed year-end close protects the "
                                        "original opening bank balance.")
                return redirect(report_url("report_bank_position"))
            if cfg.opening_bank_balance_confirmed or cfg.opening_bank_balance:
                messages.info(request, "The opening bank balance is already set. "
                                       "Use Settings to correct the original amount.")
                return redirect(report_url("report_bank_position"))
            cfg.opening_bank_balance = amount
            cfg.opening_bank_balance_confirmed = True
            cfg.save(update_fields=["opening_bank_balance", "opening_bank_balance_confirmed"])
        messages.success(request, f"Opening bank balance set to {amount:,.2f}. "
                                  "The system bank balance below now starts from it.")
        return redirect(report_url("report_bank_position"))

