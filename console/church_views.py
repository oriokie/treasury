"""Church-side pages for support access and announcements (phase 6)."""
import datetime as dt

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View

from core.permissions import TreasurerRequiredMixin
from console import support

GRANT_HOURS = (1, 4, 8, 24, 72)


def _sentence(text):
    """What someone typed, ending as a sentence so more can follow it."""
    text = (text or "").strip()
    return text + "." if text and text[-1] not in ".!?" else text


@method_decorator(login_not_required, name="dispatch")
class SupportEnterView(View):
    def get(self, request):
        try:
            support.enter(request, request.GET.get("t", ""))
        except support.SupportError as exc:
            return HttpResponse(str(exc), status=403, content_type="text/plain")
        return redirect("/")


class SupportExitView(View):
    def post(self, request):
        support.leave(request, getattr(request, "support_session", None))
        return HttpResponse("You have left the church. You can close this tab.",
                            content_type="text/plain")


class SupportAccessView(TreasurerRequiredMixin, View):
    """Administration, Support access: let Treasury support make changes for a few
    hours, withdraw it, and see every support visit."""

    template_name = "console/church_support_access.html"

    def get(self, request):
        from accounts.models import SupportGrant
        return render(request, self.template_name, {
            "grant": SupportGrant.live(), "hours": GRANT_HOURS,
            "history": self._history(), "most": self.MOST,
        })

    #: how much of the history the page lists
    MOST = 60

    def _history(self):
        """Everything support did here and every permission given, newest
        first: dict(at, kind, title, detail)."""
        from accounts.models import SupportGrant, SupportVisit, UserAdminLogEntry
        from console.people import LOG_PREFIX

        def name(user):
            return user.get_full_name() or user.get_username()

        def clock(at):
            return timezone.localtime(at).strftime("%H:%M")

        rows = []
        for v in SupportVisit.objects.all()[:self.MOST]:
            left = f"Left at {clock(v.ended_at)}." if v.ended_at else ""
            rows.append({"at": v.started_at, "kind": "edit" if v.mode == "edit" else "view",
                         "title": f"{v.staff_name} visited, "
                                  + ("able to make changes" if v.mode == "edit"
                                     else "view only"),
                         "detail": " ".join(x for x in (_sentence(v.reason), left) if x)})
        for r in (UserAdminLogEntry.objects.select_related("target_user")
                  .filter(actor__isnull=True, detail__startswith=LOG_PREFIX)[:self.MOST]):
            rows.append({"at": r.created_at, "kind": "reset",
                         "title": f"Support helped {name(r.target_user)} sign in",
                         "detail": r.detail})
        for g in SupportGrant.objects.select_related("granted_by", "revoked_by")[:self.MOST]:
            rows.append({"at": g.granted_at, "kind": "allow",
                         "title": f"{name(g.granted_by)} allowed changes for {g.hours} "
                                  f"hour{'' if g.hours == 1 else 's'}",
                         "detail": _sentence(g.note)})
            if g.revoked_at:
                by = name(g.revoked_by) if g.revoked_by_id else "A treasurer"
                rows.append({"at": g.revoked_at, "kind": "stop",
                             "title": f"{by} stopped changes", "detail": ""})
        rows.sort(key=lambda r: r["at"], reverse=True)
        return rows[:self.MOST]

    @transaction.atomic
    def post(self, request):
        from accounts.models import SupportGrant, log_user_admin_action
        if getattr(request, "support_session", None) is not None:
            messages.error(request, "Support can't change its own access.")
            return redirect("support_access")
        action = request.POST.get("action")
        now = timezone.now()
        if action == "grant":
            try:
                hours = int(request.POST.get("hours", ""))
            except ValueError:
                hours = 0
            if hours not in GRANT_HOURS:
                messages.error(request, "Choose how long support may make changes.")
                return redirect("support_access")
            note = request.POST.get("note", "").strip()
            if len(note) > 300:
                messages.error(request, "Shorten the support note to 300 characters.")
                return redirect("support_access")
            SupportGrant.objects.filter(revoked_at__isnull=True, expires_at__gt=now) \
                .update(revoked_at=now, revoked_by=request.user)
            grant = SupportGrant.objects.create(
                granted_by=request.user, hours=hours,
                expires_at=now + dt.timedelta(hours=hours),
                note=note)
            log_user_admin_action(request.user, request.user, "SUPPORT_GRANTED",
                                  detail=f"For {hours} hours: {grant.note}"[:300],
                                  request=request)
            messages.success(request, f"Support may make changes for {hours} hours, until "
                                      f"{timezone.localtime(grant.expires_at):%-d %b %H:%M}.")
        elif action == "revoke":
            n = SupportGrant.objects.filter(revoked_at__isnull=True, expires_at__gt=now) \
                .update(revoked_at=now, revoked_by=request.user)
            if n:
                log_user_admin_action(request.user, request.user, "SUPPORT_REVOKED",
                                      request=request)
            messages.success(request, "Support can no longer make changes. Anyone from "
                                      "support with edit rights is signed out.")
        return redirect("support_access")


