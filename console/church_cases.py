"""Help and support, inside a church's own site: raise a case, follow the
conversation, reply and mark it solved. See console.cases for the rules."""
from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views import View

from console import cases
from console.models import CaseFile, CaseMessage, SupportCase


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
