"""Console pages for the churches' users and their support cases."""
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404

from console import cases, people
from console.auth import audit, staff_required
from console.models import CaseFile, StaffUser, SupportCase
from console.views import church_or_404, done, page, reason_of


def _case_or_none(value, church=None):
    """The case a reset or support visit is for, when its form names one."""
    if not (value or "").isdecimal():
        return None
    qs = SupportCase.objects.using("control").select_related("church", "assigned_to")
    if church is not None:
        qs = qs.filter(church=church)
    return qs.filter(pk=int(value)).first()


def _case_or_404(pk):
    case = _case_or_none(str(pk))
    if case is None:
        raise Http404
    return case


# ---------------------------------------------------------------- users

@staff_required
def users(request):
    """Find a user in any church. Nothing is read until something is asked for:
    each search opens every church's database in turn."""
    from tenants.models import Church
    q = (request.GET.get("q") or "").strip()
    locked = request.GET.get("show") == "locked"
    churches = Church.objects.using("control").filter(status=Church.ACTIVE, is_training=False) \
        .order_by("name")
    code = request.GET.get("church", "")
    chosen = churches.filter(code=code) if code else churches
    ctx = {"q": q, "locked": locked, "code": code, "churches": churches, "limit": 30,
           "short": bool(q) and len(q) < 2}
    if (q and not ctx["short"]) or locked:
        ctx["rows"], ctx["missed"] = people.search(chosen, q, locked, ctx["limit"])
        ctx["searched"] = True
    return page(request, "console/users.html", ctx, "users")


@staff_required
def user_detail(request, code, pk):
    church = church_or_404(code)
    case = _case_or_none(request.POST.get("case") or request.GET.get("case"), church)
    here = f"/console/churches/{church.code}/users/{pk}/" + (f"?case={case.pk}" if case else "")
    if request.method == "POST":
        try:
            username, text = people.reset(church, pk, request.staff,
                                          request.POST.getlist("step"), reason_of(request),
                                          request)
        except people.PeopleError as exc:
            return done(here, str(exc), "error")
        if not text:
            return done(here, "There was nothing to reset: no two-factor sign-in and no wait.")
        if case is not None:
            cases.event(case, request.staff, f"Reset the sign-in of {username}: {text}.")
        return done(here, f"Done: {text}. The church's treasurers have been told.")
    try:
        row = people.detail(church, pk)
    except Exception:  # noqa: BLE001 - its database is down or part way through an update
        people.logger.exception("Reading a user of %s failed", church.code)
        return done(f"/console/churches/{church.code}/#users",
                    "The church's database could not be read.", "error")
    if row is None:
        raise Http404
    return page(request, "console/user.html", {
        "church": church, "u": row, "steps": people.STEPS, "case": case,
        "cases": SupportCase.objects.using("control").filter(church=church,
                                                             church_user_id=pk)[:10]}, "users")


# ---------------------------------------------------------------- cases

@staff_required
def case_list(request):
    view = request.GET.get("view", "")
    q = (request.GET.get("q") or "").strip()
    # a search looks through every case unless a filter is chosen with it
    if view not in dict(cases.VIEWS):
        view = "all" if q else "open"
    qs = SupportCase.objects.using("control").select_related("church", "assigned_to")
    if q:
        qs = qs.filter(cases.search_q(q))
    chips = [{"key": k, "label": label, "n": qs.filter(cases.view_filter(k, request.staff)).count()}
             for k, label in cases.VIEWS]
    qs = qs.filter(cases.view_filter(view, request.staff))
    if view in ("open", "late"):
        # urgent first ("urgent" sorts after "normal"), then the longest waiting
        qs = qs.order_by("-priority", "waiting_since", "pk")
    rows = Paginator(qs, 50).get_page(request.GET.get("page"))
    return page(request, "console/cases.html", {
        "rows": rows, "chips": chips, "view": view, "q": q,
        "late": cases.late_ids(rows.object_list), "speed": cases.speed()}, "cases")


