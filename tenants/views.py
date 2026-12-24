"""The Reset button of a training church."""
import threading

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views import View

from core.permissions import TreasurerRequiredMixin
from tenants import context


def may_reset_training(user):
    if user is None or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    from core import roles
    return roles.TREASURER in roles.user_roles(user)


class TrainingResetView(View):
    """Only a training church has this page; only its treasurer may use it.
    The copy runs in the background and takes a few minutes."""

    template_name = "tenants/training_reset.html"

    def _church(self, request):
        church = context.current()
        if church is None or not church.is_training:
            raise Http404
        if not may_reset_training(request.user):
            raise Http404
        return church

    def get(self, request):
        church = self._church(request)
        return render(request, self.template_name, {"church": church})

    def post(self, request):
        church = self._church(request)
        if request.POST.get("confirm") != "RESET":
            messages.error(request, "Type RESET to confirm.")
            return redirect("training_reset")
        from tenants import lookup, training
        fresh = lookup.church_by_code(church.code)

        def run():
            try:
                training.reset(fresh)
            except Exception:  # noqa: BLE001
                import logging
                logging.getLogger(__name__).exception(
                    "Training reset failed for %s", fresh.code)
        threading.Thread(target=run, name="training-reset", daemon=True).start()
        messages.success(request, "Reset started. The training copy closes for a few "
                                  "minutes while it is copied fresh from the real books "
                                  "and scrambled; then sign in again.")
        return redirect("training_reset")


class LicenceBillingView(TreasurerRequiredMixin, View):
    """Settings -> Plan and billing: the church's licence, its modules,
    users against the limit and the renewal dates. Read-only for the church:
    platform staff change licences."""
    template_name = "tenants/licence_billing.html"
    permission_message = "Only a treasurer can see the plan and billing."

    def get(self, request):
        from core import modules
        from tenants import licensing, plan_page
        info = licensing.current()
        state = info.state()
        effective = modules.states()
        plans = []
        if info.source == "control":
            from tenants.models import Plan
            plans = list(Plan.objects.using("control").filter(active=True))
        rows = []
        for m in modules.OPTIONAL:
            included = info.includes(m.key)
            rows.append({"module": m, "included": included,
                         "kept": not included and m.key in info.readonly_modules,
                         "state": modules.STATE_LABELS[effective[m.key]],
                         "plans": [p.name for p in plans if m.key in (p.modules or ())],
                         "needs": [modules.get(d).label for d in m.depends
                                   if not info.includes(d)]})
        staff = licensing.staff_users().count()
        members = licensing.member_count()
        badge, tone = plan_page.badge(info, state)
        context_ = {
            "licence": info, "state": state, "badge": badge, "badge_tone": tone,
            "summary": plan_page.summary(info, state), "timeline": plan_page.timeline(info),
            "included": [r for r in rows if r["included"] or r["kept"]],
            "extras": [r for r in rows if not (r["included"] or r["kept"])],
            "staff": staff, "members": members,
            "over_members": info.member_limit is not None and members > info.member_limit,
            "locked": state in licensing.LOCKED,
        }
        context_.update(self._billing(request, info, state, rows))
        return render(request, self.template_name, context_)

    def _billing(self, request, info, state, rows):
        """Invoices, credit notes, receipts and Pay now (phase 5)."""
        from tenants import plan_page
        out = {"bills": [], "due": None, "mpesa_on": False, "pay_phone": "",
               "billing": None}
        church = context.current()
        if info.source != "control" or church is None or church.is_training:
            return out
        from billing.models import BillingSettings
        from billing.views import church_invoices
        settings = BillingSettings.get()
        invoices = list(church_invoices(church)[:50])
        to_pay = plan_page.payable(invoices)
        out["billing"] = settings
        out["bills"] = [dict(plan_page.bill(i), pay=i in to_pay[1:]) for i in invoices]
        out["due"] = plan_page.bill(to_pay[0]) if to_pay else None
        out["more_due"] = len(to_pay) - 1
        if not to_pay and (last := plan_page.last_payment(invoices)):
            out["last"] = {"pay": last, "amount": plan_page.amount(last.amount)}
        out["renewal_notice"] = plan_page.renewal_notice(info, state,
                                                         settings.invoice_days_before)
        out["mpesa_on"] = settings.mpesa_enabled and bool(settings.mpesa_shortcode)
        out["pay_phone"] = getattr(getattr(request.user, "profile", None), "phone", "")
        lic_term = info.term if info.term in ("monthly", "annual") else settings.default_term
        for r in rows:
            price = settings.module_price(r["module"].key, lic_term)
            r["addon_price"] = plan_page.amount(price) if price > 0 else None
        out["addon_term"] = "month" if lic_term == "monthly" else "year"
        return out
