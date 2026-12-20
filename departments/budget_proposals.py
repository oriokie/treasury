"""Leader budget proposals (recommendation C2).

A leader drafts next year's budget for a fund they lead, line by line, and
submits it. A treasurer approves it, which writes the figures into the fund's
``Budget`` and budget lines, or returns it with a note. Every proposal is kept:
an approved one that a later revision replaces is marked superseded, so the
approved and revised versions can both be read.
"""
import datetime as dt
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from core import roles
from core.permissions import ReadAccessMixin, TreasurerRequiredMixin
from leaders.permissions import LeaderRequiredMixin, allowed_departments

from .models import Budget, BudgetLine, BudgetProposal, BudgetProposalLine

S = BudgetProposal.Status
MAX_LINES = 200


class ProposalError(ValueError):
    pass


# --- rules ---------------------------------------------------------------------

def _start_lines(dept, year):
    """What a new proposal starts from: the year's current budget lines (income
    and expenses) if it has some, else last year's, so a leader adjusts rather
    than retypes. Each item: (kind, name, category, amount, quarter, source, monthly)."""
    for y in (year, year - 1):
        b = (Budget.objects.filter(department=dept, year=y)
             .prefetch_related("lines", "income_lines").first())
        if b and (b.lines.exists() or b.income_lines.exists()):
            return ([("INCOME", ln.name, "", ln.amount, "", None, list(ln.monthly or []))
                     for ln in b.income_lines.all()]
                    + [("EXPENSE", ln.name, ln.category, ln.amount, ln.quarter,
                        ln.source_fund_id, list(ln.monthly or [])) for ln in b.lines.all()])
        if b and b.amount and y == year:
            return [("EXPENSE", "Total", "", b.amount, "", None, [])]
    return []


@transaction.atomic
def start(dept, year, user):
    """The leader's open proposal for this fund and year, or a new version."""
    open_one = BudgetProposal.objects.filter(
        department=dept, year=year, status__in=[S.DRAFT, S.RETURNED, S.SUBMITTED]).first()
    if open_one:
        return open_one
    v = (BudgetProposal.objects.filter(department=dept, year=year)
         .aggregate(v=Max("version"))["v"] or 0) + 1
    p = BudgetProposal.objects.create(department=dept, year=year, version=v, created_by=user)
    BudgetProposalLine.objects.bulk_create([
        BudgetProposalLine(proposal=p, kind=k, name=n, category=c or "", amount=a,
                           quarter=q or "", source_fund_id=src, monthly=m)
        for k, n, c, a, q, src, m in _start_lines(dept, year)])
    return p


def parse_lines(post):
    names, amounts = post.getlist("line_name"), post.getlist("line_amount")
    cats, quarters = post.getlist("line_category"), post.getlist("line_quarter")
    notes = post.getlist("line_note")
    sources = post.getlist("line_source")
    kinds = post.getlist("line_kind")
    whens = post.getlist("line_when")
    kept = post.getlist("line_months")
    filled = sum(1 for i, n in enumerate(names)
                 if (n or "").strip() or (amounts[i] if i < len(amounts) else "").strip())
    if filled > MAX_LINES:
        # Refuse rather than drop lines: save() replaces every line, so a
        # silent cut would lose budget items.
        raise ProposalError(f"A proposal can have at most {MAX_LINES} lines; this one "
                            f"has {filled}. Combine some lines and save again.")
    from .models import Department
    valid_sources = set(Department.objects.filter(
        pk__in=[x for x in sources if str(x).isdigit()]).values_list("pk", flat=True))
    rows = []
    for i, name in enumerate(names):
        name = (name or "").strip()[:120]
        raw = (amounts[i] if i < len(amounts) else "").replace(",", "").strip()
        if not name and not raw:
            continue
        try:
            amt = Decimal(raw or "0")
        except InvalidOperation:
            raise ProposalError(f"“{raw}” on line {i + 1} is not an amount.")
        if amt < 0 or amt >= Decimal("1e11"):
            raise ProposalError(f"Line {i + 1}: the amount must be zero or more.")
        if not name:
            raise ProposalError(f"Line {i + 1} needs a name.")
        kind = "INCOME" if (kinds[i] if i < len(kinds) else "").upper() == "INCOME" else "EXPENSE"
        line = BudgetProposalLine(
            kind=kind, name=name, amount=amt.quantize(Decimal("0.01")),
            category=(cats[i] if i < len(cats) else "")[:14] if kind == "EXPENSE" else "",
            quarter=(quarters[i] if i < len(quarters) else "")[:2],
            note=(notes[i] if i < len(notes) else "")[:200],
            source_fund_id=(int(sources[i]) if kind == "EXPENSE" and i < len(sources)
                            and str(sources[i]).isdigit()
                            and int(sources[i]) in valid_sources else None))
        keep = None
        raw_keep = kept[i] if i < len(kept) else ""
        if raw_keep:
            try:
                keep = [Decimal(x) for x in raw_keep.split(",")]
                keep = keep if len(keep) == 12 else None
            except InvalidOperation:
                keep = None
        apply_when(line, whens[i] if i < len(whens) else None, keep=keep)
        rows.append(line)
    return rows


