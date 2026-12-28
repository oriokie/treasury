from django.contrib import messages
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import ListView, CreateView, UpdateView, DeleteView

from core.permissions import ReadAccessMixin, TreasurerRequiredMixin
from .forms import DepartmentForm, DevelopmentGroupForm
from .models import Department, DevelopmentGroup


class DepartmentListView(ReadAccessMixin, ListView):
    model = Department
    template_name = "departments/list.html"
    context_object_name = "departments"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # the main list shows only ACTIVE funds; closed/archived ones live on the
        # historical accounts page
        tops = (Department.objects.filter(parent__isnull=True,
                status=Department.Status.ACTIVE).prefetch_related("subgroups"))
        dev_groups = DevelopmentGroup.objects.all()
        development = next((d for d in tops if d.name.casefold() == "development"), None)
        if not development:
            development = next((d for d in tops if d.category == Department.Category.DEVELOPMENT), None)
        tree = []
        for f in tops:
            subs = [s for s in f.subgroups.all() if s.status == Department.Status.ACTIVE]
            node = {"fund": f, "subs": subs, "dev_groups": []}
            if f == development:
                node["development"] = True
                node["dev_groups"] = list(dev_groups)
            tree.append(node)
        ctx["fund_tree"] = tree
        ctx["dev_groups"] = dev_groups
        ctx["closed_count"] = Department.objects.exclude(
            status=Department.Status.ACTIVE).count()
        from giving.models import SplitFund
        ctx["split_funds"] = SplitFund.objects.prefetch_related("components__department")
        return ctx


class DepartmentCreateView(TreasurerRequiredMixin, CreateView):
    right = "manage_funds"
    model = Department
    form_class = DepartmentForm
    template_name = "departments/form.html"
    success_url = reverse_lazy("department_list")

    def form_valid(self, form):
        messages.success(self.request, "Fund created.")
        return super().form_valid(form)


class DepartmentUpdateView(TreasurerRequiredMixin, UpdateView):
    right = "manage_funds"
    model = Department
    form_class = DepartmentForm
    template_name = "departments/form.html"
    success_url = reverse_lazy("department_list")

    def form_valid(self, form):
        messages.success(self.request, "Fund updated.")
        return super().form_valid(form)


# ---- Development groups (CRUD) ----
class DevGroupCreateView(TreasurerRequiredMixin, CreateView):
    model = DevelopmentGroup
    form_class = DevelopmentGroupForm
    template_name = "departments/dev_group_form.html"
    success_url = reverse_lazy("department_list")

    def form_valid(self, form):
        messages.success(self.request, "Development group created.")
        return super().form_valid(form)


class DevGroupUpdateView(TreasurerRequiredMixin, UpdateView):
    model = DevelopmentGroup
    form_class = DevelopmentGroupForm
    template_name = "departments/dev_group_form.html"
    success_url = reverse_lazy("department_list")

    def form_valid(self, form):
        messages.success(self.request, "Development group updated.")
        return super().form_valid(form)


class DevGroupDeleteView(TreasurerRequiredMixin, DeleteView):
    model = DevelopmentGroup
    template_name = "departments/dev_group_confirm_delete.html"
    success_url = reverse_lazy("department_list")

    http_method_names = ["get", "head", "post", "options"]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        group = self.object
        ctx["links"] = {
            "Transactions": group.transactions.count(),
            "Members": group.members.count(),
            "Envelope lines": group.envelope_lines.count(),
            "Batch rows": group.envelopebatchrow_set.count(),
            "Leader contacts": group.fund_leader_contacts.count(),
        }
        return ctx

    def form_valid(self, form):
        action = self.request.POST.get("action")
        if action == "deactivate":
            self.object.active = False
            self.object.save(update_fields=["active"])
            messages.success(self.request, "Group deactivated. Existing links are preserved.")
            return redirect(self.success_url)
        if action != "delete" or self.request.POST.get("confirm") != "yes":
            messages.error(self.request, "Confirm permanent deletion or choose Cancel.")
            return redirect(self.request.path)
        messages.success(self.request, "Development group deleted.")
        return super().form_valid(form)


import datetime as _dt
from decimal import Decimal, InvalidOperation
from django.db import transaction as db_tx
from django.shortcuts import render, redirect
from django.views import View


def _plan_totals(budget):
    """(projected income, planned expenses) for one fund's budget. Expenses are
    the breakdown lines, or the headline figure when there are none."""
    budget.refresh_from_db(fields=["amount"])
    return (Decimal(budget.income_total or 0),
            Decimal(budget.lines_total or budget.amount or 0))


def _approved_year(year):
    from .models import BudgetYear
    return BudgetYear.objects.filter(year=year, status=BudgetYear.Status.APPROVED).first()


def _record_import_revisions(request, year, befores, reason, label):
    """After an import into an approved year, list each fund whose figures
    changed as a revision, with the reason given."""
    from .models import Budget, BudgetRevision
    for bid, before in befores.items():
        b = Budget.objects.select_related("department").get(pk=bid)
        after = _plan_totals(b)
        if after != before:
            BudgetRevision.objects.create(
                year=year, department=b.department, reason=reason[:300],
                change=f"{label}: income {before[0]:,.2f} \u2192 {after[0]:,.2f}, "
                       f"expenses {before[1]:,.2f} \u2192 {after[1]:,.2f}"[:300],
                income_delta=after[0] - before[0], expense_delta=after[1] - before[1],
                created_by=request.user if request.user.is_authenticated else None)


def months_from_post(post, prefix=""):
    """Read when a budget line's money falls from the add/edit form.

    ``schedule`` is one of: ``once`` (the whole amount in ``month``),
    ``monthly`` (the amount in every month), ``quarterly`` (the amount four
    times, starting in ``month``), ``spread`` (the amount shared over the
    year) or ``custom`` (twelve amounts ``m1``..``m12``). Returns twelve
    Decimals, January first.
    """
    from .models import spread_evenly

    def dec(v):
        try:
            return Decimal(str(v).replace(",", "").strip() or "0")
        except (InvalidOperation, AttributeError):
            return Decimal(0)

    sched = (post.get(prefix + "schedule") or "spread").lower()
    amount = dec(post.get(prefix + "amount"))
    try:
        month = min(max(int(post.get(prefix + "month") or 1), 1), 12) - 1
    except (TypeError, ValueError):
        month = 0
    months = [Decimal(0)] * 12
    if sched == "once":
        months[month] = amount
    elif sched == "monthly":
        months = [amount] * 12
    elif sched == "quarterly":
        for k in range(4):
            months[(month % 3) + 3 * k] = amount
    elif sched == "custom":
        months = [dec(post.get(f"{prefix}m{i}")) for i in range(1, 13)]
    else:
        months = spread_evenly(amount)
    return months


def _budget_home(dept):
    """The fund ``dept`` is budgeted in, or None when it has its own budget.
    Sub-accounts are budgeted in their parent; a fund with "Budget under" set
    is budgeted in that fund."""
    if dept.parent_id:
        top = dept.parent
        return Department.objects.get(pk=top.budget_under_id) if top.budget_under_id else top
    if dept.budget_under_id:
        return dept.budget_under
    return None


def _budget_members(dept):
    """Ids of every fund counted in ``dept``'s budget, ``dept`` included."""
    from .models import budget_owner_map
    return [i for i, o in budget_owner_map().items() if o == dept.id] or [dept.id]


class BudgetView(TreasurerRequiredMixin, View):
    """Annual budgeting: each fund's plan for the year at a glance — brought
    forward, projected income, projected expenses and the balance it is
    expected to close on — with a link to each fund's breakdown.

    The founding balance is not shown here. It is a one-time setup figure (what
    a fund held on the day the church started using this system), not part of
    a year's budget, and it lives on the fund's own edit form. The B/F column
    here is the DERIVED opening for the year: founding + every movement before
    1 January, the same figure every report brings forward.
    """
    right = "manage_budgets"
    template_name = "departments/budget.html"

    def _ordered(self):
        """Budgets are made for top-level funds only. A sub-account is counted
        in its parent, and a fund set to "Budget under" another fund is counted
        in that fund, so neither gets a row of its own."""
        from collections import defaultdict
        kids = defaultdict(list)
        folded = defaultdict(list)
        tops = []
        for d in Department.objects.filter(active=True).select_related("parent"):
            if d.parent_id:
                kids[d.parent_id].append(d)
            elif d.budget_under_id:
                folded[d.budget_under_id].append(d)
            else:
                tops.append(d)
        return [{"d": t, "sub_count": len(kids.get(t.id, [])),
                 "folded": sorted(folded.get(t.id, []), key=lambda x: x.name)}
                for t in sorted(tops, key=lambda x: x.name)]

    def get(self, request):
        from reports.services.budget_plan import fund_plan
        from .models import BudgetYear

        try:
            year = int(request.GET.get("year") or _dt.date.today().year)
        except (TypeError, ValueError):
            year = _dt.date.today().year
        plan = fund_plan(year)
        by_id = {r["dept"].id: r for r in plan["rows"]}
        rows = self._ordered()
        zero = Decimal(0)
        any_support = False
        for r in rows:
            p = by_id.get(r["d"].id)
            r["opening_derived"] = p["bf"] if p else zero
            r["income"] = p["income_total"] if p else zero
            r["budget"] = p["expense_total"] if p else zero
            r["support"] = p["net_support"] if p else zero
            r["balance"] = p["balance"] if p else r["opening_derived"]
            r["has_plan"] = bool(p and p["has_budget"])
            any_support = any_support or bool(r["support"])
        totals = {
            "bf": sum((r["opening_derived"] for r in rows), zero),
            "income": sum((r["income"] for r in rows), zero),
            "budget": sum((r["budget"] for r in rows), zero),
            "support": sum((r["support"] for r in rows), zero),
            "balance": sum((r["balance"] for r in rows), zero),
        }
        negatives = [r for r in rows if r["has_plan"] and r["balance"] < 0]
        by = BudgetYear.objects.filter(year=year).first()
        from .budget_accounts import account_sections, locked
        display = account_sections(year, rows, "d", ("opening_derived", "income", "budget", "support", "balance"))
        return render(request, self.template_name, {
            "budget_rows": display, "accounts_locked": locked(year),
            "rows": rows, "year": year, "totals": totals,
            "any_support": any_support, "negatives": negatives,
            "budget_year": by,
            "years": range(_dt.date.today().year + 1, _dt.date.today().year - 5, -1)})


