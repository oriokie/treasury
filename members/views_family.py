"""Households (D4) and giving summaries (D3)."""
import datetime as dt

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.views.generic import TemplateView

from core.permissions import DataEntryRequiredMixin, ReadAccessMixin, TreasurerRequiredMixin
from core.utils import parse_period

from .models import Household, Member
from .services import giving_summaries as gs


class HouseholdListView(ReadAccessMixin, TemplateView):
    template_name = "members/households.html"

    def get_context_data(self, **kwargs):
        from django.db.models import Count
        ctx = super().get_context_data(**kwargs)
        ctx["households"] = (Household.objects.annotate(n=Count("members"))
                             .filter(n__gt=0).order_by("name"))
        return ctx


class HouseholdDetailView(ReadAccessMixin, TemplateView):
    """The family giving statement: everyone in the household, together."""
    template_name = "members/household_detail.html"

    def get_context_data(self, **kwargs):
        from reports.services.member_giving import household_statement
        ctx = super().get_context_data(**kwargs)
        household = get_object_or_404(Household, pk=kwargs["pk"])
        if self.request.GET:
            start, end = parse_period(self.request)
        else:   # a family statement is read by the year, like a member's own
            start, end = dt.date(dt.date.today().year, 1, 1), dt.date.today()
        ctx.update({"household": household, "start": start, "end": end,
                    "st": household_statement(household, start, end)})
        return ctx


class MemberHouseholdView(DataEntryRequiredMixin, View):
    """Put a member in a household, start a new one with them, or take them
    out. Only the link changes; their giving stays theirs."""
    right = "manage_members"

    def post(self, request, pk):
        member = get_object_or_404(Member, pk=pk)
        action = request.POST.get("action")
        if action == "new":
            name = (request.POST.get("name") or "").strip() or \
                f"{(member.name or '').split()[-1].title()} household"
            member.household = Household.objects.create(name=name[:120])
            member.save(update_fields=["household"])
            messages.success(request, f"Started the {member.household.name}.")
        elif action == "join":
            other = Member.objects.filter(pk=request.POST.get("with_member") or 0).first()
            household = Household.objects.filter(pk=request.POST.get("household") or 0).first()
            if other is not None and other.pk != member.pk:
                if other.household_id is None:
                    other.household = Household.objects.create(
                        name=f"{(other.name or '').split()[-1].title()} household")
                    other.save(update_fields=["household"])
                household = other.household
            if household is None:
                messages.error(request, "Choose a household or a member to join.")
                return redirect("member_detail", pk=member.pk)
            member.household = household
            member.save(update_fields=["household"])
            messages.success(request, f"Added to the {household.name}.")
        elif action == "leave":
            member.household = None
            member.save(update_fields=["household"])
            messages.success(request, "Removed from the household. Their giving is unchanged.")
        elif action == "rename" and member.household_id:
            name = (request.POST.get("name") or "").strip()
            if name:
                member.household.name = name[:120]
                member.household.save(update_fields=["name"])
        return redirect("member_detail", pk=member.pk)


def _period_from(data):
    kind = data.get("kind") or "quarter"
    try:
        year = int(data.get("year") or dt.date.today().year)
    except ValueError:
        year = dt.date.today().year
    try:
        quarter = int(data.get("quarter") or 0) or None
    except ValueError:
        quarter = None
    if kind == "quarter" and quarter is None:
        quarter = (dt.date.today().month - 1) // 3 or 4
        if quarter == 4 and dt.date.today().month <= 3:
            year -= 1
    channel = data.get("channel") or gs.CHANNEL_SMS
    if channel not in dict(gs.CHANNELS):
        channel = gs.CHANNEL_SMS
    start, end, label = gs.period_for(kind, year, quarter)
    return kind, year, quarter, channel, start, end, label


class GivingSummaryView(TreasurerRequiredMixin, View):
    """Preview, then send, giving summaries for a quarter or a year."""
    template_name = "members/giving_summaries.html"

    def get(self, request):
        kind, year, quarter, channel, start, end, label = _period_from(request.GET)
        ctx = {"kind": kind, "year": year, "quarter": quarter, "channel": channel,
               "channels": gs.CHANNELS, "years": range(dt.date.today().year, dt.date.today().year - 6, -1),
               "label": label}
        if request.GET.get("preview"):
            ctx["plan"] = gs.plan(start, end, label, channel)
        return render(request, self.template_name, ctx)

    def post(self, request):
        kind, year, quarter, channel, start, end, label = _period_from(request.POST)
        ids = [int(x) for x in request.POST.getlist("member") if str(x).isdigit()]
        if not ids:
            messages.error(request, "Nobody was selected.")
        else:
            sent, failed = gs.send(start, end, label, channel, ids, user=request.user)
            if sent:
                messages.success(request, f"Sent {sent} giving summar{'y' if sent == 1 else 'ies'} for {label}.")
            if failed:
                messages.warning(request, f"{failed} could not be sent. They can be tried again.")
        q = f"?kind={kind}&year={year}&quarter={quarter or ''}&channel={channel}&preview=1"
        return redirect(request.path + q)
