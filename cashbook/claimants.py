"""Claimant register views (recommendation B2).

Read pages use the same gate as the expense list. Anything that creates,
links, merges or splits a record is for treasurers. None of it rewrites the
claimant text typed on an expense or an advance.
"""
import csv
import datetime as dt
import json

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.views import View
from django.views.generic import TemplateView

from core import roles
from core.permissions import DataEntryRequiredMixin, ReadAccessMixin, TreasurerRequiredMixin

from .models import Claimant, ClaimantAlias, Expense, StaffAdvance
from .services import claimants as svc


def _date(value):
    try:
        return dt.date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _fk(model, raw):
    return model.objects.filter(pk=raw).first() if str(raw or "").isdigit() else None


def _kind(raw):
    return raw if raw in Claimant.Kind.values else Claimant.Kind.OTHER


class ClaimantListView(ReadAccessMixin, TemplateView):
    """Everyone the church pays claims to, with what each has been paid."""
    template_name = "cashbook/claimant_list.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        q = (self.request.GET.get("q") or "").strip()
        show = self.request.GET.get("show") or ""
        rows = Claimant.objects.all()
        if show != "all":
            rows = rows.filter(active=True)
        if q:
            ids = ClaimantAlias.objects.filter(name__icontains=q).values("claimant_id")
            rows = rows.filter(Q(name__icontains=q) | Q(pk__in=ids) | Q(phone__icontains=q))
        rows = (rows.select_related("member", "vendor", "merged_into")
                .annotate(n_spellings=Count("aliases")).order_by("name"))
        page = Paginator(rows, 50).get_page(self.request.GET.get("page"))
        # Totals for this page only, in one grouped query (annotating them on
        # the list as well would multiply them by the spelling join).
        ids = [c.pk for c in page]
        sums = {r["claimant_record_id"]: r for r in (
            Expense.objects.filter(claimant_record_id__in=ids)
            .values("claimant_record_id")
            .annotate(n=Count("id"),
                      paid=Sum("amount", filter=Q(status=Expense.Status.PAID)),
                      waiting=Sum("amount", filter=Q(status__in=[
                          Expense.Status.PENDING, Expense.Status.APPROVED]))))}
        for c in page:
            r = sums.get(c.pk, {})
            c.n_claims, c.paid, c.waiting = r.get("n", 0), r.get("paid"), r.get("waiting")
        user = self.request.user
        is_tr = roles.can_approve(user)
        ctx.update({
            "page": page, "q": q, "show": show, "kinds": Claimant.Kind.choices,
            "can_manage": is_tr,
            "unlinked": len(svc.suggestions()) if is_tr else 0,
        })
        return ctx


class ClaimantDetailView(ReadAccessMixin, TemplateView):
    """The claimant statement: paid, waiting, and any open advance."""
    template_name = "cashbook/claimant_detail.html"

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") == "csv":
            return self._csv()
        return super().get(request, *args, **kwargs)

    def _claimant(self):
        return get_object_or_404(Claimant.objects.select_related("member", "vendor",
                                                                 "merged_into"),
                                 pk=self.kwargs["pk"])

    def _range(self):
        return _date(self.request.GET.get("start")), _date(self.request.GET.get("end"))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        c = self._claimant()
        start, end = self._range()
        st = svc.statement(c, start, end)
        ctx.update({
            "claimant": c, "st": st, "start": start, "end": end,
            "claimant_key": Claimant.key(c.name),
            "expenses": st["expenses"][:200],
            "aliases": c.aliases.select_related("merged_from"),
            "merged_from": c.merged_from.all(),
            "kinds": Claimant.Kind.choices,
            "can_manage": roles.can_approve(self.request.user),
            "merge_targets": (Claimant.objects.filter(active=True, merged_into__isnull=True)
                              .exclude(pk=c.pk).order_by("name")),
        })
        return ctx

    def _csv(self):
        c = self._claimant()
        start, end = self._range()
        st = svc.statement(c, start, end)
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="claimant-{c.pk}-statement.csv"'
        w = csv.writer(resp)
        w.writerow(["Claimant", _safe(c.name)])
        w.writerow(["Paid", st["paid"]])
        w.writerow(["Refunded to the church", st["refunded"]])
        w.writerow(["Approved, not yet paid", st["approved"]])
        w.writerow(["Pending approval", st["pending"]])
        w.writerow(["Open advances", st["advance_outstanding"]])
        w.writerow([])
        w.writerow(["Date", "Voucher", "Fund", "Description", "As typed", "Status", "Amount"])
        for e in st["expenses"]:
            w.writerow([e.date, _safe(e.voucher_no), _safe(e.department.name),
                        _safe(e.description), _safe(e.claimant), e.get_status_display(),
                        e.amount])
        if st["advances"]:
            w.writerow([])
            w.writerow(["Advance issued", "Fund", "Status", "Amount", "Still to account for"])
            for a in st["advances"]:
                w.writerow([a.date_issued, _safe(a.department.name), a.get_status_display(),
                            a.amount, a.balance if a.status in svc.OPEN_ADVANCE else 0])
        return resp


def _safe(text):
    """Stop a spreadsheet treating typed text as a formula."""
    text = str(text or "")
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