class BudgetLinesView(TreasurerRequiredMixin, View):
    """Manage one fund's annual budget: its projected income lines and its
    planned expense lines, each with the months the money falls in."""
    right = "manage_budgets"
    template_name = "departments/budget_lines.html"

    def get(self, request, pk):
        from .models import Budget, BudgetLine, BudgetYear, MONTHS_SHORT, lcb_fund
        from cashbook.models import Expense
        from django.shortcuts import get_object_or_404
        from reports.services.balances import brought_forward_map
        dept = get_object_or_404(Department, pk=pk)
        try:
            year = int(request.GET.get("year") or _dt.date.today().year)
        except (TypeError, ValueError):
            year = _dt.date.today().year
        home = _budget_home(dept)
        if home is not None:
            messages.info(request, f"{dept.name} is budgeted as part of {home.name}, "
                                   f"so its plan is made here.")
            return redirect(f"{reverse_lazy('budget_lines', args=[home.id])}?year={year}")
        budget, _ = Budget.objects.get_or_create(year=year, department=dept)
        # funds counted in this one: its sub-accounts, and funds budgeted under it
        members = _budget_members(dept)
        folded_budgets = list(Budget.objects.filter(year=year, department_id__in=members)
                              .exclude(department=dept).select_related("department")
                              .prefetch_related("lines", "income_lines"))
        folded_income = [ln for b in folded_budgets for ln in b.income_lines.all()]
        folded_expense = [ln for b in folded_budgets for ln in b.lines.all()]
        lcb = lcb_fund()
        other_funds = Department.objects.filter(active=True).exclude(pk=dept.id)
        if lcb:
            other_funds = other_funds.exclude(pk=lcb.id)
        prior = Budget.objects.filter(year=year - 1, department=dept).first()
        lines = list(budget.lines.select_related("source_fund").all())
        income_lines = list(budget.income_lines.all())
        zero = Decimal(0)

        def month_totals(items):
            t = [zero] * 12
            for ln in items:
                t = [a + b for a, b in zip(t, ln.month_amounts())]
            return t

        inc_m = month_totals(income_lines + folded_income)
        exp_m = month_totals(lines + folded_expense)
        bf = sum(brought_forward_map(members, _dt.date(year, 1, 1)).values(), zero)
        # support this fund gives to other funds' lines (they spend, it pays)
        from .models import BudgetLine as _BL
        support_out = sum((ln.amount for ln in _BL.objects.filter(
            budget__year=year, source_fund_id__in=members)
            .exclude(budget__department_id__in=members)), zero)
        support_in = sum((ln.amount for ln in lines + folded_expense
                          if ln.source_fund_id and ln.source_fund_id not in members), zero)
        income_total = sum(inc_m, zero)
        expense_total = sum(exp_m, zero)
        by = BudgetYear.objects.filter(year=year).first()
        return render(request, self.template_name, {
            "dept": dept, "year": year, "budget": budget,
            "lines": lines, "income_lines": income_lines,
            "categories": Expense.Category.choices,
            "quarters": BudgetLine._meta.get_field("quarter").choices,
            "lcb": lcb, "other_funds": other_funds.order_by("name"),
            "prior_year": year - 1,
            "prior_total": (prior.lines_total if prior else None),
            "prior_income_total": (prior.income_total if prior else None),
            "prior_has_lines": bool(prior and (prior.lines.exists()
                                               or prior.income_lines.exists())),
            "months": MONTHS_SHORT,
            "month_rows": [{"m": MONTHS_SHORT[i], "inc": inc_m[i], "exp": exp_m[i]}
                           for i in range(12)],
            "income_total": income_total, "expense_total": expense_total,
            "bf": bf, "support_in": support_in, "support_out": support_out,
            "balance": bf + income_total - expense_total + support_in - support_out,
            "budget_year": by,
            "needs_reason": bool(by and by.is_approved),
            "folded_budgets": [b for b in folded_budgets
                               if b.lines.all() or b.income_lines.all() or b.amount],
            "member_funds": Department.objects.filter(id__in=members)
                            .exclude(pk=dept.id).order_by("name"),
            "years": range(_dt.date.today().year + 1, _dt.date.today().year - 5, -1),
        })

    def post(self, request, pk):
        from .models import Budget, BudgetLine, BudgetIncomeLine, BudgetYear
        from django.shortcuts import get_object_or_404
        dept = get_object_or_404(Department, pk=pk)
        try:
            year = int(request.POST.get("year") or _dt.date.today().year)
        except (TypeError, ValueError):
            year = _dt.date.today().year
        back = f"{reverse_lazy('budget_lines', args=[dept.id])}?year={year}"
        home = _budget_home(dept)
        if home is not None:
            messages.error(request, f"{dept.name} is budgeted as part of {home.name}. "
                                    f"Add its lines on {home.name}'s budget.")
            return redirect(f"{reverse_lazy('budget_lines', args=[home.id])}?year={year}")
        budget, _ = Budget.objects.get_or_create(year=year, department=dept)
        action = request.POST.get("action")
        by = BudgetYear.objects.filter(year=year).first()
        reason = (request.POST.get("reason") or "").strip()
        if by and by.is_approved and action in ("add", "delete", "edit", "copy_prior") \
                and not reason:
            messages.error(request, f"The {year} budget has been approved by the board. "
                                    "Say why it is changing, so the revision is on record.")
            return redirect(back)
        before = _plan_totals(budget)
        change = ""
        kind = request.POST.get("kind") or "expense"
        if action == "add":
            name = (request.POST.get("name") or "").strip()
            months = months_from_post(request.POST)
            if not name:
                messages.error(request, "Give the line a name.")
                return redirect(back)
            if not any(months):
                messages.error(request, "Enter an amount for the line.")
                return redirect(back)
            if kind == "income":
                ln = BudgetIncomeLine(budget=budget, name=name,
                                      note=(request.POST.get("note") or "")[:200])
            else:
                src_id = request.POST.get("source_fund") or None
                source = Department.objects.filter(pk=src_id).first() if src_id else None
                ln = BudgetLine(budget=budget, name=name,
                                category=request.POST.get("category", ""),
                                source_fund=source)
            ln.set_months(months)
            ln.save()
            change = f"Added {kind} line \u201c{name}\u201d ({ln.amount:,.2f})"
            messages.success(request, f"Added {kind} line \u201c{name}\u201d.")
        elif action == "edit":
            model = BudgetIncomeLine if kind == "income" else BudgetLine
            ln = model.objects.filter(pk=request.POST.get("line"), budget=budget).first()
            if ln:
                old = ln.amount
                ln.set_months(months_from_post(request.POST))
                name = (request.POST.get("name") or "").strip()
                if name:
                    ln.name = name[:120]
                ln.save()
                change = (f"Changed {kind} line \u201c{ln.name}\u201d from "
                          f"{old:,.2f} to {ln.amount:,.2f}")
                messages.success(request, f"Updated \u201c{ln.name}\u201d.")
        elif action == "delete":
            model = BudgetIncomeLine if kind == "income" else BudgetLine
            ln = model.objects.filter(pk=request.POST.get("line"), budget=budget).first()
            if ln:
                change = f"Removed {kind} line \u201c{ln.name}\u201d ({ln.amount:,.2f})"
                ln.delete()
                messages.success(request, "Budget line removed.")
        elif action == "copy_prior":
            prior = Budget.objects.filter(year=year - 1, department=dept).first()
            if prior and (prior.lines.exists() or prior.income_lines.exists()):
                n = 0
                for ln in prior.lines.all():
                    BudgetLine.objects.create(budget=budget, name=ln.name,
                        category=ln.category, amount=ln.amount, source_fund=ln.source_fund,
                        quarter=ln.quarter, monthly=list(ln.monthly or []))
                    n += 1
                for ln in prior.income_lines.all():
                    BudgetIncomeLine.objects.create(budget=budget, name=ln.name,
                        amount=ln.amount, note=ln.note, monthly=list(ln.monthly or []))
                    n += 1
                change = f"Copied {n} line(s) from {year - 1}"
                messages.success(request, f"Copied {n} line(s) from {year - 1}. "
                                          f"Adjust the amounts as needed.")
            else:
                messages.info(request, f"No {year - 1} breakdown to copy from.")
        elif action == "adopt_folded":
            # bring lines planned on sub-accounts / funds budgeted here onto
            # this fund's own budget. Totals don't change, so no revision.
            from .models import spread_evenly

            def headline_as_line(b, name):
                # a planned total with no expense lines must survive the move
                if b.amount and not b.lines.exists():
                    BudgetLine.objects.create(budget=budget, name=name, amount=b.amount,
                        monthly=[str(v) for v in spread_evenly(b.amount)])
                    return 1
                return 0

            members = _budget_members(dept)
            n = headline_as_line(budget, f"{dept.name} (planned total)")
            for b in Budget.objects.filter(year=year, department_id__in=members
                                           ).exclude(pk=budget.pk):
                n += headline_as_line(b, f"{b.department.name} (planned total)")
                n += b.lines.update(budget=budget) + b.income_lines.update(budget=budget)
                if b.amount:
                    b.amount = Decimal(0)
                    b.save(update_fields=["amount"])
            kind = "expense"
            messages.success(request, f"Moved {n} line(s) onto {dept.name}'s budget.")
        # Keep the headline Budget amount in step with the expense breakdown —
        # but only when expenses changed: a budget held as a headline figure
        # alone must not drop to zero because an income line was added.
        if kind != "income" or action == "copy_prior":
            if budget.lines.exists() or action in ("delete", "edit"):
                budget.amount = budget.lines_total
                budget.save(update_fields=["amount"])
        if change and by and by.is_approved:
            from .models import BudgetRevision
            after = _plan_totals(budget)
            BudgetRevision.objects.create(
                year=year, department=dept, change=change[:300], reason=reason[:300],
                income_delta=after[0] - before[0], expense_delta=after[1] - before[1],
                created_by=request.user if request.user.is_authenticated else None)
        return redirect(back)


