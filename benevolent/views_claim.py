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
        # A claim is pending either way: 0 stands for "nothing matched", so the
        # code page behaves the same for a real member and for no one.
        request.session[PENDING] = member.pk if member is not None else 0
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
        if PENDING not in request.session:
            return redirect("portal_claim_start")
        pending = request.session.get(PENDING) or 0
        member = Member.objects.filter(pk=pending).first() if pending else None
        code = claim_svc.check_code(member, request.POST.get("code")) if member else None
        if code is None:
            # Every wrong answer looks the same, whether the details matched a
            # member, matched no one, or the code has expired: same message,
            # same page, same number of tries. Otherwise this page would tell
            # a stranger which phone and name pairs are on the roll.
            attempts = request.session.get(ATTEMPTS, 0) + 1
            request.session[ATTEMPTS] = attempts
            if attempts >= PortalClaimCode.MAX_VERIFY_ATTEMPTS:
                request.session.pop(PENDING, None)
                request.session.pop(ATTEMPTS, None)
                messages.error(request, "Too many wrong codes. Start again to get a "
                                        "new code.")
                return redirect("portal_claim_start")
            messages.error(request, "That code is wrong or has expired. Check the SMS "
                                    "and try again, or start again for a new code.")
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