class ClaimantSaveView(TreasurerRequiredMixin, View):
    """Create, edit, link a spelling, merge, unmerge or split off: one POST
    endpoint with an ``action``, like the supplier register's."""

    def post(self, request, pk=None):
        p = request.POST
        action = p.get("action") or ("update" if pk else "create")
        c = get_object_or_404(Claimant, pk=pk) if pk else None
        from members.models import Member
        from vendors.models import Vendor
        try:
            if action == "create":
                c, n = svc.create(p.get("name"), kind=_kind(p.get("kind")),
                                  member=_fk(Member, p.get("member")),
                                  vendor=_fk(Vendor, p.get("vendor")),
                                  phone=p.get("phone", ""), note=p.get("note", ""),
                                  user=request.user)
                messages.success(request, f"{c.name} added. {n} existing record"
                                          f"{'' if n == 1 else 's'} linked.")
            elif action == "update" and c:
                n = svc.update(c, name=p.get("name"), kind=_kind(p.get("kind")),
                               member=_fk(Member, p.get("member")),
                               vendor=_fk(Vendor, p.get("vendor")),
                               phone=p.get("phone", ""), note=p.get("note", ""),
                               active=p.get("active") == "on")
                messages.success(request, f"{c.name} saved."
                                 + (f" {n} more record{'' if n == 1 else 's'} linked." if n else ""))
            elif action == "add_spelling" and c:
                n = svc.add_spelling(c, p.get("spelling"))
                messages.success(request, f"Spelling added. {n} record{'' if n == 1 else 's'} "
                                          f"now point here.")
            elif action == "merge" and c:
                target = get_object_or_404(Claimant, pk=p.get("target"))
                n = svc.merge(c, target)
                messages.success(request, f"{c.name} merged into {target.name}. {n} record"
                                          f"{'' if n == 1 else 's'} moved. You can undo this "
                                          f"from {target.name}'s page.")
                return redirect("claimant_detail", pk=target.pk)
            elif action == "unmerge" and c:
                back = c.merged_into
                n = svc.unmerge(c)
                messages.success(request, f"{c.name} split back out of {back.name}. "
                                          f"{n} record{'' if n == 1 else 's'} moved back.")
            elif action == "split" and c:
                alias = get_object_or_404(ClaimantAlias, pk=p.get("alias"), claimant=c)
                home = svc.split_off(alias)
                messages.success(request, f"“{alias.name}” is now its own record.")
                return redirect("claimant_detail", pk=home.pk)
            else:
                messages.error(request, "Unknown action.")
        except svc.ClaimantError as exc:
            messages.error(request, str(exc))
        if c is None:
            return redirect("claimant_list")
        return redirect("claimant_detail", pk=c.pk)


class ClaimantSuggestionsView(TreasurerRequiredMixin, TemplateView):
    """Set up the register from the names already typed on expenses and
    advances. Nothing is created until a treasurer confirms a row."""
    template_name = "cashbook/claimant_suggestions.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["groups"] = svc.suggestions()
        ctx["kinds"] = Claimant.Kind.choices
        ctx["claimants"] = Claimant.objects.filter(active=True).order_by("name")
        return ctx

    def post(self, request):
        from members.models import Member, name_key
        from vendors.models import Vendor
        p = request.POST
        keys = p.getlist("key")
        groups = {g["key"]: g for g in svc.suggestions(limit=10_000)}
        made = linked = 0
        errors = []
        for k in keys:
            g = groups.get(k)
            if not g:
                continue
            into = _fk(Claimant, p.get(f"into_{k}"))
            try:
                if into:
                    for s in g["spellings"]:
                        if name_key(s) == k:
                            linked += svc.add_spelling(into, s)
                            break
                else:
                    name = (p.get(f"name_{k}") or g["name"]).strip()
                    _, n = svc.create(
                        name, kind=_kind(p.get(f"kind_{k}") or g["kind"]),
                        member=_fk(Member, p.get(f"member_{k}")) or g["member"],
                        vendor=_fk(Vendor, p.get(f"vendor_{k}")) or g["vendor"],
                        user=request.user,
                        extra_spellings=[s for s in g["spellings"] if s != name])
                    made += 1
                    linked += n
            except svc.ClaimantError as exc:
                errors.append(str(exc))
        if made or linked:
            messages.success(request, f"{made} claimant record{'' if made == 1 else 's'} "
                                      f"created, {linked} existing record"
                                      f"{'' if linked == 1 else 's'} linked. The names typed "
                                      f"on them are unchanged.")
        for e in errors[:5]:
            messages.error(request, e)
        if not keys:
            messages.info(request, "Tick at least one name to confirm.")
        return redirect("claimant_suggestions")


class ClaimantSearchView(DataEntryRequiredMixin, View):
    """Typeahead for the expense form's claimant box: register entries first,
    then members who are not on the register yet. Free text is still allowed;
    this only suggests."""
    right = "record_expenses"

    def get(self, request):
        q = (request.GET.get("q") or "").strip()
        if len(q) < 2:
            return JsonResponse({"results": []})
        from core.rights import display_phone
        out, seen = [], set()
        for c in svc.search(q):
            out.append({"id": c.pk, "name": c.name, "type": c.get_kind_display(),
                        "phone": display_phone(request.user, c.phone),
                        "source": "claimant"})
            seen.add(Claimant.key(c.name))
            if c.member_id:
                seen.add(("m", c.member_id))
        from core.views import MemberSearchView
        members = json.loads(MemberSearchView.as_view()(request).content).get("results", [])
        for m in members:
            if ("m", m.get("id")) in seen or Claimant.key(m.get("name")) in seen:
                continue
            out.append({**m, "source": "member"})
        return JsonResponse({"results": out[:10]})