DEFAULT_BUDGET_TEXT = {
    "introduction": ("A budget sets the church's financial targets and guidelines for the year. "
                     "It guides how money is raised and spent, and lets the board measure "
                     "progress during the year."),
    "objectives": "\n".join([
        "Allocate resources in a structured way, in line with the church's goals",
        "Forecast income and expenses for each fund",
        "Predict cash flows month by month",
        "Strengthen financial control and accountability",
        "Measure performance against the plan during the year"]),
    "funding_sources": "\n".join([
        "Tithes and offerings", "Local Church Budget offering", "Special collections",
        "Departmental funds", "Donations", "Resource mobilization"]),
    "closing_note": ("The church board will review performance against this budget at "
                     "regular intervals during the year."),
}


class BudgetYearView(TreasurerRequiredMixin, View):
    """One year's budget as a document: its introduction, objectives, sources
    of funding and committee; the checks to clear before approval; board
    approval; and the revisions made since."""
    right = "manage_budgets"
    template_name = "departments/budget_year.html"
    TEXT_FIELDS = ("introduction", "objectives", "funding_sources", "committee",
                   "closing_note")

    def _get(self, year):
        from .models import BudgetYear
        by = BudgetYear.objects.filter(year=year).first()
        if by is None:
            prior = BudgetYear.objects.filter(year__lt=year).order_by("-year").first()
            by = BudgetYear(year=year)
            for f in self.TEXT_FIELDS:
                setattr(by, f, getattr(prior, f, "") if prior else DEFAULT_BUDGET_TEXT.get(f, ""))
        return by

    def get(self, request, year):
        from .models import BudgetRevision
        from reports.services.budget_plan import fund_plan, plan_checks
        by = self._get(year)
        plan = fund_plan(year)
        revisions = list(BudgetRevision.objects.filter(year=year)
                         .select_related("department", "created_by"))
        zero = Decimal(0)
        approved = (by.baseline or {}).get("totals", {})
        return render(request, self.template_name, {
            "by": by, "year": year, "plan": plan, "checks": plan_checks(year, plan),
            "revisions": revisions,
            "rev_income": sum((r.income_delta for r in revisions), zero),
            "rev_expense": sum((r.expense_delta for r in revisions), zero),
            "approved_income": Decimal(approved["income"]) if approved.get("income") else None,
            "approved_expense": Decimal(approved["expense"]) if approved.get("expense") else None,
            "today": _dt.date.today(),
        })

    def post(self, request, year):
        from reports.services.budget_plan import fund_plan, baseline_snapshot
        by = self._get(year)
        action = request.POST.get("action") or "save"
        back = redirect("budget_year", year=year)
        if action == "save":
            for f in self.TEXT_FIELDS:
                if f in request.POST:
                    setattr(by, f, request.POST.get(f, "").strip())
            by.save()
            messages.success(request, f"Saved the {year} budget text.")
        elif action == "approve":
            if by.is_approved:
                messages.info(request, f"The {year} budget is already approved.")
                return back
            try:
                by.approved_on = _dt.date.fromisoformat(request.POST.get("approved_on") or "")
            except ValueError:
                by.approved_on = _dt.date.today()
            by.approval_ref = (request.POST.get("approval_ref") or "").strip()[:120]
            by.approved_by = request.user
            by.status = by.Status.APPROVED
            by.baseline = baseline_snapshot(fund_plan(year))
            by.save()
            messages.success(request, f"The {year} budget is marked as approved by the board. "
                                      "Its figures are kept as the approved baseline; later "
                                      "changes will ask for a reason.")
        elif action == "reopen":
            if not request.POST.get("confirm"):
                messages.error(request, "Tick the box to confirm reopening the budget as a draft.")
                return back
            by.status = by.Status.DRAFT
            by.save()
            messages.success(request, f"The {year} budget is a draft again. The approved figures "
                                      "are kept until it is approved again.")
        return back


# ---------------------------------------------------------------------------
# Bulk fund + budget import (items 6 & 7)
# ---------------------------------------------------------------------------
import difflib
from .models import Budget, BudgetLine


def _norm_fund(s):
    """Normalise a fund name for matching: uppercase, spaces for separators,
    collapse whitespace."""
    s = (s or "").upper().replace("_", " ").replace("-", " ").replace("/", " ")
    return " ".join(s.split())


def _match_department(name, depts):
    """Return (department or None, score). Tries exact normalised match first,
    then a couple of known synonyms, then fuzzy."""
    n = _norm_fund(name)
    by_norm = {_norm_fund(d.name): d for d in depts}
    if n in by_norm:
        return by_norm[n], 1.0
    # common singular/plural and abbreviation synonyms seen in this church's data
    synonyms = {
        "PATHFINDER": "PATHFINDERS", "CHILDREN": "CHILDREN MINISTRY",
        "MASTER GUIDE": "MASTER GUIDE", "TRUST FUND": "TRUST FUND",
        "LOCAL CHURCH BUDGET": "LCB LOCAL CHURCH BUDGET",
        "ASAM": "ADVENTIST SINGLE ADULT MINISTRIES",
        "APM": "ADVENTIST POSSIBILITY MINISTRY",
    }
    if n in synonyms and _norm_fund(synonyms[n]) in by_norm:
        return by_norm[_norm_fund(synonyms[n])], 0.95
    close = difflib.get_close_matches(n, list(by_norm), n=1, cutoff=0.84)
    if close:
        return by_norm[close[0]], 0.85
    return None, 0.0