def when_value(ln):
    """The "When" choice a proposal line shows: "" (spread over the year),
    "Q1".."Q4", "M1".."M12" (one month), or "KEEP" (months set elsewhere,
    e.g. copied from the budget, which are kept as they are)."""
    if ln is None:
        return ""
    vals = ln.month_amounts() if ln.is_phased else None
    if vals:
        nz = [i for i, v in enumerate(vals) if v]
        if len(nz) == 1:
            return f"M{nz[0] + 1}"
        return "KEEP"
    return ln.quarter or ""


def apply_when(line, when, keep=None):
    """Set a proposal line's timing from its "When" choice."""
    if when is None:          # an older form with a quarter field only
        return line
    w = when.upper()
    if w.startswith("M") and w[1:].isdigit() and 1 <= int(w[1:]) <= 12:
        months = [Decimal(0)] * 12
        months[int(w[1:]) - 1] = line.amount
        line.set_months(months)
    elif w in ("Q1", "Q2", "Q3", "Q4"):
        line.quarter = w
        line.monthly = []
    elif w == "KEEP" and keep:
        # months kept from before, scaled to the amount the leader typed
        old = [Decimal(str(v)) for v in keep]
        tot = sum(old, Decimal(0))
        if tot and tot != line.amount:
            amt = line.amount
            scaled = [(v * amt / tot).quantize(Decimal("0.01")) for v in old]
            scaled[max(range(12), key=lambda i: old[i])] += amt - sum(scaled, Decimal(0))
            line.set_months(scaled)
        else:
            line.monthly = [str(v) for v in old]
    elif w == "KEEP":
        line.monthly = []
    else:
        line.quarter = ""
        line.monthly = []
    return line


def _locked(p):
    """The proposal re-read under a row lock. Every change of state goes
    through here, so a leader's recall or edit and a treasurer's approval
    can't interleave: the second waits, then sees the first one's result."""
    fresh = BudgetProposal.objects.select_for_update().get(pk=p.pk)
    p.status = fresh.status
    return fresh


@transaction.atomic
def save(p, rows, note=None):
    p = _locked(p)
    if not p.editable:
        raise ProposalError("This proposal can't be changed now.")
    p.lines.all().delete()
    for r in rows:
        r.proposal = p
    BudgetProposalLine.objects.bulk_create(rows)
    if note is not None:
        p.note = note
        p.save(update_fields=["note"])


@transaction.atomic
def submit(p):
    p = _locked(p)
    if not p.editable:
        raise ProposalError("This proposal can't be submitted now.")
    if not p.lines.filter(amount__gt=0).exists():
        raise ProposalError("Add at least one line with an amount before submitting.")
    p.status = S.SUBMITTED
    p.submitted_at = timezone.now()
    p.save()
    from core.services.notifications import notify
    notify("APPROVAL", f"Budget proposal for {p.department.name} {p.year} "
                       f"(v{p.version}, {p.total:,.2f}) from "
                       f"{p.created_by.get_full_name() or p.created_by.username}",
           link=reverse("budget_proposal_detail", args=[p.pk]))


@transaction.atomic
def recall(p):
    """The leader takes a submitted proposal back to change it."""
    p = _locked(p)
    if p.status != S.SUBMITTED:
        raise ProposalError("Only a submitted proposal can be taken back.")
    p.status = S.DRAFT
    p.save()


def _tell(p, message):
    from core.services.notifications import tell_user
    tell_user(p.created_by, message, link=reverse("leader_budget_proposal", args=[p.pk]),
              kind="BUDGET")