@staff_required
def case_new(request):
    """Log a case for a church that called or wrote."""
    from tenants.models import Church
    data = request.POST if request.method == "POST" else request.GET
    error, status = "", 200
    if request.method == "POST":
        church = church_or_404(data.get("church", ""))
        who = (data.get("raised_by") or "").strip()
        user_id = int(data["user"]) if data.get("user", "").isdecimal() else None
        try:
            contact = people.contact(church, user_id) if user_id else None
            case = cases.open_case(
                church, subject=data.get("subject"), body=data.get("body"),
                category=data.get("category"), priority=data.get("priority"),
                raised_by=contact[0] if contact else who,
                church_user_id=user_id if contact else None,
                email=contact[1] if contact else "",
                files=request.FILES.getlist("files"), staff=request.staff)
        except (cases.CaseError, people.PeopleError) as exc:
            error, status = str(exc), 400
        else:
            audit(request, "case.logged", church, str(case))
            return done(f"/console/cases/{case.pk}/", f"Logged as {case.number}. The church's "
                                                      f"treasurers see it under Help and support.")
    return page(request, "console/case_new.html", {
        "churches": Church.objects.using("control").filter(is_training=False)
        .exclude(status=Church.ARCHIVED).order_by("name"),
        "data": data, "error": error, "categories": SupportCase.CATEGORIES,
        "priorities": SupportCase.PRIORITIES}, "cases", status=status)


@staff_required
def case_detail(request, pk):
    case = _case_or_404(pk)
    here = f"/console/cases/{case.pk}/"
    if request.method == "POST":
        try:
            return _case_change(request, case, here)
        except cases.CaseError as exc:
            # not a redirect: what was typed stays in the box
            return _case_page(request, case, str(exc), 400)
    return _case_page(request, case)


def _case_page(request, case, error="", status=200):
    return page(request, "console/case.html", {
        "case": case, "church": case.church, "messages": cases.staff_messages(case),
        "late": case.pk in cases.late_ids([case]), "error": error,
        "draft": request.POST.get("body", ""),
        "team": StaffUser.objects.using("control").filter(
            Q(is_active=True) | Q(pk=case.assigned_to_id)),
        "categories": SupportCase.CATEGORIES, "priorities": SupportCase.PRIORITIES,
        "others": SupportCase.objects.using("control").filter(church=case.church)
        .exclude(pk=case.pk)[:6]}, "cases", status=status)


def _case_change(request, case, here):
    action = request.POST.get("action")
    files = request.FILES.getlist("files")
    body = request.POST.get("body")
    if action in ("reply", "solve_reply"):
        told = cases.staff_reply(case, request.staff, body, files,
                                 solved=action == "solve_reply")
        audit(request, "case.replied", case.church, str(case))
        text = "Reply sent" + (" and the case is solved." if action == "solve_reply" else ".")
        if not told:
            text += (" No email went out, so they will see it when they open Help and support."
                     if case.church_user_id and not case.from_signin else
                     " No email address is known, so let them know yourself.")
        return done(here, text)
    if action == "note":
        cases.note(case, request.staff, body, files)
        return done(here, "Note added. Only staff see it.")
    if action == "solve":
        cases.solve(case, request.staff)
        audit(request, "case.solved", case.church, str(case))
        return done(here, "Marked as solved.")
    if action == "reopen":
        cases.reopen(case, request.staff)
        return done(here, "Opened again.")
    if action == "details":
        who = request.POST.get("assigned_to", "")
        case.assigned_to = (StaffUser.objects.using("control").filter(
            pk=int(who), is_active=True).first() if who.isdecimal() else None)
        if request.POST.get("priority") in dict(SupportCase.PRIORITIES):
            case.priority = request.POST["priority"]
        if request.POST.get("category") in dict(SupportCase.CATEGORIES):
            case.category = request.POST["category"]
        case.save(using="control", update_fields=["assigned_to", "priority", "category"])
        return done(here, "Saved.")
    raise Http404


@staff_required
def case_file(request, pk):
    f = CaseFile.objects.using("control").filter(pk=pk).first()
    if f is None:
        raise Http404
    return cases.file_response(f)