class BulkFundImportView(TreasurerRequiredMixin, View):
    """Two-step wizard: upload a fund/budget spreadsheet, review how each row maps
    to an existing department (creating new funds or sub-groups where needed),
    then apply — writing the per-year Budget and optional monthly breakdown.

    Step 1 (GET): show the upload form.
    Step 1 (POST file): parse, match each fund, stash a plan in the session, show
                        the review/mapping table with a prompt for unmatched funds.
    Step 2 (POST apply): create departments as chosen and write budgets.
    """
    right = "manage_funds"
    template_name = "departments/bulk_import.html"

    MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
              "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

    def get(self, request):
        return render(request, self.template_name, {"stage": "upload"})

    def post(self, request):
        if request.POST.get("apply_lines"):
            return _bulk_apply_line_items(self, request)
        if request.POST.get("apply"):
            return self._apply(request)
        return self._parse(request)

    # ---- step 1: parse the file and build a mapping plan ----
    def _parse(self, request):
        import openpyxl
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose a spreadsheet to upload.")
            return redirect("bulk_fund_import")
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:
            from core.utils import log_exception as _lx; _lx('departments/views.py')
            messages.error(request, "Could not read that file — please upload a .xlsx.")
            return redirect("bulk_fund_import")
        try:
            year = int(request.POST.get("year") or _dt.date.today().year)
        except (TypeError, ValueError):
            year = _dt.date.today().year

        # the line-item template (downloaded from the budget page) has a
        # "Budget lines" sheet with Department / Line item / Amount columns —
        # handle that shape directly, writing a BudgetLine per row.
        if "Budget lines" in wb.sheetnames:
            return _bulk_parse_line_items(self, request, wb["Budget lines"], year)

        ws = wb["DEPARTMENTS"] if "DEPARTMENTS" in wb.sheetnames else wb.active
        # find the header row + the columns we care about (NAME, B/F, projected,
        # and the monthly income block). The budget sheet has two header rows.
        rows = list(ws.iter_rows(values_only=True))
        name_col = bf_col = pinc_col = pexp_col = None
        header_idx = None
        for i, r in enumerate(rows[:5]):
            cells = [str(c).strip().upper() if c is not None else "" for c in r]
            if "NAME" in cells:
                header_idx = i
                name_col = cells.index("NAME")
                for label, attr in (("B/F", "bf"), ("PROJECTED INCOME", "pinc"),
                                    ("PROJECTED EXPENSES", "pexp")):
                    if label in cells:
                        if attr == "bf": bf_col = cells.index(label)
                        elif attr == "pinc": pinc_col = cells.index(label)
                        elif attr == "pexp": pexp_col = cells.index(label)
                break
        if name_col is None:
            messages.error(request, "Couldn't find a NAME column — is this the budget "
                                    "workbook? Expected a DEPARTMENTS sheet with NAME, "
                                    "B/F and PROJECTED INCOME columns.")
            return redirect("bulk_fund_import")

        # locate the monthly columns. The workbook has two JAN…DEC blocks: an
        # INCOME block then an EXPENSES block. A budget is planned *spend*, so we
        # use the EXPENSES block (the second JAN) to stay consistent with the
        # PROJECTED EXPENSES headline. Fall back to the first block if there's
        # only one.
        month_start = None
        income_month_start = None
        for r in rows[:5]:
            cells = [str(c).strip().upper() if c is not None else "" for c in r]
            jans = [j for j, v in enumerate(cells) if v == "JAN"]
            if jans:
                month_start = jans[1] if len(jans) > 1 else jans[0]
                # the first block is projected INCOME when there are two
                income_month_start = jans[0] if len(jans) > 1 else None
                break

        depts = list(Department.objects.all())
        plan = []
        for r in rows[header_idx + 1:]:
            if name_col >= len(r):
                continue
            raw_name = r[name_col]
            if not raw_name or not str(raw_name).strip():
                continue
            name = str(raw_name).strip()
            def num(col):
                if col is None or col >= len(r) or r[col] in (None, ""):
                    return 0.0
                try:
                    return float(r[col])
                except (TypeError, ValueError):
                    return 0.0
            pinc = num(pinc_col)
            pexp = num(pexp_col)
            bf = num(bf_col)
            if pinc == 0 and pexp == 0 and bf == 0:
                continue  # skip empty filler rows
            months = []
            if month_start is not None:
                for k in range(12):
                    months.append(num(month_start + k))
            inc_months = []
            if income_month_start is not None:
                inc_months = [num(income_month_start + k) for k in range(12)]
            dept, score = _match_department(name, depts)
            plan.append({
                "name": name,
                "bf": bf, "pinc": pinc, "pexp": pexp,
                "months": months, "inc_months": inc_months,
                "match_id": dept.id if dept else None,
                "match_name": dept.name if dept else None,
                "score": score,
            })

        request.session["bulk_fund_plan"] = {"year": year, "rows": plan}
        # candidate departments for the manual-map dropdowns
        candidates = [{"id": d.id, "name": str(d)} for d in
                      sorted(depts, key=lambda x: str(x))]
        matched = [p for p in plan if p["match_id"]]
        unmatched = [p for p in plan if not p["match_id"]]
        return render(request, self.template_name, {
            "stage": "review", "year": year, "plan": plan,
            "year_approved": bool(_approved_year(year)),
            "candidates": candidates, "matched_count": len(matched),
            "unmatched_count": len(unmatched),
            "fund_types": Department.FundType.choices,
            "categories": Department.Category.choices,
        })

    # ---- step 2: apply the reviewed plan ----
    @db_tx.atomic
    def _apply(self, request):
        data = request.session.get("bulk_fund_plan")
        if not data:
            messages.error(request, "Your import session expired — please upload again.")
            return redirect("bulk_fund_import")
        year = data["year"]
        plan = data["rows"]
        created_funds = budgets_written = lines_written = skipped = 0
        reason = (request.POST.get("reason") or "").strip()
        if _approved_year(year) and not reason:
            messages.error(request, f"The {year} budget has been approved by the board. "
                                    "Give a reason for this import so the changes are "
                                    "recorded as revisions.")
            return redirect("bulk_fund_import")
        befores = {}
        touched_ids = set()

        for i, p in enumerate(plan):
            choice = request.POST.get(f"map_{i}", "")
            dept = None
            if choice.startswith("dept:"):
                dept = Department.objects.filter(pk=choice.split(":", 1)[1]).first()
            elif choice == "create":
                ftype = request.POST.get(f"ftype_{i}") or Department.FundType.LOCAL
                cat = request.POST.get(f"cat_{i}") or Department.Category.MINISTRY
                parent_id = request.POST.get(f"parent_{i}") or None
                parent = Department.objects.filter(pk=parent_id).first() if parent_id else None
                dept, _was = Department.objects.get_or_create(
                    name=p["name"].upper().strip(),
                    defaults={"fund_type": ftype, "category": cat, "parent": parent})
                if _was:
                    created_funds += 1
            elif choice == "skip" or (choice == "" and not p["match_id"]):
                skipped += 1
                continue
            else:
                # default: use the auto-matched department if present
                if p["match_id"]:
                    dept = Department.objects.filter(pk=p["match_id"]).first()
            if not dept:
                skipped += 1
                continue

            prev = Budget.objects.filter(year=year, department=dept).first()
            if prev is not None and prev.pk not in befores:
                befores[prev.pk] = _plan_totals(prev)
            # write the year budget (projected expenses is the planned spend)
            amount = Decimal(str(p["pexp"] or 0))
            budget, _ = Budget.objects.update_or_create(
                year=year, department=dept,
                defaults={"amount": amount, "note": "Imported from budget workbook"})
            touched_ids.add(budget.pk)
            budgets_written += 1

            # projected income: one line, by month when the workbook has them
            from .models import BudgetIncomeLine
            with_months = bool(request.POST.get("with_months"))
            if p.get("pinc"):
                budget.income_lines.filter(name="Projected income (imported)").delete()
                inc = BudgetIncomeLine(budget=budget, name="Projected income (imported)")
                if with_months and any(p.get("inc_months") or []):
                    inc.set_months([Decimal(str(v)) for v in p["inc_months"]])
                else:
                    inc.amount = Decimal(str(p["pinc"]))
                inc.save()
                lines_written += 1
            # planned expenses by month (only if the user asked for it)
            if with_months and any(p.get("months") or []):
                budget.lines.filter(name__startswith="Budget — ").delete()
                budget.lines.filter(name="Projected expenses (imported)").delete()
                ln = BudgetLine(budget=budget, name="Projected expenses (imported)")
                ln.set_months([Decimal(str(v)) for v in p["months"]])
                ln.save()
                lines_written += 1
                budget.amount = budget.lines_total
                budget.save(update_fields=["amount"])

        if _approved_year(year):
            for bid in touched_ids - set(befores):
                befores[bid] = (Decimal(0), Decimal(0))
            _record_import_revisions(request, year, befores, reason, "Budget workbook import")
        request.session.pop("bulk_fund_plan", None)
        parts = [f"{budgets_written} budget(s) written for {year}"]
        if created_funds:
            parts.append(f"{created_funds} new fund(s) created")
        if lines_written:
            parts.append(f"{lines_written} income/expense line(s)")
        if skipped:
            parts.append(f"{skipped} row(s) skipped")
        messages.success(request, ", ".join(parts) + ".")
        return redirect("budget")