@transaction.atomic
def return_proposal(p, user, note):
    p = _locked(p)
    note = (note or "").strip()
    if not note:
        raise ProposalError("Say what needs changing, so the leader can fix it.")
    if p.status != S.SUBMITTED:
        raise ProposalError("Only a submitted proposal can be returned.")
    p.status, p.decided_by, p.decided_at = S.RETURNED, user, timezone.now()
    p.decision_note = note[:300]
    p.save()
    _tell(p, f"Your {p.year} budget for {p.department.name} was returned: {note}")


@transaction.atomic
def approve(p, user, note=""):
    from core.models import YearEndClose
    p = _locked(p)
    if p.status != S.SUBMITTED:
        raise ProposalError("Only a submitted proposal can be approved.")
    if p.created_by_id == user.pk:
        raise ProposalError("You can't approve a budget you proposed yourself.")
    if YearEndClose.objects.filter(year=p.year).exists():
        raise ProposalError(f"{p.year} has been closed; its budget can't change.")
    budget, _ = Budget.objects.select_for_update().get_or_create(
        year=p.year, department=p.department)
    p.replaced_total = budget.lines_total or budget.amount or Decimal(0)
    before = (budget.income_total, budget.lines_total)
    # The budget's own lines are replaced by the proposal's. Nothing else
    # points at them, and their history is kept by simple_history.
    budget.lines.all().delete()
    lines = list(p.lines.all())
    BudgetLine.objects.bulk_create([
        BudgetLine(budget=budget, name=ln.name, category=ln.category, amount=ln.amount,
                   quarter=ln.quarter, source_fund_id=ln.source_fund_id,
                   monthly=list(ln.monthly or []))
        for ln in lines if ln.kind != "INCOME"])
    # Projected income is replaced only when the proposal carries income lines,
    # so a proposal drafted before income existed doesn't wipe the budget's.
    income = [ln for ln in lines if ln.kind == "INCOME"]
    if income:
        from .models import BudgetIncomeLine
        budget.income_lines.all().delete()
        BudgetIncomeLine.objects.bulk_create([
            BudgetIncomeLine(budget=budget, name=ln.name, amount=ln.amount, note=ln.note,
                             # income lines have no quarter field, so a quarter
                             # chosen on the proposal is written out as months
                             monthly=([str(v) for v in ln.month_amounts()]
                                      if (ln.is_phased or ln.quarter) else []))
            for ln in income])
    budget.amount = p.total
    budget.note = f"From budget proposal v{p.version}"[:200]
    budget.save()
    from .models import BudgetRevision, BudgetYear
    if BudgetYear.objects.filter(year=p.year, status=BudgetYear.Status.APPROVED).exists():
        BudgetRevision.objects.create(
            year=p.year, department=p.department, created_by=user,
            change=f"Approved {p.department.name}'s budget proposal v{p.version}"[:300],
            reason=(note or p.note or "Leader's budget proposal")[:300],
            income_delta=budget.income_total - before[0],
            expense_delta=budget.lines_total - before[1])
    (BudgetProposal.objects.filter(department=p.department, year=p.year, status=S.APPROVED)
     .exclude(pk=p.pk).update(status=S.SUPERSEDED))
    p.status, p.decided_by, p.decided_at = S.APPROVED, user, timezone.now()
    p.decision_note = (note or "")[:300]
    p.save()
    _tell(p, f"Your {p.year} budget for {p.department.name} ({p.total:,.2f}) was approved.")


# --- leader screens --------------------------------------------------------------

def _years():
    y = dt.date.today().year
    return [y + 1, y]


class LeaderBudgetProposalsView(LeaderRequiredMixin, TemplateView):
    template_name = "leaders/budget_proposals.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        depts = allowed_departments(self.request.user).order_by("name")
        ctx["departments"] = depts
        ctx["years"] = _years()
        ctx["proposals"] = (BudgetProposal.objects.filter(department__in=depts)
                            .select_related("department").prefetch_related("lines")[:100])
        return ctx

    def post(self, request):
        dept = allowed_departments(request.user).filter(pk=request.POST.get("department")).first()
        try:
            year = int(request.POST.get("year") or 0)
        except ValueError:
            year = 0
        if not dept or year not in _years():
            messages.error(request, "Pick one of your funds and a year.")
            return redirect("leader_budget_proposals")
        p = start(dept, year, request.user)
        return redirect("leader_budget_proposal", pk=p.pk)


