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


class FundLedgerView(PeriodMixin, TemplateView):
    template_name = "reports/fund_ledger.html"

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") in ("xlsx", "csv", "subgroups", "subgroups-csv"):
            return self._export(request, *args, **kwargs)
        return super().get(request, *args, **kwargs)

    def _export(self, request, *args, **kwargs):
        from reports.exports import csv_response, xlsx_response
        from core.models import SiteConfig
        ctx = self.get_context_data(**kwargs)
        dept = ctx["department"]
        mode = request.GET.get("export")

        # subgroup breakdown export (sub-accounts beneath this fund)
        if mode in ("subgroups", "subgroups-csv"):
            show_pay = ctx.get("sub_show_payments", True)
            header = (["ID", "Subgroup", "Type", "Opening", "Receipts", "Payments", "Closing balance"]
                      if show_pay else
                      ["ID", "Subgroup", "Type", "Opening", "Receipts", "Closing balance"])
            rows = []
            for r in ctx["subgroups"]:
                sub = r["sub"]
                row = [sub.id, sub.name, "Trust" if sub.is_trust else "Local",
                       float(r["opening"]), float(r["receipts"])]
                if show_pay:
                    row.append(float(r["payments"]))
                row.append(float(r["closing"]))
                rows.append(row)
            for r in ctx.get("dev_rows", []):
                g = r["group"]
                row = [getattr(g, "id", ""), g.name, "Local", "", float(r["receipts"])]
                if show_pay:
                    row.append("")
                row.append(float(r["receipts"]))
                rows.append(row)
            total_row = ["", "TOTAL", "", float(ctx["combined_opening"]), ""]
            if show_pay:
                total_row.append("")
            total_row.append(float(ctx["subgroup_total"]))
            rows.append(total_row)
            fname = f"fund-{dept.slug or dept.id}-subgroups-{ctx['start']}-{ctx['end']}"
            if mode == "subgroups-csv":
                return csv_response(fname + ".csv", header, rows)
            return xlsx_response(fname + ".xlsx", header, rows,
                                 title=f"{dept.name} — sub-accounts ({ctx['start']} to {ctx['end']})",
                                 church=SiteConfig.get().church_name)

        header = ["ID", "Type", "Date", "Description", "Debit", "Credit", "Balance"]
        rows = [["", "", "", "Opening balance", "", "", float(ctx["opening"])]]
        for en in ctx["entries"]:
            rows.append([en.get("ref_id", ""), en.get("src", ""),
                         en["date"].isoformat(), en["desc"],
                         float(en["debit"]) if en["debit"] else "",
                         float(en["credit"]) if en["credit"] else "",
                         float(en["balance"])])
        rows.append(["", "", "", "Closing balance", "", "", float(ctx["closing"])])
        fname = f"fund-{dept.slug or dept.id}-{ctx['start']}-{ctx['end']}"
        if request.GET["export"] == "csv":
            return csv_response(fname + ".csv", header, rows)
        return xlsx_response(fname + ".xlsx", header, rows,
                             title=f"{dept.name} ledger ({ctx['start']} to {ctx['end']})",
                             church=SiteConfig.get().church_name)

    def get_context_data(self, **kwargs):
        from reports.services.fund_ledger import fund_ledger
        ctx = super().get_context_data(**kwargs)
        dept = get_object_or_404(Department, pk=kwargs["pk"])
        # the calculation lives in reports.services.fund_ledger (the
        # fund_ledger registry metric) — this view only presents it
        ctx.update(fund_ledger(dept, ctx["start"], ctx["end"]))
        return ctx