# ---------------------------------------------------------------------------
# Budget template download + line-item budget import (item 1)
# ---------------------------------------------------------------------------
class BudgetTemplateDownloadView(TreasurerRequiredMixin, View):
    """Download a ready-to-fill budget template: one row per budget line, each
    saying which fund it belongs to, whether it is projected INCOME or a
    planned EXPENSE, where an expense is paid from, and the amount in each
    month. Re-import it on the bulk-import screen.

    When the year already has lines they are written out, so the template can
    be used to edit a budget in Excel and load it back.
    """
    right = "manage_budgets"

    MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    def get(self, request):
        import io
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.datavalidation import DataValidation
        from cashbook.models import Expense
        from .models import BudgetIncomeLine
        try:
            year = int(request.GET.get("year") or _dt.date.today().year)
        except (TypeError, ValueError):
            year = _dt.date.today().year

        # budgets are made for main funds only (no sub-accounts, nothing
        # budgeted under another fund)
        depts = list(Department.objects.filter(active=True, selectable=True,
                                               parent__isnull=True,
                                               budget_under__isnull=True)
                     .order_by("name"))
        cats = [lbl for _, lbl in Expense.Category.choices]
        cat_label = dict(Expense.Category.choices)

        wb = openpyxl.Workbook()
        ws = wb.active; ws.title = "Budget lines"
        head = (["Department", "Type", "Line item", "Category", "Funded by"]
                + self.MONTHS + ["Total"])
        ws.append(head)
        for c in range(1, len(head) + 1):
            cell = ws.cell(1, c)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F5F4F")
            cell.alignment = Alignment(horizontal="center")
        first_m, last_m = 6, 17          # F..Q hold Jan..Dec
        total_col = 18

        def add_row(values):
            ws.append(values)
            r = ws.max_row
            ws.cell(r, total_col, f"=SUM({get_column_letter(first_m)}{r}:"
                                  f"{get_column_letter(last_m)}{r})")

        from .models import budget_owner_map
        all_depts = {d.id: d for d in Department.objects.all()}
        home_of = budget_owner_map(all_depts.values())

        def home_name(d):
            h = all_depts.get(home_of.get(d.id, d.id))
            return h.name if h else d.name

        existing = []
        for ln in (BudgetIncomeLine.objects.filter(budget__year=year)
                   .select_related("budget__department")
                   .order_by("budget__department__name", "name")):
            existing.append([home_name(ln.budget.department), "Income", ln.name, "", ""]
                            + [float(v) or None for v in ln.month_amounts()])
        for ln in (BudgetLine.objects.filter(budget__year=year)
                   .select_related("budget__department", "source_fund")
                   .order_by("budget__department__name", "name")):
            existing.append([home_name(ln.budget.department), "Expense", ln.name,
                             cat_label.get(ln.category, ""),
                             ln.source_fund.name if ln.source_fund_id else ""]
                            + [float(v) or None for v in ln.month_amounts()])
        if existing:
            for row in existing:
                add_row(row)
        elif depts:
            # one income and one expense row per fund to start from
            for d in depts:
                add_row([d.name, "Income", "", "", ""] + [None] * 12)
                add_row([d.name, "Expense", "", "", ""] + [None] * 12)
        else:
            add_row(["YOUTH", "Income", "Registration", "", "", 24000] + [None] * 11)
            add_row(["YOUTH", "Expense", "Youth camp transport", "Transport", "",
                     None, None, None, 20000] + [None] * 8)
            add_row(["YOUTH", "Expense", "PA system hire", "Materials / supplies",
                     "LCB – Local Church Budget"] + [1250] * 12)

        ref = wb.create_sheet("Lists")
        ref["A1"] = "Departments"; ref["A1"].font = Font(bold=True)
        for i, d in enumerate(depts, start=2):
            ref.cell(i, 1, d.name)
        ref["B1"] = "Funded by (blank = own funds)"; ref["B1"].font = Font(bold=True)
        ref.cell(2, 2, "")
        for i, d in enumerate(depts, start=3):
            ref.cell(i, 2, d.name)
        ref["C1"] = "Categories"; ref["C1"].font = Font(bold=True)
        for i, c in enumerate(cats, start=2):
            ref.cell(i, 3, c)
        ref["D1"] = "Type"; ref["D1"].font = Font(bold=True)
        ref["D2"] = "Income"; ref["D3"] = "Expense"

        # which main fund each sub-account / "Budget under" fund is budgeted in
        homes = sorted(((d, all_depts[home_of[d.id]]) for d in all_depts.values()
                        if d.active and home_of.get(d.id, d.id) != d.id
                        and home_of[d.id] in all_depts),
                       key=lambda x: (x[1].name, x[0].name))
        wf = wb.create_sheet("Where funds budget")
        wf.append(["Fund", "Budgeted in", "Why"])
        for c in wf[1]:
            c.font = Font(bold=True)
        for d, h in homes:
            wf.append([d.name, h.name,
                       "Sub-account" if d.parent_id else "Set to 'Budget under'"])
        if not homes:
            wf.append(["Every active fund has its own budget.", "", ""])
        wf.column_dimensions["A"].width = 34
        wf.column_dimensions["B"].width = 34
        wf.column_dimensions["C"].width = 22

        nrows = max(ws.max_row + 50, 300)
        dv_dept = DataValidation(type="list",
            formula1=f"=Lists!$A$2:$A${max(len(depts), 1) + 1}", allow_blank=False)
        dv_type = DataValidation(type="list", formula1="=Lists!$D$2:$D$3", allow_blank=False)
        dv_cat = DataValidation(type="list",
            formula1=f"=Lists!$C$2:$C${len(cats) + 1}", allow_blank=True)
        dv_src = DataValidation(type="list",
            formula1=f"=Lists!$B$2:$B${max(len(depts), 1) + 2}", allow_blank=True)
        for dv, rng in ((dv_dept, "A"), (dv_type, "B"), (dv_cat, "D"), (dv_src, "E")):
            ws.add_data_validation(dv)
            dv.add(f"{rng}2:{rng}{nrows}")

        widths = {"A": 28, "B": 10, "C": 32, "D": 22, "E": 26}
        for col, w in widths.items():
            ws.column_dimensions[col].width = w
        for c in range(first_m, total_col + 1):
            ws.column_dimensions[get_column_letter(c)].width = 11
        ws.freeze_panes = "C2"

        info = wb.create_sheet("How to fill this in")
        for i, line in enumerate([
            f"Budget template for {year}",
            "",
            "One row per budget line: what a fund expects to RECEIVE, or plans to SPEND.",
            "  • Department — the MAIN fund the line belongs to (pick from the list).",
            "      Budgets are made for main funds only. A sub-account, or a fund set to",
            "      'Budget under' another fund, is budgeted in that fund: see the sheet",
            "      'Where funds budget'. A row naming one of them goes onto its main fund.",
            "  • Type — Income (projected income) or Expense (planned spending).",
            "  • Line item — a short description, e.g. 'Registration' or 'Camp transport'.",
            "  • Category — optional, expenses only; lets reports compare plan vs actual.",
            "  • Funded by — expenses only. Leave BLANK if the department pays from its",
            "      own funds; otherwise pick the fund that pays (often the Local Church",
            "      Budget). That fund's projected balance then carries the cost.",
            "  • Jan … Dec — the amount in each month the money is expected.",
            "      Wages of 47,100 a month: type 47,100 under every month.",
            "      Instead of months you may use a single 'Amount' column (spread over",
            "      the year) or 'Amount' plus a 'Month' column (all in that month).",
            "",
            "Rows for the same fund, type and line in different months are joined into one line.",
            "Importing replaces the lines of each fund and type that appear in the file.",
            "",
            "When done, go to Budget → Bulk import and upload this file.",
        ], start=1):
            info.cell(i, 1, line)
        info.column_dimensions["A"].width = 86

        buf = io.BytesIO(); wb.save(buf)
        from django.http import HttpResponse
        resp = HttpResponse(buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="budget_template_{year}.xlsx"'
        return resp


# Line-item budget template handling (appended to BulkFundImportView via monkey
# methods would be ugly; instead these live as module functions the view calls).
def _li_match(name, depts):
    return _match_department(name, depts)


_MONTH_KEYS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _month_index(v):
    """0-11 for a month written as 'Jan', 'JANUARY', 1 or 'Sept'; else None."""
    if v is None:
        return None
    if isinstance(v, (int, float)) and 1 <= int(v) <= 12:
        return int(v) - 1
    if isinstance(v, (_dt.date, _dt.datetime)):
        return v.month - 1
    t = str(v).strip().lower()[:3]
    return _MONTH_KEYS.get(t)


def _bulk_parse_line_items(view, request, ws, year):
    """Parse the budget template. Each row is an income or expense line for a
    fund: with twelve month columns, an Amount and a Month, or an Amount alone
    (spread over the year). Rows for the same fund, type, line, category and
    source whose months don't overlap are joined into one line; rows that land
    in the same month stay separate, so a duplicate is visible, not summed."""
    from cashbook.models import Expense
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        messages.error(request, "The 'Budget lines' sheet is empty.")
        return redirect("bulk_fund_import")
    header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]
    def col(*names):
        for n in names:
            if n in header:
                return header.index(n)
        return None
    c_dept = col("department", "fund")
    c_type = col("type", "kind")
    c_item = col("line item", "line", "description", "narration")
    c_cat = col("category")
    c_amt = col("amount")
    c_src = col("funded by", "source", "funding source")
    c_month = col("month")
    month_cols = {}
    for j, h in enumerate(header):
        mi = _month_index(h) if h and h[:3] in _MONTH_KEYS and len(h) <= 9 else None
        if mi is not None and j != c_month:
            month_cols[mi] = j
    if c_dept is None or (c_amt is None and len(month_cols) < 12):
        messages.error(request, "Couldn't find the Department column and either an Amount "
                                "column or Jan to Dec columns. Please use the downloaded "
                                "template.")
        return redirect("bulk_fund_import")

    depts = list(Department.objects.all())
    from .models import budget_owner_map
    owner_of = budget_owner_map(depts)
    dept_by_id = {d.id: d for d in depts}
    cat_by_label = {lbl.lower(): code for code, lbl in Expense.Category.choices}
    cat_by_code = {code.upper(): code for code, _ in Expense.Category.choices}

    def num(r, j):
        if j is None or j >= len(r) or r[j] in (None, ""):
            return 0.0
        try:
            return float(str(r[j]).replace(",", ""))
        except (TypeError, ValueError):
            return 0.0

    def text(r, j):
        return str(r[j]).strip() if j is not None and j < len(r) and r[j] else ""

    lines = []
    merged = {}
    for r in rows[1:]:
        dname = text(r, c_dept)
        if not dname:
            continue
        kind = "income" if text(r, c_type).lower().startswith("inc") else "expense"
        if len(month_cols) == 12:
            months = [num(r, month_cols[i]) for i in range(12)]
            phased = True
        else:
            amt = num(r, c_amt)
            mi = _month_index(r[c_month]) if c_month is not None and c_month < len(r) else None
            if mi is not None:
                months = [0.0] * 12
                months[mi] = amt
                phased = True
            else:
                months = None
                phased = False
                if amt == 0:
                    continue
        if phased and not any(months):
            continue
        item = text(r, c_item) or ("Projected income" if kind == "income" else "Budget line")
        raw_cat = text(r, c_cat) if kind == "expense" else ""
        cat_code = cat_by_code.get(raw_cat.upper()) or cat_by_label.get(raw_cat.lower()) or ""
        raw_src = text(r, c_src) if kind == "expense" else ""
        key = (dname.upper(), kind, item.lower(), cat_code, raw_src.upper())
        if phased and key in merged:
            prev = merged[key]
            if not any(a and b for a, b in zip(prev["months"], months)):
                prev["months"] = [a + b for a, b in zip(prev["months"], months)]
                prev["amount"] = sum(prev["months"])
                continue
        dept, dscore = _match_department(dname, depts)
        if dept is not None:
            home = owner_of.get(dept.id, dept.id)
            if home != dept.id and home in dept_by_id:
                dept = dept_by_id[home]       # a sub-account's lines go on its parent
        if raw_src:
            src, sscore = _match_department(raw_src, depts)
        else:
            src, sscore = None, 1.0   # blank = own funds
        line = {
            "dept_name": dname, "dept_id": dept.id if dept else None,
            "dept_match": dept.name if dept else None, "kind": kind,
            "item": item, "category": cat_code,
            "months": months, "amount": sum(months) if phased else num(r, c_amt),
            "src_name": raw_src, "src_id": src.id if src else None,
            "src_match": src.name if src else None,
            "src_blank": not raw_src,
        }
        lines.append(line)
        if phased and key not in merged:
            merged[key] = line

    if not lines:
        messages.error(request, "No budget lines with an amount were found.")
        return redirect("bulk_fund_import")

    unmatched_depts = sorted({l["dept_name"] for l in lines if not l["dept_id"]})
    unmatched_srcs = sorted({l["src_name"] for l in lines
                             if l["src_name"] and not l["src_id"]})
    request.session["bulk_line_plan"] = {"year": year, "lines": lines}
    candidates = [{"id": d.id, "name": str(d)} for d in
                  sorted(depts, key=lambda x: str(x))]
    income_total = sum(l["amount"] for l in lines if l["kind"] == "income")
    total = sum(l["amount"] for l in lines if l["kind"] == "expense")
    return render(request, "departments/bulk_import.html", {
        "stage": "review_lines", "year": year, "lines": lines,
        "year_approved": bool(_approved_year(year)),
        "candidates": candidates, "line_total": total, "income_total": income_total,
        "unmatched_depts": unmatched_depts, "unmatched_srcs": unmatched_srcs,
        "fund_types": Department.FundType.choices,
        "categories": Department.Category.choices,
    })


