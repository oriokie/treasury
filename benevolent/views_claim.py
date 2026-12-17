"""A member opening their own portal login (D2). Public pages: the person is
not signed in. See ``services.portal_claim`` for the rules."""
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.views import View

from members.models import Member

from .models import PortalClaimCode
from .services import portal_claim as claim_svc

PENDING = "portal_claim_member_id"
ATTEMPTS = "portal_claim_attempts"
GENERIC = ("If those details match an enrolled member without a login, we have "
           "sent a code by SMS to the phone number the church has on record.")


class PortalClaimStartView(View):
    template_name = "registration/portal_claim_start.html"

    def get(self, request):
        if not claim_svc.enabled():
            return redirect("login")
        return render(request, self.template_name, {})

    def post(self, request):
        if not claim_svc.enabled():
            return redirect("login")
        phone = (request.POST.get("phone") or "").strip()
        name = (request.POST.get("name") or "").strip()
        member = claim_svc.start_claim(phone, name, request=request)
        request.session.pop(PENDING, None)
        if member is not None:
            request.session[PENDING] = member.pk
            request.session[ATTEMPTS] = 0
        messages.success(request, GENERIC)
        # The same next page whether or not anything matched, so nothing about
        # the roll can be learned from the response.
        return redirect("portal_claim_verify")


class PortalClaimVerifyView(View):
    template_name = "registration/portal_claim_verify.html"

    def get(self, request):
        if not claim_svc.enabled():
            return redirect("login")
        return render(request, self.template_name, {})

    def post(self, request):
        if not claim_svc.enabled():
            return redirect("login")
        member = Member.objects.filter(pk=request.session.get(PENDING)).first() \
            if request.session.get(PENDING) else None
        code = claim_svc.check_code(member, request.POST.get("code")) if member else None
        if code is None:
            attempts = request.session.get(ATTEMPTS, 0) + 1
            request.session[ATTEMPTS] = attempts
            if member is None or attempts >= PortalClaimCode.MAX_VERIFY_ATTEMPTS \
                    or claim_svc.live_code(member) is None:
                request.session.pop(PENDING, None)
                request.session.pop(ATTEMPTS, None)
                messages.error(request, "That code is wrong or has expired. Start "
                                        "again to get a new code.")
                return redirect("portal_claim_start")
            messages.error(request, "That code is wrong. Check the SMS and try again.")
            return render(request, self.template_name, {})

        password = request.POST.get("new_password") or ""
        if password != (request.POST.get("confirm_password") or ""):
            messages.error(request, "The two passwords don't match.")
            return render(request, self.template_name, {})
        try:
            account = claim_svc.finish_claim(member, code, password, request=request)
        except ValidationError as exc:
            for err in exc.messages:
                messages.error(request, err)
            return render(request, self.template_name, {})
        request.session.pop(PENDING, None)
        request.session.pop(ATTEMPTS, None)
        return render(request, "registration/portal_claim_done.html",
                      {"username": account.user.username})