class FundMembersView(PeriodMixin, TemplateView):
    """Aggregated giving for a fund and all its sub-accounts, grouped by member,
    so leaders/treasurers can see how much each person has given. Complements the
    chronological fund ledger (which this links to and from)."""
    template_name = "reports/fund_members.html"

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") in ("xlsx", "csv"):
            return self._export(request, *args, **kwargs)
        return super().get(request, *args, **kwargs)

    def _fund_ids(self, dept):
        from reports.services.fund_ledger import fund_and_descendant_ids
        return fund_and_descendant_ids(dept)

    def get_context_data(self, **kwargs):
        from reports.services.fund_ledger import fund_giving_by_member
        ctx = super().get_context_data(**kwargs)
        dept = get_object_or_404(Department, pk=kwargs["pk"])
        ctx.update(fund_giving_by_member(dept, ctx["start"], ctx["end"]))
        return ctx

    def _export(self, request, *args, **kwargs):
        from reports.exports import csv_response, xlsx_response
        from core.models import SiteConfig
        ctx = self.get_context_data(**kwargs)
        dept = ctx["department"]
        header = ["Member", "Gifts", "Total"]
        rows = [[m["name"], m["n"], float(m["total"])] for m in ctx["members"]]
        if ctx["anon_total"]:
            rows.append(["(unnamed / loose)", ctx["anon_count"], float(ctx["anon_total"])])
        rows.append(["TOTAL", "", float(ctx["grand_total"])])
        fname = f"fund-{dept.slug or dept.id}-by-member-{ctx['start']}-{ctx['end']}"
        if request.GET["export"] == "csv":
            return csv_response(fname + ".csv", header, rows)
        return xlsx_response(fname + ".xlsx", header, rows,
                             title=f"{dept.name} — giving by member ({ctx['start']} to {ctx['end']})",
                             church=SiteConfig.get().church_name)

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
            "can_send": is_treasurer(self.request.user) and SiteConfig.get().sms_enabled,
            "sms_enabled": SiteConfig.get().sms_enabled,
        })
        return ctx

    def post(self, request, *args, **kwargs):
        from core.roles import is_treasurer
        from core.models import SiteConfig
        from core.services.sms import send_sms, sms_first_name, _format
        if not is_treasurer(request.user):
            messages.error(request, "Only a treasurer can send the thank-you messages.")
            return redirect("report_fund", pk=kwargs["pk"])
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
        return redirect(f"{reverse('report_fund', kwargs={'pk': dept.id})}?start={start}&end={end}")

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
            return redirect("report_bank_position")
        if not amount.is_finite():
            messages.error(request, "Enter the opening bank balance as a number, "
                                    "for example 125000 or 0.")
            return redirect("report_bank_position")
        if amount.as_tuple().exponent < -2 or abs(amount) >= Decimal("1e12"):
            messages.error(request, "Enter the balance to at most two decimal places.")
            return redirect("report_bank_position")
        cfg = SiteConfig.get()
        cfg.opening_bank_balance = amount
        cfg.opening_bank_balance_confirmed = True
        cfg.save()
        messages.success(request, f"Opening bank balance set to {amount:,.2f}. "
                                  "The system bank balance below now starts from it.")
        return redirect("report_bank_position")


class BankPositionView(ReportAccessMixin, TemplateView):
    """Bank reconciliation: does the system's bank balance agree with the bank?

    The system's bank position = opening bank balance + every confirmed BANK
    credit − every confirmed BANK debit (expenses paid from the bank appear as
    debit rows). The bank's own figure is the closing running balance of the most
    recent imported statement. If the two differ, an entry is on the statement but
    not in the app (or vice versa) — exactly the un-entered-entry case. We show the
    gap and list the most likely culprits so the treasurer can chase them.
    """
    template_name = "reports/bank_position.html"

    def get_context_data(self, **kwargs):
        from decimal import Decimal
        ctx = super().get_context_data(**kwargs)
        # the calculation lives in reports.services.cash_reports
        # .bank_position_report (the bank_position_report registry metric,
        # built on balances.bank_position) — this view only presents it
        from reports.services.cash_reports import bank_position_report
        ctx.update(bank_position_report())
        from core import roles
        user = getattr(self.request, "user", None)
        ctx["can_set_opening"] = bool(user and roles.is_treasurer(user))
        return ctx