@db_tx.atomic
def _bulk_apply_line_items(view, request):
    data = request.session.get("bulk_line_plan")
    if not data:
        messages.error(request, "Your import session expired — please upload again.")
        return redirect("bulk_fund_import")
    year = data["year"]
    lines = data["lines"]

    # resolve any user-chosen department/source mappings from the review form
    def resolve(prefix, i, fallback_id, raw_name):
        choice = request.POST.get(f"{prefix}_{i}", "")
        if choice.startswith("dept:"):
            return Department.objects.filter(pk=choice.split(":", 1)[1]).first()
        if choice == "create" and raw_name:
            d, _ = Department.objects.get_or_create(
                name=raw_name.upper().strip(),
                defaults={"fund_type": Department.FundType.LOCAL,
                          "category": Department.Category.MINISTRY})
            return d
        if fallback_id:
            return Department.objects.filter(pk=fallback_id).first()
        return None

    from .models import Budget, BudgetLine, BudgetIncomeLine
    reason = (request.POST.get("reason") or "").strip()
    approved = _approved_year(year)
    if approved and not reason:
        messages.error(request, f"The {year} budget has been approved by the board. "
                                "Give a reason for this import so the changes are "
                                "recorded as revisions.")
        return redirect("bulk_fund_import")
    befores = {}
    written = skipped = created = 0
    touched_budgets = set()
    cleared = set()
    expense_touched = set()
    for i, l in enumerate(lines):
        dept = resolve("dept", i, l["dept_id"], l["dept_name"])
        if not dept:
            skipped += 1
            continue
        dept = _budget_home(dept) or dept     # budgets live on main funds only
        kind = l.get("kind", "expense")
        if l["src_blank"] or kind == "income":
            src = None
        else:
            src = resolve("src", i, l["src_id"], l["src_name"])
        budget, _ = Budget.objects.get_or_create(
            year=year, department=dept,
            defaults={"note": "From budget template"})
        if budget.pk not in touched_budgets:
            befores[budget.pk] = _plan_totals(budget)
        touched_budgets.add(budget.pk)
        if kind == "expense":
            expense_touched.add(budget.pk)
        if (budget.pk, kind) not in cleared:
            # a clean re-import: replace this fund's lines of this type
            (budget.income_lines if kind == "income" else budget.lines).all().delete()
            cleared.add((budget.pk, kind))
        if kind == "income":
            ln = BudgetIncomeLine(budget=budget, name=l["item"][:120])
        else:
            ln = BudgetLine(budget=budget, name=l["item"][:120],
                            category=l["category"], source_fund=src)
        if l.get("months"):
            ln.set_months([Decimal(str(v)) for v in l["months"]])
        else:
            ln.amount = Decimal(str(l["amount"]))
        ln.save()
        written += 1

    # recompute each touched budget's headline to the sum of its lines
    # (only where expense lines were imported: an income-only import must not
    # zero a headline expense figure)
    for bid in expense_touched:
        b = Budget.objects.get(pk=bid)
        b.amount = b.lines_total
        b.save(update_fields=["amount"])
    if approved:
        _record_import_revisions(request, year, befores, reason, "Budget template import")

    request.session.pop("bulk_line_plan", None)
    messages.success(request,
        f"{written} budget line(s) imported across {len(touched_budgets)} "
        f"department(s) for {year}." + (f" {skipped} skipped." if skipped else ""))
    return redirect("budget")


