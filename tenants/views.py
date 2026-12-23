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
        from django.shortcuts import render
        from core import modules
        from tenants import licensing
        info = licensing.current()
        state = info.state()
        effective = modules.states()
        plans = []
        if info.source == "control":
            from tenants.models import Plan
            plans = list(Plan.objects.using("control").filter(active=True))
        rows = []
        for m in modules.OPTIONAL:
            if info.includes(m.key):
                licence_label = "Included"
            elif m.key in info.readonly_modules:
                licence_label = "No longer in the plan: read-only"
            else:
                licence_label = "Not in the plan"
            rows.append({"module": m, "licence": licence_label,
                         "included": info.includes(m.key),
                         "state": modules.STATE_LABELS[effective[m.key]],
                         "plans": [p.name for p in plans if m.key in (p.modules or ())],
                         "needs": [modules.get(d).label for d in m.depends
                                   if not info.includes(d)]})
        staff = licensing.staff_users().count()
        members = licensing.member_count()
        billing = self._billing(request, info, rows)
        return render(request, self.template_name, {
            "licence": info, "state": state,
            "state_label": licensing.STATE_LABELS[state],
            "days_left": info.days_left(), "milestones": info.milestones(),
            "rows": rows, "staff": staff, "members": members,
            "over_members": info.member_limit is not None and members > info.member_limit,
            "locked": state in licensing.LOCKED,
            **billing,
        })

    def _billing(self, request, info, rows):
        """Invoices, credit notes, receipts and Pay now (phase 5)."""
        out = {"invoices": [], "mpesa_on": False, "pay_phone": "", "billing": None}
        church = context.current()
        if info.source != "control" or church is None or church.is_training:
            return out
        from billing.models import BillingSettings
        from billing.views import church_invoices
        settings = BillingSettings.get()
        out["billing"] = settings
        out["invoices"] = list(church_invoices(church)[:50])
        out["mpesa_on"] = settings.mpesa_enabled and bool(settings.mpesa_shortcode)
        out["pay_phone"] = getattr(getattr(request.user, "profile", None), "phone", "")
        lic_term = info.term if info.term in ("monthly", "annual") else settings.default_term
        for r in rows:
            price = settings.module_price(r["module"].key, lic_term)
            r["addon_price"] = price if price > 0 else None
        out["addon_term"] = lic_term
        return out
