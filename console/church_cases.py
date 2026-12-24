"""Help and support, inside a church's own site: raise a case, follow the
conversation, reply and mark it solved. See console.cases for the rules.

``CantSignInView`` is the one page here open to someone who isn't signed in."""
import time

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views import View

from console import cases
from console.models import CaseFile, CaseMessage, SupportCase


@method_decorator(login_not_required, name="dispatch")
class CantSignInView(View):
    """Linked from the sign-in page: someone locked out writes to support.

    Anyone can reach it, so nothing typed here is believed. The answer is the
    same whether or not the login exists, staff are told who hasn't been
    checked, and a password link still only goes to the address already on the
    account (console.people). A hidden field, a shortest filling time, a limit
    per browser and one per church a day (console.cases) keep robots down."""

    template_name = "console/church_cant_sign_in.html"
    MIN_SECONDS = 3
    MAX_PER_BROWSER = 3
    STARTED, SENT = "cant_sign_in_started", "cant_sign_in_sent"
    PROBLEMS = [("password", "I forgot my password and the reset message never came"),
                ("code", "I can't get my sign-in code, or I lost my phone"),
                ("wrong", "It says my username or password is wrong"),
                ("wait", "It says too many attempts"),
                ("other", "Something else")]

    def dispatch(self, request, *args, **kwargs):
        self.church = getattr(request, "church", None)
        if not cases.available(self.church):
            raise Http404
        if request.user.is_authenticated:
            return redirect("support_case_new")
        return super().dispatch(request, *args, **kwargs)

    def _page(self, request, error="", status=200):
        from tenants import licensing
        return render(request, self.template_name, {
            "data": request.POST, "problems": self.PROBLEMS, "error": error,
            "support_contact": licensing.current().support_contact}, status=status)

    def get(self, request):
        request.session.setdefault(self.STARTED, time.time())
        return self._page(request)

    def post(self, request):
        def typed(name, limit):
            return " ".join((request.POST.get(name) or "").split())[:limit]

        if typed("website", 10):
            return self._sent(request)      # a robot: say nothing, keep nothing
        now = time.time()
        started = request.session.setdefault(self.STARTED, now)
        sent = [t for t in request.session.get(self.SENT, []) if now - t < 86400]
        name, username = typed("name", 100), typed("username", 150)
        email, phone = typed("email", 254), typed("phone", 30)
        problem = dict(self.PROBLEMS).get(request.POST.get("problem"))
        error = ""
        if now - started < self.MIN_SECONDS:
            error = "Please check what you wrote, then send it again."
        elif len(sent) >= self.MAX_PER_BROWSER:
            error = ("You have already written to support a few times today. They will "
                     "answer what you sent.")
        elif not name:
            error = "Write your name."
        elif not problem:
            error = "Choose what happens when you try to sign in."
        elif not (email or phone):
            error = "Give an email address or a phone number, so support can answer you."
        elif email and not self._is_email(email):
            error = "That email address doesn't look right."
        if error:
            return self._page(request, error, 400)
        user, note = self._login_named(request, username, email)
        body = (request.POST.get("body") or "").strip()[:3000]
        lines = [problem + "."] + ([body] if body else []) + [
            "", f"Username: {username or 'not given'}", f"Email: {email or 'not given'}",
            f"Phone: {phone or 'not given'}"]
        try:
            cases.open_case(
                self.church, subject=f"Can't sign in: {name}", category="signin",
                priority=SupportCase.NORMAL, raised_by=name, email=email,
                body="\n".join(lines), page=request.path, from_signin=True,
                church_user_id=user.pk if user else None, staff_note=note)
        except cases.CaseError as exc:
            return self._page(request, str(exc), 400)
        request.session[self.SENT] = sent + [now]
        return self._sent(request)

    def _sent(self, request):
        messages.success(request, "Sent to Treasury support. They will answer by email or "
                                  "phone. If your account has an email address, a link to "
                                  "choose a new password can only go there.")
        return redirect("login")

    @staticmethod
    def _is_email(text):
        try:
            validate_email(text)
        except ValidationError:
            return False
        return True

    @staticmethod
    def _login_named(request, username, email):
        """The login this seems to be about, and what staff should know about
        it. Only staff see the note."""
        from accounts.twofactor import PENDING_USER
        from console.people import find_login
        pending = request.session.get(PENDING_USER)
        user = find_login(username, email, pending)
        check = ("Whoever wrote this was not signed in. Check who they are, for example by "
                 "calling the church on a number you already have, before you turn off "
                 "two-factor sign-in or tell them anything about the church.")
        if user is None:
            return None, "No login matches the username or email they typed. " + check
        found = f"This looks like the login {user.username}"
        if user.get_full_name():
            found += f" ({user.get_full_name()})"
        if pending == user.pk:
            found += ". They had just entered its password correctly in this browser"
        if email:
            same = user.email and user.email.lower() == email.lower()
            found += (". The email they typed is the one on the account" if same else
                      ". The email they typed is NOT the one on the account")
        return user, f"{found}. {check}"