# ===========================================================================
# Dedicated fund / department structure importer (with sub-groups)
# ===========================================================================
class FundStructureImportView(TreasurerRequiredMixin, View):
    """Build the chart of accounts in bulk: funds AND their sub-accounts, from a
    simple template — separate from budgeting (no amounts beyond an optional
    opening balance). Two-step wizard: upload → review (new vs existing) → apply.

    The template has one row per fund:
        Fund name | Parent fund | Fund type | Category | Opening balance
    A blank Parent makes a top-level fund; naming an existing (or also-in-sheet)
    fund as Parent makes the row a sub-account of it. Parents are created before
    children so order in the sheet doesn't matter.
    """
    right = "manage_funds"
    template_name = "departments/fund_import.html"

    def get(self, request):
        if request.GET.get("template"):
            return self._template()
        return render(request, self.template_name, {"stage": "upload"})

    def post(self, request):
        if request.POST.get("apply"):
            return self._apply(request)
        return self._parse(request)

    # ---- template (pre-listing existing funds for the parent dropdown) ----
    def _template(self):
        import io
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.worksheet.datavalidation import DataValidation
        from django.http import HttpResponse

        existing = list(Department.objects.order_by("name"))
        wb = openpyxl.Workbook()
        ws = wb.active; ws.title = "Funds"
        head = ["Fund name", "Parent fund (blank = top level)", "Fund type",
                "Category", "Opening balance", "Show in expenses (Yes/No)"]
        ws.append(head)
        for c in range(1, len(head) + 1):
            cell = ws.cell(1, c)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F5F4F")
            cell.alignment = Alignment(horizontal="center")
        # worked examples showing a parent and two sub-accounts
        ws.append(["YOUTH", "", "Local", "Ministry", 0, "Yes"])
        ws.append(["YOUTH POTLUCK", "YOUTH", "Local", "Ministry", 0, "Yes"])
        ws.append(["YOUTH MISSION", "YOUTH", "Local", "Development", 0, "No"])
        ws.append(["COMBINED OFFERING TRUST", "", "Trust", "Trust", 0, "Yes"])

        # reference lists
        ref = wb.create_sheet("Lists")
        ref["A1"] = "Existing funds (use as Parent)"; ref["A1"].font = Font(bold=True)
        for i, d in enumerate(existing, start=2):
            ref.cell(i, 1, d.name)
        ftypes = [lbl for _, lbl in Department.FundType.choices]
        cats = [lbl for _, lbl in Department.Category.choices]
        ref["B1"] = "Fund type"; ref["B1"].font = Font(bold=True)
        for i, v in enumerate(ftypes, start=2):
            ref.cell(i, 2, v)
        ref["C1"] = "Category"; ref["C1"].font = Font(bold=True)
        for i, v in enumerate(cats, start=2):
            ref.cell(i, 3, v)

        nrows = max(len(existing) + 20, 200)
        last_parent = len(existing) + 1
        if existing:
            dv_parent = DataValidation(type="list",
                formula1=f"=Lists!$A$2:$A${last_parent}", allow_blank=True)
            ws.add_data_validation(dv_parent); dv_parent.add(f"B2:B{nrows}")
        dv_ft = DataValidation(type="list",
            formula1=f"=Lists!$B$2:$B${len(ftypes) + 1}", allow_blank=True)
        dv_cat = DataValidation(type="list",
            formula1=f"=Lists!$C$2:$C${len(cats) + 1}", allow_blank=True)
        ws.add_data_validation(dv_ft); ws.add_data_validation(dv_cat)
        dv_ft.add(f"C2:C{nrows}"); dv_cat.add(f"D2:D{nrows}")
        dv_yn = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
        ws.add_data_validation(dv_yn); dv_yn.add(f"F2:F{nrows}")

        for col, w in zip("ABCDEF", (28, 30, 14, 16, 16, 22)):
            ws.column_dimensions[col].width = w

        info = wb.create_sheet("How to fill this in")
        for i, line in enumerate([
            "Fund / department structure import",
            "",
            "One row per fund or sub-account.",
            "  • Fund name — the fund's name (must be unique).",
            "  • Parent fund — leave BLANK for a top-level fund. To make a",
            "      sub-account, put the parent's exact name here (it can be an",
            "      existing fund or another row in this sheet).",
            "  • Fund type — Trust (remitted to the field) or Local (kept by the",
            "      church). A sub-account inherits its parent's type automatically.",
            "  • Category — Offering, Ministry, Development, Holding or Trust.",
            "  • Opening balance — optional brought-forward balance (usually 0 for",
            "      a new fund).",
            "  • Show in expenses — Yes (default) lists the fund in the expense",
            "      picker; No hides it (collection-only funds never spent directly).",
            "",
            "Existing funds are NOT changed; a row whose name already exists is",
            "skipped on import. Parents are created before their sub-accounts, so",
            "the order of rows does not matter.",
        ], start=1):
            info.cell(i, 1, line)
        info.column_dimensions["A"].width = 74

        buf = io.BytesIO(); wb.save(buf)
        resp = HttpResponse(buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="fund_structure_template.xlsx"'
        return resp

    # ---- step 1: parse + build plan ----
    def _parse(self, request):
        import openpyxl
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "Choose a spreadsheet to upload.")
            return redirect("fund_structure_import")
        try:
            wb = openpyxl.load_workbook(f, data_only=True)
        except Exception:
            from core.utils import log_exception as _lx; _lx('departments/views.py')
            messages.error(request, "Could not read that file — please upload the .xlsx template.")
            return redirect("fund_structure_import")
        ws = wb["Funds"] if "Funds" in wb.sheetnames else wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            messages.error(request, "The sheet is empty.")
            return redirect("fund_structure_import")
        header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]

        def col(*names):
            for n in names:
                if n in header:
                    return header.index(n)
            return None
        c_name = col("fund name", "name")
        c_parent = col("parent fund (blank = top level)", "parent fund", "parent")
        c_type = col("fund type", "type")
        c_cat = col("category")
        c_open = col("opening balance", "opening", "b/f")
        c_show = col("show in expenses (yes/no)", "show in expenses", "show in expense", "show")
        if c_name is None:
            messages.error(request, "Couldn't find a 'Fund name' column — please use the template.")
            return redirect("fund_structure_import")

        ft_map = {lbl.lower(): val for val, lbl in Department.FundType.choices}
        ft_map.update({val.lower(): val for val, _ in Department.FundType.choices})
        cat_map = {lbl.lower(): val for val, lbl in Department.Category.choices}
        cat_map.update({val.lower(): val for val, _ in Department.Category.choices})
        existing_names = {d.name.upper() for d in Department.objects.all()}

        def cell(r, idx):
            if idx is None or idx >= len(r) or r[idx] in (None, ""):
                return ""
            return str(r[idx]).strip()

        plan = []
        for r in rows[1:]:
            name = cell(r, c_name)
            if not name:
                continue
            name_u = name.upper()
            parent = cell(r, c_parent)
            ftype_raw = cell(r, c_type).lower()
            ftype = ft_map.get(ftype_raw, Department.FundType.LOCAL)
            cat_raw = cell(r, c_cat).lower()
            cat = cat_map.get(cat_raw, Department.Category.MINISTRY)
            try:
                opening = float(r[c_open]) if c_open is not None and c_open < len(r) \
                    and r[c_open] not in (None, "") else 0.0
            except (TypeError, ValueError):
                opening = 0.0
            show_raw = cell(r, c_show).strip().lower()
            show = False if show_raw in ("no", "n", "false", "0", "hide") else True
            plan.append({
                "name": name_u, "parent": parent.upper() if parent else "",
                "ftype": ftype, "cat": cat, "opening": opening, "show": show,
                "exists": name_u in existing_names,
            })

        if not plan:
            messages.error(request, "No fund rows with a name were found.")
            return redirect("fund_structure_import")

        # validate parents: a parent must be an existing fund or another row here
        sheet_names = {p["name"] for p in plan}
        for p in plan:
            if p["parent"]:
                p["parent_ok"] = (p["parent"] in existing_names
                                  or p["parent"] in sheet_names)
            else:
                p["parent_ok"] = True

        request.session["fund_structure_plan"] = plan
        new_count = sum(1 for p in plan if not p["exists"])
        sub_count = sum(1 for p in plan if p["parent"])
        bad_parents = [p for p in plan if not p["parent_ok"]]
        return render(request, self.template_name, {
            "stage": "review", "plan": plan,
            "new_count": new_count, "existing_count": len(plan) - new_count,
            "sub_count": sub_count, "bad_parents": bad_parents,
        })

    # ---- step 2: apply (two-pass: parents first) ----
    @db_tx.atomic
    def _apply(self, request):
        plan = request.session.get("fund_structure_plan")
        if not plan:
            messages.error(request, "Your import session expired — please upload again.")
            return redirect("fund_structure_import")

        from core.models import SiteConfig, YearEndClose
        SiteConfig.objects.select_for_update().get_or_create(pk=1)
        if (any(not p["exists"] and p["opening"] for p in plan)
                and YearEndClose.objects.exists()):
            messages.error(request, "Founding balances are locked by a year-end close. "
                           "Use zero opening balances for new funds and record any "
                           "movements in an open period. No funds were imported.")
            return redirect("fund_structure_import")

        created = skipped = subs = 0
        # pass 1: create all top-level / parent funds (rows with no parent)
        for p in plan:
            if p["parent"]:
                continue
            if p["exists"]:
                skipped += 1
                continue
            Department.objects.get_or_create(
                name=p["name"],
                defaults={"fund_type": p["ftype"], "category": p["cat"],
                          "show_in_expenses": p.get("show", True),
                          "opening_balance": Decimal(str(p["opening"]))})
            created += 1
        # pass 2: create sub-accounts (parent now exists)
        for p in plan:
            if not p["parent"]:
                continue
            if p["exists"]:
                skipped += 1
                continue
            parent = Department.objects.filter(name=p["parent"]).first()
            if not parent:
                skipped += 1
                continue
            # a sub-account inherits the parent's fund type
            Department.objects.get_or_create(
                name=p["name"],
                defaults={"fund_type": parent.fund_type, "category": p["cat"],
                          "parent": parent, "show_in_expenses": p.get("show", True),
                          "opening_balance": Decimal(str(p["opening"]))})
            created += 1; subs += 1

        request.session.pop("fund_structure_plan", None)
        parts = [f"{created} fund(s) created"]
        if subs:
            parts.append(f"{subs} as sub-account(s)")
        if skipped:
            parts.append(f"{skipped} skipped (already existed)")
        messages.success(request, ", ".join(parts) + ".")
        return redirect("department_list")


# --- Account lifecycle + collection-account consolidation (#1, #2) ------------
import datetime as _dt
from decimal import Decimal
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.db import transaction as _db_tx
from .models import DepartmentStatusLog


def _log_status(dept, from_status, to_status, user, note=""):
    DepartmentStatusLog.objects.create(
        department=dept, from_status=from_status or "", to_status=to_status,
        changed_by=user, note=note[:200])


def _balance(dept, as_of=None):
    from reports.services.balances import fund_balance
    return fund_balance(dept, as_of) or Decimal(0)