class LeaderBudgetProposalView(LeaderRequiredMixin, TemplateView):
    template_name = "leaders/budget_proposal.html"

    def _p(self):
        p = get_object_or_404(BudgetProposal.objects.select_related("department"),
                              pk=self.kwargs["pk"])
        if not allowed_departments(self.request.user).filter(pk=p.department_id).exists():
            from django.http import Http404
            raise Http404
        return p

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        p = self._p()
        from cashbook.models import Expense
        from .models import MONTHS_SHORT
        lines = list(p.lines.all())
        for ln in lines:
            ln.when = when_value(ln)
            ln.kept = ",".join(str(v) for v in ln.month_amounts()) if ln.when == "KEEP" else ""
        ctx.update({"p": p, "lines": lines,
                    "categories": Expense.Category.choices,
                    "quarters": BudgetLine._meta.get_field("quarter").choices,
                    "month_choices": [(f"M{i + 1}", m) for i, m in enumerate(MONTHS_SHORT)],
                    "current": Budget.objects.filter(department=p.department, year=p.year).first(),
                    "versions": BudgetProposal.objects.filter(
                        department=p.department, year=p.year).exclude(pk=p.pk)})
        return ctx

    def post(self, request, pk):
        p = self._p()
        action = request.POST.get("action")
        try:
            if action in ("save", "submit"):
                save(p, parse_lines(request.POST), note=request.POST.get("note", "")[:2000])
                if action == "submit":
                    submit(p)
                    messages.success(request, "Sent to the treasurer for approval.")
                else:
                    messages.success(request, "Draft saved.")
            elif action == "recall":
                recall(p)
                messages.success(request, "Taken back. You can change it and submit again.")
            elif action == "revise":
                if p.status not in (S.APPROVED, S.SUPERSEDED):
                    raise ProposalError("Only an approved budget can be revised.")
                # a new draft starts from the approved figures
                new = start(p.department, p.year, request.user)
                return redirect("leader_budget_proposal", pk=new.pk)
            else:
                messages.error(request, "Unknown action.")
        except ProposalError as exc:
            messages.error(request, str(exc))
        return redirect("leader_budget_proposal", pk=p.pk)


# --- treasurer screens -----------------------------------------------------------

class BudgetProposalListView(ReadAccessMixin, TemplateView):
    template_name = "departments/budget_proposals.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        status = self.request.GET.get("status") or S.SUBMITTED
        qs = BudgetProposal.objects.select_related("department", "created_by") \
            .prefetch_related("lines")
        if status in S.values:
            qs = qs.filter(status=status)
        ctx.update({"page": Paginator(qs, 50).get_page(self.request.GET.get("page")),
                    "status": status, "statuses": S.choices})
        return ctx


class BudgetProposalDetailView(ReadAccessMixin, TemplateView):
    template_name = "departments/budget_proposal_detail.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        p = get_object_or_404(BudgetProposal.objects.select_related(
            "department", "created_by", "decided_by"), pk=self.kwargs["pk"])
        current = Budget.objects.filter(department=p.department, year=p.year) \
            .prefetch_related("lines").first()
        prior = Budget.objects.filter(department=p.department, year=p.year - 1) \
            .prefetch_related("lines").first()
        prior_by_name = {ln.name.strip().lower(): ln.amount for ln in prior.lines.all()} \
            if prior else {}
        lines = list(p.lines.all())
        for ln in lines:
            ln.prior = prior_by_name.get(ln.name.strip().lower())
        ctx.update({
            "p": p, "lines": lines, "current": current, "prior": prior,
            "current_total": (current.lines_total or current.amount) if current else None,
            "prior_total": (prior.lines_total or prior.amount) if prior else None,
            "versions": BudgetProposal.objects.filter(department=p.department, year=p.year)
            .exclude(pk=p.pk),
            "can_act": roles.can_approve(self.request.user),
            "own": p.created_by_id == self.request.user.pk,
        })
        return ctx


class BudgetProposalActionView(TreasurerRequiredMixin, View):
    right = "manage_budgets"
    def post(self, request, pk):
        p = get_object_or_404(BudgetProposal, pk=pk)
        action = request.POST.get("action")
        try:
            if action == "approve":
                approve(p, request.user, request.POST.get("note", ""))
                messages.success(request, f"Approved. {p.department.name}'s {p.year} budget "
                                          f"is now {p.total:,.2f}.")
            elif action == "return":
                return_proposal(p, request.user, request.POST.get("note", ""))
                messages.success(request, "Returned to the leader with your note.")
            else:
                messages.error(request, "Unknown action.")
        except ProposalError as exc:
            messages.error(request, str(exc))
        return redirect("budget_proposal_detail", pk=p.pk)