class ChurchSetupView(TreasurerRequiredMixin, View):
    """The setup steps of a church the platform has just set up. Each step
    is ticked from the church's own data; the treasurer finishes when ready."""

    template_name = "console/church_setup.html"

    def _steps(self):
        from django.contrib.auth.models import User
        from django.urls import reverse
        from core.models import SiteConfig
        from core.roles import OFFICE_ROLES
        from departments.models import Department
        from statements.models import BankAccount
        cfg = SiteConfig.get()
        others = (User.objects.filter(is_active=True, groups__name__in=OFFICE_ROLES)
                  .distinct().count())
        opening = Department.objects.exclude(opening_balance=0).exists()
        return cfg, [
            {"key": "details", "title": "Your church's details",
             "text": "Name, field or conference and address, for report letterheads.",
             "done": bool(cfg.church_address), "url": None},
            {"key": "bank", "title": "Bank accounts",
             "text": "Add the church's bank and M-Pesa accounts, so statements can be imported.",
             "done": BankAccount.objects.filter(active=True).exists(), "url": reverse("bank_accounts")},
            {"key": "funds", "title": "Funds",
             "text": "Check active funds and offering splits against your church’s records.",
             "done": Department.objects.filter(active=True).exists(), "url": reverse("department_list")},
            {"key": "opening", "title": "Opening balances",
             "text": "Check each fund’s original opening balance. If every balance was zero, "
                     "leave the amounts at zero and finish setup when ready.",
             "done": opening, "url": reverse("department_list")},
            {"key": "people", "title": "Colleagues",
             "text": "Add your assistant treasurers, auditors and elders.",
             "done": others > 1, "url": reverse("user_list")},
            {"key": "settings", "title": "Messages and receipts",
             "text": "Set up SMS receipts, email and the other options under Settings.",
             "done": bool(cfg.sms_enabled or cfg.email_enabled), "optional": True,
             "url": reverse("settings")},
        ]

    def get(self, request):
        cfg, steps = self._steps()
        needed = [s for s in steps if not s.get("optional")]
        done = sum(s["done"] for s in needed)
        first = next((s for s in steps if not s["done"]), None)
        return render(request, self.template_name, {
            "cfg": cfg, "steps": steps, "next_key": first["key"] if first else "",
            "done": done, "needed": len(needed), "all_done": done == len(needed),
            "pending": cfg.setup_pending})

    def post(self, request):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        if request.POST.get("action") == "details":
            name = request.POST.get("church_name", "").strip()
            if not name:
                messages.error(request, "Give the church's name.")
                return redirect("church_setup")
            field = request.POST.get("field_name", cfg.field_name).strip()
            if not field or len(name) > 120 or len(field) > 120:
                messages.error(request, "Enter a church name and field or conference, "
                                        "up to 120 characters each.")
                return redirect("church_setup")
            cfg.church_name = name
            cfg.field_name = field
            cfg.church_address = request.POST.get("church_address", cfg.church_address).strip()
            cfg.save(update_fields=["church_name", "field_name", "church_address", "updated_at"])
            messages.success(request, "Saved.")
        elif request.POST.get("action") == "finish":
            cfg.setup_pending = False
            cfg.save(update_fields=["setup_pending", "updated_at"])
            messages.success(request, "Setup finished. Welcome to Treasury.")
            return redirect("/")
        return redirect("church_setup")