class ConsolidateView(TreasurerRequiredMixin, View):
    """Transfer collection balances to their immediate parents, preserving receipts."""
    right = "manage_funds"
    template_name = "departments/consolidate.html"

    def _rows(self, today, pk=None, lock=False):
        from django.core import signing
        from departments.models import is_directly_chargeable, split_component_dept_ids
        from reports.services.balances import brought_forward_map
        # All candidates and their parents come from the same locked snapshot.
        funds = Department.objects.select_related(None).filter(
            active=True, status=Department.Status.ACTIVE,
            fund_type=Department.FundType.LOCAL).order_by("pk")
        if lock:
            funds = funds.select_for_update()
        by_id = {f.pk: f for f in funds}
        components = split_component_dept_ids()
        children = []
        for child in by_id.values():
            parent = by_id.get(child.parent_id)
            if not parent or parent.parent_id or parent.pk in components or child.pk in components:
                continue
            child.parent = parent
            if pk is None:
                # Cross-parent batches require an explicit collection-only flag.
                if not child.collection_only:
                    continue
            elif parent.pk != pk or is_directly_chargeable(child, components):
                # Keep the existing single-parent flow for accounts which
                # inherit the parent's collection-only spending policy.
                continue
            children.append(child)
        balances = brought_forward_map([c.pk for c in children], today + _dt.timedelta(days=1))
        signer = signing.Signer(salt="collection-transfer")
        rows = []
        for child in children:
            amount = balances[child.pk]
            if amount <= 0:
                continue
            key = f"{self.request.user.pk}:{today}:{child.pk}:{child.parent_id}:{amount:.2f}"
            rows.append(dict(child=child, balance=amount, choice=signer.sign(key)))
        return sorted(rows, key=lambda r: (r["child"].parent.name, r["child"].name))

    def get(self, request, pk=None):
        parent = get_object_or_404(Department, pk=pk) if pk else None
        today = timezone.localdate()
        rows = self._rows(today, pk)
        return render(request, self.template_name, {
            "parent": parent, "today": today, "rows": rows,
            "total": sum((r["balance"] for r in rows), Decimal(0))})

    @_db_tx.atomic
    def post(self, request, pk=None):
        from cashbook.models import FundTransfer
        from core.models import SiteConfig, period_locked
        today = timezone.localdate()
        SiteConfig.objects.select_for_update().get_or_create(pk=1)
        if period_locked(today):
            messages.error(request, "Consolidation would post a transfer in a locked period.")
            return redirect("department_list")
        rows = self._rows(today, pk, lock=True)
        if pk is None or "reviewed" in request.POST:
            selected = request.POST.getlist("choice")
            chosen = set(selected)
            rows = [r for r in rows if r["choice"] in chosen]
            if not rows or len(rows) != len(selected):
                messages.error(request, "Select current balances. If a balance changed, review it again.")
                return redirect(request.path)
        for row in rows:
            child, amount = row["child"], row["balance"]
            parent = child.parent
            movement = FundTransfer(
                date=today, source=child, destination=parent, amount=amount,
                reason=f"Consolidation of {child.name} into {parent.name}",
                recorded_by=request.user)
            movement.clean()
            movement.save()
            _log_status(child, child.status, child.status, request.user,
                        note=f"Consolidated balance {amount:,.2f} into {parent.name}")
        total = sum((r["balance"] for r in rows), Decimal(0))
        messages.success(request, f"Consolidated {len(rows)} collection account(s) totalling {total:,.2f}.")
        return redirect("department_list")


class CloseAccountView(TreasurerRequiredMixin, View):
    """Close an account once its purpose is complete. Only allowed at a zero
    balance. Closing a parent fund also closes its sub-accounts (a sub-account
    cannot outlive its parent) — provided every one of them is also at zero."""
    right = "manage_funds"
    def post(self, request, pk):
        dept = get_object_or_404(Department, pk=pk)
        active_subs = list(dept.subgroups.filter(status=Department.Status.ACTIVE))
        # every balance involved must be zero
        offenders = []
        if _balance(dept) != 0:
            offenders.append(dept.name)
        for sub in active_subs:
            if _balance(sub) != 0:
                offenders.append(sub.name)
        if offenders:
            messages.error(request, "Can't close — these still hold a balance: "
                + ", ".join(offenders) + ". Transfer or consolidate to zero first.")
            return redirect("department_list")
        if dept.status != Department.Status.ACTIVE:
            messages.info(request, f"{dept.name} is already {dept.get_status_display().lower()}.")
            return redirect("department_list")
        note = request.POST.get("note", "")[:200]
        # close the sub-accounts first, then the parent
        for sub in active_subs:
            prev = sub.status
            sub.status = Department.Status.CLOSED
            sub.save()
            _log_status(sub, prev, sub.status, request.user,
                        note=f"Closed with parent {dept.name}")
        prev = dept.status
        dept.status = Department.Status.CLOSED
        dept.save()
        _log_status(dept, prev, dept.status, request.user, note=note)
        extra = (f" Its {len(active_subs)} sub-account{'s' if len(active_subs) != 1 else ''} "
                 f"were closed too." if active_subs else "")
        messages.success(request, f"{dept.name} closed. It stays in historical reports "
                                  f"but won't accept new transactions.{extra}")
        return redirect("department_list")


class ArchiveAccountView(TreasurerRequiredMixin, View):
    """Archive a closed account (tidies it out of the main lists; still in reports)."""
    right = "manage_funds"
    def post(self, request, pk):
        dept = get_object_or_404(Department, pk=pk)
        prev = dept.status
        dept.status = Department.Status.ARCHIVED
        dept.save()
        _log_status(dept, prev, dept.status, request.user)
        messages.success(request, f"{dept.name} archived.")
        return redirect("historical_accounts")


class ReopenAccountView(TreasurerRequiredMixin, View):
    """Reopen a closed/archived account back to active. Keeps the parent/sub
    relationship consistent: reopening a sub also reopens a closed parent, and
    reopening a parent reopens the sub-accounts that were closed alongside it."""
    right = "manage_funds"
    def post(self, request, pk):
        dept = get_object_or_404(Department, pk=pk)

        def _reopen(d):
            prev = d.status
            d.status = Department.Status.ACTIVE
            d.save()
            _log_status(d, prev, d.status, request.user, note="Reopened")

        # a sub can't be active under a closed parent
        if dept.parent_id and dept.parent.status != Department.Status.ACTIVE:
            _reopen(dept.parent)
        _reopen(dept)
        # reopening a parent brings back its closed sub-accounts
        if dept.parent_id is None:
            for sub in dept.subgroups.exclude(status=Department.Status.ACTIVE):
                _reopen(sub)
        messages.success(request, f"{dept.name} reopened and active again.")
        return redirect("department_list")


class HistoricalAccountsView(ReadAccessMixin, View):
    """Closed and archived accounts, with their balances and status history."""
    template_name = "departments/historical_accounts.html"

    def get(self, request):
        depts = (Department.objects.filter(
            status__in=[Department.Status.CLOSED, Department.Status.ARCHIVED])
            .prefetch_related("status_logs").order_by("status", "name"))
        rows = [{"dept": d, "balance": _balance(d),
                 "last": d.status_logs.first()} for d in depts]
        from core.roles import is_treasurer
        return render(request, self.template_name,
                      {"rows": rows, "is_treasurer": is_treasurer(request.user)})


class DevGroupSmsView(TreasurerRequiredMixin, View):
    """Send an SMS to development-group members — either one group or all groups.
    The message is a customizable template ({name}, {group}, {church})."""
    template_name = "departments/dev_group_sms.html"
    DEFAULT_TEMPLATE = ("Dear {name}, greetings from {church}. ")

    def _group(self, pk):
        return DevelopmentGroup.objects.filter(pk=pk).first() if pk else None

    def _recipients(self, group):
        from members.models import Member
        qs = Member.objects.filter(active=True).exclude(phone__isnull=True).exclude(phone="")
        if group:
            qs = qs.filter(dev_group=group)
        else:
            qs = qs.filter(dev_group__isnull=False)
        return qs.select_related("dev_group").order_by("dev_group__number", "name")

    def get(self, request, pk=None):
        from core.models import SiteConfig
        group = self._group(pk)
        recips = list(self._recipients(group))
        cfg = SiteConfig.get()
        return render(request, self.template_name, {
            "group": group, "recipients": recips, "recipient_count": len(recips),
            "groups": DevelopmentGroup.objects.filter(active=True),
            "template": self.DEFAULT_TEMPLATE, "church": cfg.church_name or "",
            "sms_enabled": cfg.sms_active,
        })

    def post(self, request, pk=None):
        from core.models import SiteConfig
        from core.services.sms import send_sms, sms_first_name, _format
        group = self._group(pk)
        template = request.POST.get("template") or self.DEFAULT_TEMPLATE
        church = SiteConfig.get().church_name or ""
        sent = failed = 0
        for m in self._recipients(group):
            msg = _format(template,
                          name=sms_first_name(m.name) or "Friend",
                          group=(m.dev_group.label if m.dev_group else ""),
                          church=church)
            log = send_sms(m.phone, msg)
            if getattr(log, "status", "") == "SENT":
                sent += 1
            else:
                failed += 1
        if sent:
            messages.success(request, f"SMS sent to {sent} member(s)"
                             + (f"; {failed} failed." if failed else "."))
        else:
            messages.error(request, "No messages were sent. "
                           + ("Check SMS settings." if failed else "No members with a phone."))
        if group:
            return redirect("dev_group_sms_one", pk=group.id)
        return redirect("dev_group_sms")