class ChurchCaseView(View):
    """The church being served, and refusals shared by the pages below. Any
    signed-in user of the church may ask for help (a portal member is kept in
    the portal by PortalConfinementMiddleware)."""

    def dispatch(self, request, *args, **kwargs):
        self.church = getattr(request, "church", None)
        if not cases.available(self.church):
            raise Http404
        if request.method == "POST" and getattr(request, "support_session", None) is not None:
            # with edit rights, support could otherwise write as the church
            messages.error(request, "Answer cases from the console.")
            return redirect("support_cases")
        return super().dispatch(request, *args, **kwargs)

    def case_or_404(self, pk):
        case = (cases.for_church_user(self.church, self.request.user)
                .select_related("assigned_to", "church").filter(pk=pk).first())
        if case is None:
            raise Http404
        return case


class CaseListView(ChurchCaseView):
    def get(self, request):
        from core.roles import is_treasurer
        from tenants import licensing
        return render(request, "console/church_cases.html", {
            "cases": cases.for_church_user(self.church, request.user)[:200],
            "sees_all": is_treasurer(request.user),
            "support_contact": licensing.current().support_contact})


class CaseNewView(ChurchCaseView):
    template_name = "console/church_case_new.html"

    def _page(self, request, data, status=200):
        return render(request, self.template_name, {
            "data": data, "categories": SupportCase.CATEGORIES,
            "max_files": cases.MAX_FILES,
            "accept": ",".join(f".{e}" for e in cases.FILE_TYPES)}, status=status)

    def get(self, request):
        return self._page(request, {"page": request.GET.get("from", "")[:300],
                                    "subject": request.GET.get("subject", "")[:150]})

    def post(self, request):
        user = request.user
        try:
            case = cases.open_case(
                self.church, subject=request.POST.get("subject"), body=request.POST.get("body"),
                category=request.POST.get("category"), priority=request.POST.get("priority"),
                raised_by=user.get_full_name() or user.username, church_user_id=user.pk,
                email=user.email, page=request.POST.get("page"),
                files=request.FILES.getlist("files"))
        except cases.CaseError as exc:
            messages.error(request, str(exc))
            return self._page(request, request.POST, status=400)
        messages.success(request, f"Sent to Treasury support as {case.number}. The reply will "
                                  f"show here" + (" and come by email." if user.email else "."))
        return redirect("support_case", pk=case.pk)


class CaseDetailView(ChurchCaseView):
    def _page(self, request, case, draft="", status=200):
        return render(request, "console/church_case.html", {
            "case": case, "case_messages": cases.church_messages(case), "draft": draft,
            "max_files": cases.MAX_FILES,
            "accept": ",".join(f".{e}" for e in cases.FILE_TYPES)}, status=status)

    def get(self, request, pk):
        case = self.case_or_404(pk)
        if case.church_unread and getattr(request, "support_session", None) is None:
            SupportCase.objects.using("control").filter(pk=case.pk).update(church_unread=False)
        return self._page(request, case)

    def post(self, request, pk):
        case = self.case_or_404(pk)
        who = request.user.get_full_name() or request.user.username
        if request.POST.get("action") == "solve":
            cases.solve(case, who)
            messages.success(request, "Marked as solved. Reply here if it comes back.")
            return redirect("support_case", pk=case.pk)
        try:
            cases.church_reply(case, author=who, body=request.POST.get("body"),
                               files=request.FILES.getlist("files"))
        except cases.CaseError as exc:
            messages.error(request, str(exc))
            return self._page(request, case, request.POST.get("body", ""), status=400)
        messages.success(request, "Sent to Treasury support.")
        return redirect("support_case", pk=case.pk)


class CaseFileView(ChurchCaseView):
    def get(self, request, pk):
        f = (CaseFile.objects.using("control").select_related("message")
             .exclude(message__kind=CaseMessage.NOTE)
             .filter(pk=pk, message__case__in=cases.for_church_user(self.church, request.user))
             .first())
        if f is None:
            raise Http404
        return cases.file_response(f)
