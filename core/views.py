import datetime as dt
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponseBadRequest
from django.utils import timezone
from django.contrib.auth.mixins import LoginRequiredMixin
from django.views.generic import TemplateView

from cashbook.models import Expense
from departments.models import Department
from giving.models import Transaction
from members.models import Member, PossibleDuplicate
from reports.services import balances, spend
from .utils import parse_period


class DashboardView(LoginRequiredMixin, TemplateView):
    template_name = "dashboard.html"

    def dispatch(self, request, *args, **kwargs):
        # a departmental leader has no business on the full office dashboard —
        # send them to their own scoped view
        from core.roles import is_leader
        if is_leader(request.user):
            from django.shortcuts import redirect
            return redirect("leader_dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        start, end = parse_period(self.request)

        # Semantic Reporting Layer: obtain headline figures through a single
        # ReportContext so the dashboard shares the exact metrics (and their
        # request-scoped memoization) that the reports use — guaranteeing a
        # dashboard figure equals the corresponding report figure by
        # construction (recommendation #24). The underlying services are
        # unchanged; the registry metrics wrap them.
        from core.reporting import ReportContext
        rc = ReportContext.for_period(start, end)

        rows = rc.fund_summary(consolidated=True)
        ctx["start"], ctx["end"] = start, end
        ctx["totals"] = balances.totals(rows)
        ctx["trust_rows"] = rc.trust_summary()
        ctx["trust_to_remit"] = rc.trust_to_remit()
        ctx["local_rows"] = sorted(
            [r for r in rows if not r["is_trust"]],
            key=lambda r: r["closing"] or 0, reverse=True)
        ctx["local_totals"] = balances.totals(ctx["local_rows"])
        # item 6: hide the expenses column on the dashboard when every local fund
        # shown is a collection-only account (opening + receipts = closing)
        ctx["local_show_expenses"] = not all(
            getattr(r["department"], "collection_only", False)
            for r in ctx["local_rows"]) if ctx["local_rows"] else True
        # expenses still awaiting a supporting document (item 3)
        from cashbook.views import missing_receipts_queryset
        from django.db.models import Sum as _Sum
        from django.db.models import Count as _Count
        _mr = missing_receipts_queryset(start, end).aggregate(
            n=_Count("pk"), s=_Sum("amount"))
        ctx["missing_receipts_count"] = _mr["n"]
        ctx["missing_receipts_value"] = _mr["s"] or 0
        from core.models import SiteConfig
        ctx["field_name"] = SiteConfig.get().field_name or "conference"
        ctx["by_group"] = rc.metric("giving_by_group", start, end)
        ctx["by_channel"] = rc.income_by_channel()
        # Item 4: a clearer "how giving arrives" card — channel mix with shares
        from decimal import Decimal as _D
        _ch_labels = {"BANK": "Bank / M-Pesa", "CASH": "Cash", "ENVELOPE": "Envelopes"}
        _ch_total = sum((r["total"] or _D(0)) for r in ctx["by_channel"]) or _D(0)
        ctx["channel_mix"] = sorted([{
            "label": _ch_labels.get(r["channel"], r["channel"] or "Other"),
            "total": r["total"] or _D(0), "count": r["count"],
            "pct": int(round((r["total"] or _D(0)) / _ch_total * 100)) if _ch_total else 0,
        } for r in ctx["by_channel"]], key=lambda x: x["total"], reverse=True)
        ctx["channel_total"] = _ch_total
        ctx["tithe"] = rc.tithe()

        # per-user dashboard widget visibility + order
        try:
            from core.models import UserPreference
            pref = UserPreference.get_for(self.request.user)
            wlist = pref.merged_widgets() if pref else UserPreference.DEFAULT_WIDGETS
        except Exception:  # noqa: BLE001
            from core.utils import log_exception as _lx; _lx("dashboard widgets")
            wlist = []
        ctx["widget_visible"] = [w["key"] for w in wlist if w.get("visible", True)]
        ctx["widget_order"] = {w["key"]: i for i, w in enumerate(wlist)}

        # live cleared balance from the real-time bank feed (if any)
        try:
            from statements.services.importer import latest_cleared_balance
            ctx["live_balance"] = latest_cleared_balance()
        except Exception:  # noqa: BLE001
            from core.utils import log_exception as _lx; _lx("dashboard live balance")
            ctx["live_balance"] = None

        # --- extra dashboard insight data (item 6) ---
        from decimal import Decimal
        from django.db.models import Sum as _Sum
        # income by channel (doughnut)
        _chan = {c["channel"]: float(c["total"] or 0) for c in ctx["by_channel"]}
        ctx["channel_json"] = safe_json([
            {"label": "Bank", "value": _chan.get("BANK", 0)},
            {"label": "Envelope", "value": _chan.get("ENVELOPE", 0)},
            {"label": "Cash", "value": _chan.get("CASH", 0)},
        ])
        # local vs trust receipts for the selected period (doughnut) — moved
        # here in place of the receipts-vs-expenses-by-month chart, which now
        # lives on the Executive overview showing the full year instead of
        # just the currently-selected (usually one-month) period.
        _lt = (Transaction.objects.confirmed_credits()
               .filter(date__gte=start, date__lte=end, excluded_from_income=False)
               .values("department__fund_type").annotate(t=_Sum("amount")))
        _lt_map = {r["department__fund_type"]: float(r["t"] or 0) for r in _lt}
        ctx["local_trust_json"] = safe_json({
            "local": _lt_map.get("LOCAL", 0), "trust": _lt_map.get("TRUST", 0)})
        ctx["has_local_trust"] = bool(_lt_map.get("LOCAL") or _lt_map.get("TRUST"))
        # top funds by receipts (horizontal bars)
        _top = sorted(ctx["local_rows"], key=lambda r: r["receipts"], reverse=True)[:8]
        ctx["topfunds_json"] = safe_json({
            "labels": [r["department"].name[:22] for r in _top],
            "values": [float(r["receipts"]) for r in _top]})
        ctx["has_topfunds"] = bool(_top)
        # trust outstanding total for the KPI strip + section footer
        ctx["trust_outstanding"] = sum((r["to_remit"] for r in ctx["trust_rows"]), Decimal(0))
        ctx["trust_totals"] = {
            "collected": sum((r.get("collected") or Decimal(0) for r in ctx["trust_rows"]), Decimal(0)),
            "remitted": sum((r.get("remitted") or Decimal(0) for r in ctx["trust_rows"]), Decimal(0)),
            "to_remit": ctx["trust_outstanding"],
        }

        # One read of the review rows answers both counts: bank debits go to
        # the debit queue, everything else in REVIEW to the review queue
        # (the same split the two separate COUNTs used to make).
        from django.db.models import Count as _Count, Q as _Q
        _bank_debit = _Q(direction=Transaction.Direction.DEBIT,
                         channel=Transaction.Channel.BANK)
        _review = Transaction.objects.filter(
            allocation_status=Transaction.Status.REVIEW).aggregate(
            queue=_Count("pk", filter=~_bank_debit),
            debit=_Count("pk", filter=_bank_debit))
        ctx["queue_count"] = _review["queue"]
        ctx["debit_count"] = _review["debit"]
        ctx["pending_expenses"] = Expense.objects.filter(
            status=Expense.Status.PENDING).count()
        ctx["dup_count"] = PossibleDuplicate.objects.filter(resolved=False).count()
        ctx["member_count"] = Member.objects.filter(active=True).count()
        ctx["fund_count"] = Department.objects.filter(active=True).count()

        # --- "This Sabbath" snapshot: the latest Sabbath's recognised collection,
        # compared to the one before, with a short fund breakdown. Uses the same
        # income basis as the rest of the app (recognised credits, excluding the
        # envelope-twin rows) so it can never double-count. All grouped queries.
        import datetime as dt
        today = dt.date.today()
        last_sab = today - dt.timedelta(days=(today.weekday() - 5) % 7)  # most recent Sat
        prev_sab = last_sab - dt.timedelta(days=7)
        sab_base = (Transaction.objects.confirmed_credits()
                    .filter(excluded_from_income=False))
        from django.db.models import Sum as _SumAgg
        sab_this = (sab_base.filter(service_sabbath=last_sab)
                    .aggregate(t=_SumAgg("amount"))["t"] or Decimal(0))
        sab_prev = (sab_base.filter(service_sabbath=prev_sab)
                    .aggregate(t=_SumAgg("amount"))["t"] or Decimal(0))
        sab_delta = sab_this - sab_prev
        sab_pct = (float(sab_delta) / float(sab_prev) * 100) if sab_prev else None
        sab_funds = list(
            sab_base.filter(service_sabbath=last_sab, department__isnull=False)
            .values("department__name").annotate(t=_SumAgg("amount")).order_by("-t")[:4])
        sab_gifts = sab_base.filter(service_sabbath=last_sab).count()
        try:
            from envelopes.models import Envelope
            sab_envelopes = Envelope.objects.filter(date=last_sab).count()
        except Exception:
            from core.utils import log_exception as _lx; _lx('core/views.py')
            sab_envelopes = 0
        ctx["sabbath"] = {
            "date": last_sab, "prev_date": prev_sab,
            "total": sab_this, "prev_total": sab_prev,
            "delta": sab_delta, "pct": sab_pct,
            "up": sab_delta >= 0, "funds": sab_funds,
            "gifts": sab_gifts, "envelopes": sab_envelopes,
            "has_data": bool(sab_this or sab_gifts),
        }
        # remittance deadline alerts (item 5): surface overdue / due-soon trust
        # remittances so the treasurer is reminded ahead of the deadline.
        # Only when there is RECEIPTED trust outstanding to remit — unreceipted
        # bank credits are still pending formal receipt and are not yet a firm
        # remittance liability (same rule as the trust / remittance reports).
        from cashbook.models import RemittanceDeadline
        from reports.services import balances as _bal
        _today = __import__("datetime").date.today()
        _rd = RemittanceDeadline.objects.filter(remitted=False,
                                                deadline__gte=_today - __import__("datetime").timedelta(days=60))
        _receipted_out = sum(
            (r["to_remit"] for r in _bal.trust_summary()
             if r.get("to_remit") and r["to_remit"] > 0),
            __import__("decimal").Decimal(0))
        if _receipted_out > 0:
            ctx["remit_overdue"] = [d for d in _rd if d.is_overdue]
            ctx["remit_due_soon"] = [d for d in _rd if d.is_due_soon]
        else:
            ctx["remit_overdue"] = []
            ctx["remit_due_soon"] = []

        # --- pledge attention signals -----------------------------------------
        # Pledges are informational, but drafts awaiting approval and lapsed/
        # overdue pledges are things a treasurer should act on.
        try:
            from pledges.models import Pledge
            ctx["pledge_draft_count"] = Pledge.objects.filter(
                status=Pledge.Status.DRAFT).count()
            _open = Pledge.objects.filter(
                status__in=[Pledge.Status.ACTIVE, Pledge.Status.LAPSED]
            ).select_related("member", "campaign")
            ctx["pledge_overdue_count"] = sum(1 for p in _open if p.is_overdue)
        except Exception:
            from core.utils import log_exception as _lx; _lx('core/views.py')
            ctx["pledge_draft_count"] = 0
            ctx["pledge_overdue_count"] = 0

        # --- consolidated "needs attention" list ------------------------------
        # One place that surfaces everything quietly rotting, each with a count,
        # tone and link. Only non-zero items appear.
        from django.urls import reverse as _rev
        import datetime as _dt_mod
        from django.utils.translation import ngettext
        attention = []
        if ctx["queue_count"]:
            attention.append({"label": ngettext(
                    "giving item to allocate", "giving items to allocate", ctx["queue_count"]),
                "count": ctx["queue_count"], "tone": "warn",
                "url": _rev("queue"), "icon": "◷"})
        if ctx.get("debit_count"):
            attention.append({"label": ngettext(
                    "bank debit needs classification", "bank debits need classification", ctx["debit_count"]),
                "count": ctx["debit_count"], "tone": "warn",
                "url": _rev("debit_queue"), "icon": "◷"})
        if ctx["pending_expenses"]:
            attention.append({"label": ngettext(
                    "expense awaiting approval", "expenses awaiting approval", ctx["pending_expenses"]),
                "count": ctx["pending_expenses"], "tone": "warn",
                "url": _rev("expense_list") + "?status=PENDING", "icon": "✓"})
        if ctx["pledge_draft_count"]:
            attention.append({"label": ngettext(
                    "pledge awaiting approval", "pledges awaiting approval", ctx["pledge_draft_count"]),
                "count": ctx["pledge_draft_count"], "tone": "warn",
                "url": _rev("pledge_list") + "?status=DRAFT", "icon": "♡"})
        if ctx["remit_overdue"]:
            attention.append({"label": ngettext(
                    "overdue trust remittance", "overdue trust remittances", len(ctx["remit_overdue"])),
                "count": len(ctx["remit_overdue"]), "tone": "danger",
                "url": _rev("remittance_dashboard"), "icon": "⚠"})
        elif ctx["remit_due_soon"]:
            attention.append({"label": ngettext(
                    "remittance due soon", "remittances due soon", len(ctx["remit_due_soon"])),
                "count": len(ctx["remit_due_soon"]), "tone": "warn",
                "url": _rev("remittance_dashboard"), "icon": "⏲"})
        if ctx["pledge_overdue_count"]:
            attention.append({"label": ngettext(
                    "pledge past its end date", "pledges past their end dates", ctx["pledge_overdue_count"]),
                "count": ctx["pledge_overdue_count"], "tone": "muted",
                "url": _rev("pledge_list") + "?status=LAPSED", "icon": "♡"})
        # payments waiting on someone: drafts to approve, and cheques still
        # unpresented after a month (the ones that go stale if forgotten)
        try:
            from cashbook.models import PaymentInstrument
            from core import roles as _roles
            if _roles.can_view_payments(self.request.user):
                _today = _dt_mod.date.today()
                _drafts = PaymentInstrument.objects.filter(
                    status=PaymentInstrument.Status.DRAFT).count()
                if _drafts:
                    attention.append({"label": ngettext(
                            "payment awaiting approval", "payments awaiting approval", _drafts),
                        "count": _drafts, "tone": "warn",
                        "url": _rev("payment_register") + "?status=_awaiting",
                        "icon": "✎"})
                _old = PaymentInstrument.objects.filter(
                    status__in=PaymentInstrument.OUTSTANDING_STATES,
                    date_issued__lt=_today - _dt_mod.timedelta(days=30)).count()
                if _old:
                    attention.append({"label": ngettext(
                            "payment outstanding over 30 days", "payments outstanding over 30 days", _old),
                        "count": _old, "tone": "muted",
                        "url": _rev("payment_register") + "?status=_outstanding&sort=date_issued",
                        "icon": "⏲"})
        except Exception:  # noqa: BLE001 — the dashboard must still render
            from core.utils import log_exception as _lx
            _lx("dashboard payment signals")
        if ctx["dup_count"]:
            attention.append({"label": ngettext(
                    "possible duplicate to review", "possible duplicates to review", ctx["dup_count"]),
                "count": ctx["dup_count"], "tone": "muted",
                "url": _rev("member_duplicates"), "icon": "⧉"})
        from core.modules import links_on as _links_on
        ctx["attention"] = _links_on(attention)

        # multi-year trend, compared like-for-like THROUGH THE CURRENT MONTH so a
        # year still in progress isn't measured against full prior years.
        import json, datetime as _dt, calendar as _cal
        from decimal import Decimal
        from django.db.models import Sum
        from core.models import HistoricalYear, HistoricalMonth
        MN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep",
              "Oct", "Nov", "Dec"]
        today = _dt.date.today()
        cur_year, cur_month = today.year, today.month

        def _txn_through_month(year):
            ys = _dt.date(year, 1, 1)
            ye = _dt.date(year, cur_month, _cal.monthrange(year, cur_month)[1])
            cc = (Transaction.objects.confirmed_credits().filter(
                  date__gte=ys, date__lte=ye, excluded_from_income=False)
                  .aggregate(t=Sum("amount"))["t"] or Decimal(0))
            ct = (Transaction.objects.confirmed_credits().filter(
                  date__gte=ys, date__lte=ye, department__fund_type="TRUST",
                  excluded_from_income=False).aggregate(t=Sum("amount"))["t"] or Decimal(0))
            ce = spend.total(spend.NOT_LIABILITY, ys, ye)
            return cc, ct, ce

        hist_years = {h.year: h for h in HistoricalYear.objects.all()}
        hm_years = set(HistoricalMonth.objects.values_list("year", flat=True).distinct())
        trend, approx = [], False
        for y in sorted(set(hist_years) | hm_years | {cur_year}):
            if y == cur_year:
                cc, ct, ce = _txn_through_month(y)
            elif y in hm_years:
                a = (HistoricalMonth.objects.filter(year=y, month__lte=cur_month)
                     .aggregate(c=Sum("collection"), t=Sum("trust_fund"),
                                e=Sum("expenditure")))
                cc, ct, ce = (a["c"] or Decimal(0), a["t"] or Decimal(0),
                              a["e"] or Decimal(0))
            else:
                # annual-only history: pro-rate to the elapsed share of the year
                h = hist_years[y]; frac = Decimal(cur_month) / Decimal(12)
                cc, ct, ce = (h.collection * frac, h.trust_fund * frac,
                              h.expenditure * frac)
                approx = True
            if cc or ct or ce:
                trend.append({"year": y, "collection": float(cc),
                              "trust": float(ct), "expenditure": float(ce)})
        trend.sort(key=lambda t: t["year"])
        ctx["trend_json"] = safe_json(trend)
        ctx["has_trend"] = len(trend) >= 2
        ctx["trend_through"] = MN[cur_month - 1]
        ctx["trend_approx"] = approx
        return ctx


# ---- System configuration ----
from django.contrib import messages
from django.http import Http404, JsonResponse
from django.urls import reverse
from django.shortcuts import redirect, render
from django.views import View

from core.utils import safe_json
from core.permissions import (TreasurerRequiredMixin, ReadAccessMixin,
                              DataEntryRequiredMixin, ExecutiveAccessMixin,
                              ElderRequiredMixin)
from core.models import SiteConfig, SmsLog
from core.forms import SiteConfigForm


def _unplaced_setting_fields(form):
    """Bound SiteConfigForm fields that the settings template does NOT render in
    any tab — so the template can show them in a fallback "Other settings" panel
    rather than let them vanish (recommendation #74a). Self-maintaining: it reads
    the template and treats a field as placed if the template references it, in a
    tab's ``f.name in '…'`` allowlist, an ``f.name == '…'`` check, OR as an
    explicit ``form.<name>``. So a new setting shows up automatically — in its
    proper tab once added there, in the fallback panel until then — and is never
    silently unreachable.

    Detecting ``f.name ==`` matters: fields rendered that way used to be treated
    as unplaced, so they appeared AGAIN under Other settings. On save the browser
    posted both widgets and the later (unchanged) one won — pledge match mode
    and public submit mode looked like they "reverted" after every save.
    """
    import functools
    import pathlib
    import re

    @functools.lru_cache(maxsize=1)
    def _placed_names(mtime):
        tpl = pathlib.Path(__file__).resolve().parent.parent / "templates" / "settings.html"
        text = tpl.read_text()
        placed = set()
        for grp in re.findall(r"f\.name in '([^']+)'", text):
            placed |= set(grp.split())
        placed |= set(re.findall(r"f\.name\s*==\s*'([a-z0-9_]+)'", text))
        placed |= set(re.findall(r"form\.([a-z0-9_]+)", text))
        return placed

    tpl = pathlib.Path(__file__).resolve().parent.parent / "templates" / "settings.html"
    placed = _placed_names(tpl.stat().st_mtime)
    return [form[name] for name in form.fields if name not in placed]


class SettingsView(TreasurerRequiredMixin, View):
    right = "manage_channels"
    template_name = "settings.html"

    def get(self, request):
        cfg = SiteConfig.get()
        return self._render(request, cfg, SiteConfigForm(instance=cfg))

    def _render(self, request, cfg, form):
        from .settings_inputs import settings_revision
        from core.models import TelegramProfile
        from django.contrib.auth.models import User
        from core.roles import role_label
        mine = TelegramProfile.objects.filter(user=request.user).first()
        tg_users = []
        # Two queries for the whole list, not two per user: `telegram_profile`
        # is a reverse one-to-one that was being fetched per row, and
        # `role_label` reads the user's groups. This page grows with the staff
        # list, so on a church with real user accounts it was the fund register
        # problem again in a different place.
        staff = (User.objects.filter(is_active=True)
                 .select_related("telegram_profile")
                 .prefetch_related("groups")
                 .order_by("username"))
        for u in staff:
            prof = getattr(u, "telegram_profile", None)
            tg_users.append({"name": u.get_full_name() or u.username,
                             "role": role_label(u),
                             "has_pin": bool(prof and prof.pin)})
        camp_progress = None
        if cfg.camp_offering_goal and cfg.camp_offering_fund_id:
            from reports.views import _camp_goal_records
            import datetime as _dt
            rows = _camp_goal_records(_dt.date.today().year)
            camp_progress = next((r for r in rows if r["kind"] == "Offering (trust)"), None)
        from giving.services.contrib_link import absolute_url, callback_url
        from giving.services.contrib_link import payment_ready as contrib_payment_ready
        contrib_ready, contrib_ready_reason = contrib_payment_ready(cfg)
        from core.models import OffsiteBackup
        from core.services import offsite
        offsite_level, offsite_health = offsite.health(OffsiteBackup.get())
        from core.services.email import platform_fallback
        from core.services.backup import web_restore_allowed
        return render(request, self.template_name, {
            "form": form, "platform_email": platform_fallback(cfg),
            "settings_revision": request.POST.get("settings_revision") or settings_revision(form),
            "web_restore_allowed": web_restore_allowed(request.user),
            "offsite_level": offsite_level, "offsite_health": offsite_health,
            "unplaced_settings": _unplaced_setting_fields(form),
            "recent_sms": SmsLog.objects.all()[:10],
            "cbs_webhook_url": absolute_url(reverse("cbs_webhook"), request, cfg),
            "stk_callback_url": callback_url(request, cfg),
            "stk_giver_update_url": absolute_url(reverse("stk_giver_update"), request, cfg),
            "contrib_prompt_ready": contrib_ready,
            "contrib_prompt_reason": contrib_ready_reason,
            "has_telegram_pin": bool(mine and mine.pin),
            "telegram_users": tg_users,
            "camp_offering_progress": camp_progress,
        })

    def post(self, request):
        from urllib.parse import urlencode

        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email
        from django.db import transaction

        from .modules import is_writable
        from .settings_inputs import settings_revision

        cfg = SiteConfig.get()
        if "send_test" in request.POST:
            from core.services.sms import send_sms
            from members.models import normalize_phone
            to = normalize_phone(request.POST.get("test_to"))
            if not is_writable("messaging"):
                messages.error(request, "Messaging is switched off or read-only.")
            elif not to:
                messages.error(request, "Enter a valid mobile number for the test SMS.")
            else:
                log = send_sms(to, "Test message from the church treasury system.", cfg)
                messages.info(request, f"Test SMS: {log.get_status_display()} — {log.response[:120]}")
            return redirect(reverse("settings") + "?tab=sms")

        # Lock a fresh row so two treasurers cannot pass a stale-page check
        # together. Keep validation separate from the request's cached config.
        # Release the lock before rendering or making any external test calls.
        with transaction.atomic(using=cfg._state.db):
            locked = SiteConfig.objects.select_for_update().get(pk=cfg.pk)
            form = SiteConfigForm(request.POST, instance=locked)
            revision = request.POST.get("settings_revision")
            if revision and revision != settings_revision(form):
                form.add_error(None, "Settings changed since you opened this page. Reload and review "
                                     "the latest values before saving.")
            if "test_llm" in request.POST and not is_writable("assistant"):
                form.add_error(None, "Assistant is switched off or read-only.")
            if "test_email" in request.POST:
                from email.utils import parseaddr
                to = (request.POST.get("email_test_to") or "").strip()
                try:
                    if not to:
                        to = parseaddr(request.POST.get("email_from") or "")[1]
                    validate_email(to)
                except (ValueError, ValidationError):
                    form.add_error(None, "Enter a valid recipient for the test email.")
            if form.is_valid():
                cfg = form.save()
        if form.errors:
            return self._render(request, cfg, form)
        if "test_email" in request.POST:
            from core.services.email import test_email
            ok, detail = test_email(to, cfg)
            (messages.success if ok else messages.error)(
                request, f"Email test {'sent' if ok else 'failed'} — {detail}")
            return redirect(reverse("settings") + "?tab=email")
        if "test_llm" in request.POST:
            from core.services.assistant import test_llm
            ok, detail = test_llm(cfg)
            if ok:
                messages.success(request, f"Assistant LLM is working — the model replied: "
                                          f"\u201c{detail}\u201d")
            else:
                messages.error(request, f"Assistant LLM test failed — {detail}")
            return redirect(reverse("settings") + "?tab=assistant")
        if "test_daraja" in request.POST:
            from core.services.daraja import test_connection
            ok, detail = test_connection(cfg)
            (messages.success if ok else messages.error)(
                request, f"Daraja {'connected' if ok else 'test failed'} — {detail}")
            return redirect(reverse("settings") + "?tab=channels")
        messages.success(request, "Settings saved.")
        tab = (request.POST.get("active_tab") or "").strip()
        return redirect(reverse("settings") + ("?" + urlencode({"tab": tab}) if tab else ""))


class MemberSearchView(DataEntryRequiredMixin, View):
    """JSON typeahead for contributor name fields (up to 5 suggestions).

    Searches ALTERNATE phone numbers (`MemberPhone`) as well as the primary
    one. A member who pays from a second line is still that member — the
    `MemberPhone` table exists precisely to record that, and
    `match_or_create_member()` has always matched a bank narration against it.
    But this search only ever looked at `Member.phone`, so a treasurer typing
    the very number that appears in the narration in front of them would find
    nobody, and would be pushed into creating a duplicate for a person the
    system already knew.
    """

    def get(self, request):
        from django.db.models import Q
        from members.models import Member
        q = (request.GET.get("q") or "").strip()
        if len(q) < 2:
            return JsonResponse({"results": []})
        # Numbers are normalised on save (0712… is stored as 254712…), so the
        # form the treasurer is certain to type is the one that would not have
        # matched. Both are tried.
        match = Q(name__icontains=q) | Q(phone__icontains=q) \
            | Q(phones__number__icontains=q)
        from members.models import phone_search_variants
        for variant in phone_search_variants(q):
            match |= (Q(phone__icontains=variant)
                      | Q(phones__number__icontains=variant))
        qs = (Member.objects.filter(active=True).filter(match)
              .distinct()
              .select_related("dev_group")
              .prefetch_related("phones")
              .order_by("name")[:5])
        from core.rights import display_phone
        results = []
        for m in qs:
            phone = m.receipt_phone or m.phone or ""
            dg = m.dev_group
            results.append({
                "id": m.id,
                "name": m.name,
                "phone": display_phone(request.user, phone),
                "type": m.get_member_type_display() if m.member_type else "",
                "dev_group": dg.id if dg else None,
                "dev_group_label": dg.label if dg else "",
            })
        return JsonResponse({"results": results})


class NextReceiptView(DataEntryRequiredMixin, View):
    """Return the next sequential envelope receipt number — used only to
    PRE-FILL the entry grid's first row (which the cashier can freely
    overtype); it also steers clear of numbers another open batch has already
    claimed, so two treasurers working concurrently are less likely to land
    on the same suggestion (the authoritative duplicate check still runs at
    Submit/Approve/Post regardless)."""

    def get(self, request):
        from envelopes.models import Envelope, EnvelopeBatch, EnvelopeBatchRow
        nums = []
        for r in Envelope.objects.values_list("receipt_no", flat=True):
            digits = "".join(ch for ch in str(r) if ch.isdigit())
            if digits:
                nums.append(int(digits))
        for r in (EnvelopeBatchRow.objects
                  .exclude(batch__status__in=[EnvelopeBatch.Status.POSTED,
                                              EnvelopeBatch.Status.REJECTED])
                  .values_list("receipt_no", flat=True)):
            digits = "".join(ch for ch in str(r) if ch.isdigit())
            if digits:
                nums.append(int(digits))
        nxt = (max(nums) + 1) if nums else 1
        return JsonResponse({"next": str(nxt)})


class TableStateView(LoginRequiredMixin, View):
    """Get/set one keyed slice of the current user's
    ``UserPreference.table_state`` — a small, generic per-user layout store
    (column order/visibility/width/pinned columns, sort, filters) any
    data-grid template can use; a preference is tied to the *account*, so it
    follows the person across devices and is restored automatically on every
    future login, not just cached in one browser. First real consumer: the
    envelope ledger entry grid's customisable columns.

    ``table_key`` is a short slug the calling template picks (e.g.
    ``"envelope_ledger_grid"``); the stored value is whatever JSON object the
    caller sends — this view doesn't interpret its shape, only stores it."""

    def get(self, request, table_key):
        from core.models import UserPreference
        pref = UserPreference.get_for(request.user)
        state = (pref.table_state or {}).get(table_key) or {}
        return JsonResponse({"ok": True, "state": state})

    def post(self, request, table_key):
        import json
        from core.models import UserPreference
        try:
            state = json.loads(request.body.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "Invalid JSON."}, status=400)
        if not isinstance(state, dict):
            return JsonResponse({"ok": False, "error": "State must be an object."},
                                status=400)
        pref = UserPreference.get_for(request.user)
        ts = dict(pref.table_state or {})
        ts[table_key] = state
        pref.table_state = ts
        pref.save(update_fields=["table_state"])
        return JsonResponse({"ok": True})


class DepartmentBalanceView(DataEntryRequiredMixin, View):
    """JSON: a department's available balance for the expense form to show on
    selection. Reads the CANONICAL single-fund calculation
    (reports.services.balances.fund_balance_parts — the fund_balance registry
    metric's basis), so this figure always equals the fund's balance on the
    departments page and every report. The previous inline calculation here had
    drifted: it still counted reversed/reversal credits as receipts, excluded
    remittance expenses from spend, and ignored refunds — overstating the
    available balance whenever any of those existed."""

    def get(self, request):
        from departments.models import Department
        from reports.services.balances import spendable_balance_parts
        try:
            dept = Department.objects.get(pk=request.GET.get("id"))
        except (Department.DoesNotExist, ValueError, TypeError):
            return JsonResponse({"ok": False})
        # SPENDABLE, not single-fund: sub-accounts that collect for this fund
        # are rolled in, so this equals what the save-time overdraw guard
        # (cashbook.views._fund_available) will enforce. Showing one figure and
        # enforcing another is how a treasurer gets refused by a balance the
        # page told them they had.
        p = spendable_balance_parts(dept)
        budget = None
        from core.models import SiteConfig
        if SiteConfig.get().warn_budget_overspend:
            import datetime as _dt
            from reports.services.budget import fund_budget_position
            try:
                year = int(request.GET.get("year") or _dt.date.today().year)
            except ValueError:
                year = _dt.date.today().year
            # On an edit the page passes the expense's id, so it and its linked
            # charge are left out, exactly as the save-time check does.
            exclude = []
            try:
                eid = int(request.GET.get("exclude") or 0)
            except ValueError:
                eid = 0
            if eid:
                from cashbook.models import Expense
                exclude = [eid] + list(Expense.objects.filter(charge_for_id=eid)
                                       .values_list("pk", flat=True))
            pos = fund_budget_position(dept, year, exclude_expense_id=exclude or None)
            if pos:
                budget = {"fund": pos["fund"].name, "year": pos["year"],
                          "budget": float(pos["budget"]), "spent": float(pos["spent"]),
                          "pending": float(pos["pending"]),
                          "available": float(pos["available"])}
        return JsonResponse({
            "budget": budget,
            "ok": True, "name": dept.name,
            "fund_type": "Trust" if dept.is_trust else "Local",
            "opening": float(p["opening"] or 0),
            "receipts": float(p["receipts"]), "spent": float(p["spent"]),
            "refunded": float(p["refunded"]),
            "transfers_in": float(p["transfers_in"]),
            "transfers_out": float(p["transfers_out"]),
            "own_balance": float(p["own_balance"]),
            "children": [{"name": c["department"].name,
                          "balance": float(c["balance"])}
                         for c in p["children"]],
            "balance": float(p["balance"])})


class AssistantView(ReadAccessMixin, View):
    """Chat-style assistant page. Optional URL params (report_key, start, end,
    element, q) let a report's 'Ask AI' button open the assistant already aware
    of what the user was looking at."""
    def get(self, request):
        from .services.assistant import SUGGESTIONS, suggestions_for
        from core.models import SiteConfig
        from core.reporting import registry
        cfg = SiteConfig.get()
        report_key = request.GET.get("report_key", "")
        report = registry.get(report_key) if report_key else None
        if report is not None and not report.allows(request.user):
            report_key, report = "", None      # not theirs to ask about
        provider_label = ""
        if cfg.llm_enabled:
            try:
                provider_label = cfg.get_llm_provider_display()
            except Exception:
                provider_label = cfg.llm_provider or ""
            if cfg.llm_model:
                provider_label = f"{provider_label} · {cfg.llm_model}"
        ctx = {
            "suggestions": SUGGESTIONS,
            "suggestion_groups": suggestions_for(request.user),
            "llm_on": bool(cfg.llm_enabled and cfg.llm_api_key),
            "llm_enabled_flag": cfg.llm_enabled,
            "llm_has_key": bool(cfg.llm_api_key),
            "llm_provider_label": provider_label,
            "ctx_report_key": report_key,
            "ctx_report_title": report.title if report is not None else report_key,
            "ctx_start": request.GET.get("start", ""),
            "ctx_end": request.GET.get("end", ""),
            "ctx_element": request.GET.get("element", ""),
            "ctx_prefill": request.GET.get("q", ""),
        }
        return render(request, "assistant.html", ctx)


class AssistantAskView(ReadAccessMixin, View):
    """Answer one question as JSON. Accepts optional report context (report_key,
    period, element) so the assistant answers questions about the report the user
    is currently viewing without them restating what they mean."""
    def post(self, request):
        import json as _json
        from .services import assistant
        try:
            payload = _json.loads(request.body.decode() or "{}")
        except Exception:
            from core.utils import log_exception as _lx; _lx('core/views.py')
            payload = {"q": request.POST.get("q", "")}
        # one question, not a document: also bounds what reaches an AI provider
        q = str(payload.get("q", "") or "")[:1000]
        report_key = payload.get("report_key")
        period = payload.get("period")
        element = payload.get("element")
        # Prior turns from the chat UI — text only, capped in the LLM layer.
        history = payload.get("history") or []
        if not isinstance(history, list):
            history = []
        if report_key:
            from core.reporting import registry
            report = registry.get(report_key)
            if report is not None and not report.allows(request.user):
                return JsonResponse({
                    "text": "That report isn't one you can open, so I can't "
                            "answer about it.",
                    "source": "fallback", "source_label": "No access"})
        try:
            if report_key or element:
                # report-context-aware answering via the Knowledge Service
                from .services.assistant_knowledge import answer_with_context
                data = answer_with_context(q, report_key=report_key,
                                           period=period, element=element,
                                           user=request.user, history=history)
            else:
                data = assistant.answer(q, request.user, history=history)
        except Exception as exc:
            from core.utils import log_exception as _lx; _lx('core/views.py')
            data = {
                "text": f"Sorry — I hit an error answering that ({type(exc).__name__}).",
                "source": "fallback",
                "source_label": "Error",
            }
        return JsonResponse(data)


class FundSearchView(ReadAccessMixin, View):
    """Typeahead for fund pickers. scope=income adds split funds as single
    options; scope=expense restricts to expense-eligible funds."""
    def get(self, request):
        from departments.models import expense_departments, income_departments, Department
        q = (request.GET.get("q") or "").strip().lower()
        scope = request.GET.get("scope", "income")
        results = []
        if scope == "expense":
            depts = expense_departments()
        else:
            depts = income_departments()
        for d in depts:
            if not q or q in d.name.lower():
                tag = "Trust" if d.is_trust else "Local"
                results.append({"key": f"d:{d.id}", "id": d.id, "label": d.name,
                                "name": d.name, "tag": tag,
                                "dev": d.category == Department.Category.DEVELOPMENT})
        if scope == "income":
            from giving.models import SplitFund
            for s in SplitFund.objects.filter(active=True):
                if not q or q in s.name.lower():
                    results.append({"key": f"s:{s.id}", "id": s.id,
                                    "label": f"{s.name} (split)",
                                    "name": f"{s.name} (split)", "tag": "Split"})
        results.sort(key=lambda r: r["label"].lower())
        return JsonResponse({"results": results[:20]})


class DevGroupSearchView(ReadAccessMixin, View):
    """Typeahead for development group numbers / labels."""

    def get(self, request):
        from departments.models import DevelopmentGroup
        q = (request.GET.get("q") or "").strip().lower()
        qs = DevelopmentGroup.objects.filter(active=True).order_by("number")
        results = []
        for g in qs:
            label = g.label
            hay = f"{g.number} {label}".lower()
            if not q or q in hay:
                results.append({
                    "id": g.id, "name": label, "label": label,
                    "number": g.number,
                })
            if len(results) >= 20:
                break
        return JsonResponse({"results": results})


class GlobalSearchView(ReadAccessMixin, View):
    """Server-backed search across records (members, funds, staff advances,
    expenses, recent receipts) for the command palette — so a search finds the
    actual thing, not just a page. Capped per category for speed."""
    def get(self, request):
        from django.db.models import Q
        from django.urls import reverse
        from reports.legacy_redirects import report_url
        q = (request.GET.get("q") or "").strip()
        out = []
        if len(q) < 2:
            return JsonResponse({"results": out})
        ql = q.lower()

        # Members ---------------------------------------------------------
        try:
            from members.models import Member
            mqs = (Member.objects.filter(
                Q(name__icontains=q) | Q(phone__icontains=q) |
                Q(envelope_no__icontains=q))
                .order_by("name")[:6])
            for m in mqs:
                sub = " · ".join(filter(None, [
                    m.phone or "", f"Env {m.envelope_no}" if getattr(m, "envelope_no", "") else ""]))
                out.append({"label": m.name, "sublabel": sub or "Member",
                            "group": "Members", "icon": "👤",
                            "href": report_url("report_member", m.id)})
        except Exception:  # noqa: BLE001
            pass

        # Funds / departments --------------------------------------------
        try:
            from departments.models import Department
            for d in Department.objects.filter(name__icontains=q).order_by("name")[:6]:
                out.append({"label": d.name,
                            "sublabel": ("Trust fund" if d.is_trust else "Local fund")
                            + (" · closed" if d.status != "ACTIVE" else ""),
                            "group": "Funds", "icon": "🏦",
                            "href": report_url("report_fund", d.id)})
        except Exception:  # noqa: BLE001
            pass

        # Staff advances --------------------------------------------------
        try:
            from cashbook.models import StaffAdvance
            for a in (StaffAdvance.objects.filter(
                    Q(staff_name__icontains=q) | Q(purpose__icontains=q) |
                    Q(reference__icontains=q)).order_by("-date_issued")[:6]):
                out.append({"label": f"Advance · {a.staff_name}",
                            "sublabel": f"{a.department.name} · {a.get_status_display()} · "
                                        f"bal {a.balance:,.0f}",
                            "group": "Staff advances", "icon": "💵",
                            "href": reverse("advance_detail", args=[a.id])})
        except Exception:  # noqa: BLE001
            pass

        # Expenses --------------------------------------------------------
        try:
            from cashbook.models import Expense
            for x in (Expense.objects.filter(
                    Q(description__icontains=q) | Q(claimant__icontains=q) |
                    Q(voucher_no__icontains=q)).select_related("department")
                    .order_by("-date")[:6]):
                out.append({"label": x.description,
                            "sublabel": f"{x.department.name} · {x.date:%d %b %Y} · "
                                        f"KSh {x.amount:,.0f}",
                            "group": "Expenses", "icon": "🧾",
                            "href": reverse("expense_detail", args=[x.id])})
        except Exception:  # noqa: BLE001
            pass

        # Recent receipts by reference / payer ----------------------------
        try:
            from giving.models import Transaction
            for t in (Transaction.objects.filter(
                    Q(reference__icontains=q) | Q(payer_name__icontains=q) |
                    Q(mpesa_ref__icontains=q) | Q(core_ref__icontains=q)).select_related("department")
                    .order_by("-date")[:6]):
                who = t.payer_name or t.reference or "Receipt"
                out.append({"label": who,
                            "sublabel": f"{t.department.name if t.department else 'Unallocated'} · "
                                        f"{t.date:%d %b %Y} · KSh {t.amount:,.0f}",
                            "group": "Receipts", "icon": "↘",
                            "href": reverse("transaction_list") + f"?q={who}"})
        except Exception:  # noqa: BLE001
            pass

        return JsonResponse({"results": out[:30]})


class InboxView(ReadAccessMixin, View):
    """One list of everything waiting on this user, across every work queue
    they may act on (recommendation B1). See core.services.inbox."""
    template_name = "core/inbox.html"

    def get(self, request):
        from core.services.inbox import build_inbox, sort_items
        if not SiteConfig.get().inbox_enabled:
            raise Http404("The Inbox is turned off in Settings.")
        how = "largest" if request.GET.get("sort") == "largest" else "oldest"
        sources = build_inbox(request, order=how)
        only = request.GET.get("source") or ""
        shown = [s for s in sources if not only or s.key == only]
        return render(request, self.template_name, {
            "sources": sources, "items": sort_items(shown, how), "sort": how,
            "only": only, "total": sum(s.total for s in sources),
            "shown_total": sum(s.total for s in shown),
            "shown_listed": sum(len(s.items) for s in shown),
        })


class InboxCountView(ReadAccessMixin, View):
    """The sidebar's Inbox number, fetched after the page loads so it adds no
    queries to every page render."""

    def get(self, request):
        from core.services.inbox import inbox_total
        if not SiteConfig.get().inbox_enabled:
            return JsonResponse({"total": 0})
        return JsonResponse({"total": inbox_total(request)})


class ControlsView(TreasurerRequiredMixin, View):
    """Treasury controls: lock/unlock accounting periods and review possible
    duplicate entries."""
    right = "lock_periods"
    template_name = "controls.html"

    @staticmethod
    def _year(value):
        year = int(value)
        if not 1000 <= year < 9999:
            raise ValueError
        return year

    @staticmethod
    def _rows(year):
        from reports.services import balances
        # A permanent close must read fresh figures, even on servers with a
        # process-local dashboard cache. Each sub-account earns its own line.
        rows = balances._department_summary_impl(
            dt.date(year, 1, 1), dt.date(year, 12, 31), consolidated=False)
        for row in rows:
            row["closing"] = row["closing"].quantize(Decimal("0.01"))
        return rows

    @staticmethod
    def _proposal(rows):
        return {str(r["department"].pk): str(r["closing"]) for r in rows}

    def get(self, request):
        import calendar
        from django.db.models import Exists, OuterRef
        from .models import FundCarryForward, PeriodLock, YearEndClose
        from core.services.period_close import period_close_checklist, checklist_all_clear
        today = timezone.localdate()
        try:
            year = self._year(request.GET.get("year") or request.GET.get("close_year") or today.year)
            checklist_month = int(request.GET.get("checklist_month") or today.month)
            if not 1 <= checklist_month <= 12:
                raise ValueError
            # First-year churches should see this year's actual balances, not
            # a pre-go-live year containing only the founding amounts.
            default_year = year
            if not request.GET.get("year") and Transaction.objects.filter(
                    date__year=today.year - 1).exists():
                default_year = today.year - 1
            close_year = self._year(request.GET.get("close_year") or default_year)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("Select a valid year and month.")

        # The selector, status and history all need the same short list. Resolve
        # pending vs final in SQL without loading each year's fund balances.
        lines = FundCarryForward.objects.filter(close_id=OuterRef("pk"))
        records = {c.year: c for c in YearEndClose.objects.select_related(
            "closed_by", "confirmed_by").annotate(finalized=Exists(lines)).order_by("-year")}
        closes = [c for c in records.values() if c.finalized]
        latest = closes[0] if closes else None
        covered = bool(latest and year <= latest.year)
        locks = {l.month: l for l in PeriodLock.objects.filter(year=year).select_related("locked_by")}
        months = [{"num": m, "name": calendar.month_name[m], "lock": covered or locks.get(m)}
                  for m in range(1, 13)]
        checklist = None
        if not covered and checklist_month not in locks:
            checklist = period_close_checklist(year, checklist_month)

        close = records.get(close_year)
        closed = bool(close and close.finalized)
        pending = close if close and not closed else None
        if closed:
            # Read the signed amounts, never a recomputation using today's funds.
            rows = [{"department": line.department, "is_trust": line.department.is_trust,
                     "closing": line.closing_balance}
                    for line in close.lines.select_related("department__parent")]
        else:
            rows = self._rows(close_year)
        total = sum((r["closing"] for r in rows), Decimal(0))
        # The cash-book carry forward and the journal are independent.
        # Compare the founding lines per fund, even if two errors cancel out.
        opening_differences = 0
        if not closed and rows:
            from ledger.models import JournalLine
            posted = (JournalLine.objects.filter(
                entry__source_type="opening", account__system_key="CASH",
                entry__date__lte=dt.date(close_year, 12, 31))
                .values("department_id").annotate(dr=Sum("debit"), cr=Sum("credit")))
            opening = {line["department_id"]: (line["dr"] - line["cr"]).quantize(Decimal("0.01"))
                       for line in posted}
            opening_differences = sum(
                opening.get(r["department"].pk, 0) != (r["department"].opening_balance or 0)
                for r in rows)
        return render(request, self.template_name, {
            "opening_differences": opening_differences,
            "locked_count": 12 if covered else len(locks),
            "month_lock": locks.get(checklist_month),
            "checklist_issues": sum(not i["ok"] and not i.get("advisory") for i in checklist or ()),
            "checklist_passed": sum(i["ok"] for i in checklist or ()),
            "can_scan_duplicates": ControlsDuplicatesView.allow_check(request.user),
            "year": year, "months": months, "covered_by_close": covered,
            "years": sorted({*range(today.year - 4, today.year + 2), year, close_year,
                             *records}, reverse=True),
            "close_year": close_year,
            "can_close": today >= dt.date(close_year, 12, 31),
            "later_close": latest if latest and latest.year > close_year else None,
            "cf_rows": rows, "cf_total": total, "closes": closes,
            "is_closed": closed, "pending_close": pending,
            "proposal_changed": bool(pending and pending.proposed_balances != self._proposal(rows)),
            "checklist_month": checklist_month,
            "checklist_month_name": calendar.month_name[checklist_month],
            "checklist": checklist,
            "checklist_all_clear": checklist_all_clear(checklist) if checklist else True,
        })

    @transaction.atomic
    def post(self, request):
        from .models import PeriodLock, YearEndClose
        action = request.POST.get("action")
        annual = action in ("close_year", "reopen_year", "confirm_close", "cancel_close")
        if not annual and action not in ("lock", "unlock"):
            return HttpResponseBadRequest("Select a valid control action.")
        try:
            year = self._year(request.POST.get("close_year" if annual else "year"))
            if not annual:
                month = int(request.POST.get("month"))
                first = dt.date(year, month, 1)
                close_year = self._year(request.POST.get("close_year") or year)
        except (TypeError, ValueError):
            return HttpResponseBadRequest("Select a valid year and month.")
        # The per-church singleton exists even when no year has been closed.
        # Serialize close, confirm, reopen and unlock against this same row.
        cfg, _ = SiteConfig.objects.select_for_update().get_or_create(pk=1)
        if annual:
            self._year_action(request, year, action, cfg.require_dual_yearend)
            return redirect(f"{reverse('controls')}?year={year}&close_year={year}#year-end")
        target = (f"{reverse('controls')}?year={year}&checklist_month={month}"
                  f"&close_year={close_year}#checklist")
        if YearEndClose.effective().filter(year__gte=year).exists():
            messages.error(request, "A closed year covers this month. Re-open the year first.")
        elif action == "lock":
            _, created = PeriodLock.objects.get_or_create(
                year=year, month=month,
                defaults=dict(locked_by=request.user,
                              note=request.POST.get("note", "").strip()[:200]))
            if created:
                messages.success(request, f"Locked {first:%B %Y}.")
            else:
                messages.info(request, f"{first:%B %Y} is already locked.")
        elif not request.user.is_superuser:
            messages.error(request, "Only an administrator can unlock a period.")
        else:
            count, _ = PeriodLock.objects.filter(year=year, month=month).delete()
            if count:
                messages.success(request, f"Unlocked {first:%B %Y}.")
            else:
                messages.info(request, f"{first:%B %Y} is already open.")
        return redirect(target)

    def _year_action(self, request, year, action, dual):
        from .models import PeriodLock, YearEndClose, FundCarryForward
        close = YearEndClose.objects.select_for_update().filter(year=year).first()
        closed = bool(close and close.is_effective)
        if action == "cancel_close":
            if close and not closed and (close.closed_by_id == request.user.pk
                                         or request.user.is_superuser):
                close.delete()
                messages.success(request, "Pending close cancelled. Monthly locks were preserved.")
            else:
                messages.error(request, "Only the initiator or an administrator can cancel a pending close.")
            return
        if YearEndClose.effective().filter(year__gt=year).exists():
            messages.error(request, "A later year is already closed. Re-open later years first.")
            return
        if action == "reopen_year":
            if not request.user.is_superuser or not closed:
                messages.error(request, "Only an administrator can re-open a closed year.")
                return
            close.delete()
            PeriodLock.objects.filter(year=year).delete()
            messages.success(request, f"Year {year} re-opened and unlocked.")
            return
        if closed:
            messages.info(request, f"{year} is already closed.")
            return
        if timezone.localdate() < dt.date(year, 12, 31):
            messages.error(request, f"Review the figures now and close from 31 December {year}.")
            return
        if action == "close_year" and close:
            messages.info(request, f"{year} is awaiting confirmation by a second treasurer.")
            return
        if action == "confirm_close":
            if close is None:
                messages.error(request, f"No pending close for {year}.")
                return
            if close.closed_by_id == request.user.pk:
                messages.error(request, "A second, different treasurer must confirm the close.")
                return

        rows = self._rows(year)
        if not rows:
            messages.error(request, "There are no funds to carry forward. Check fund setup first.")
            return
        total = sum((r["closing"] for r in rows), Decimal(0))
        if close:
            # The total alone cannot detect money moving between funds. Legacy
            # pending proposals have no per-fund snapshot and need fresh review.
            if close.proposed_balances != self._proposal(rows):
                messages.error(request, "The original fund balances cannot be verified. "
                               "Cancel the pending close and review the figures again.")
                return
            close.confirmed_by = request.user
            close.confirmed_at = timezone.now()
            close.total_carried = total
            close.proposed_balances = None
            close.save(update_fields=["confirmed_by", "confirmed_at", "total_carried",
                                      "proposed_balances"])
        else:
            close = YearEndClose.objects.create(
                year=year, closed_by=request.user, total_carried=total,
                note=request.POST.get("note", "")[:200],
                proposed_balances=self._proposal(rows) if dual else None)
            if dual:
                messages.warning(request, f"Year {year} close initiated. A second treasurer "
                                  "must confirm before the balances and months are locked.")
                return
        FundCarryForward.objects.bulk_create([
            FundCarryForward(close=close, department=r["department"],
                             closing_balance=r["closing"]) for r in rows])
        for m in range(1, 13):
            PeriodLock.objects.get_or_create(
                year=year, month=m, defaults=dict(locked_by=request.user,
                                                 note=f"Year {year} closed"))
        self._snapshot_historical_year(year)
        messages.success(
            request, f"Year {year} closed. {len(rows)} fund balance(s) carried forward "
                     f"to {year + 1} and the year's months were locked.")

    def _snapshot_historical_year(self, y):
        """On year close, record (or refresh) the year's collection / trust /
        expenditure totals as a HistoricalYear, and a per-month breakdown as
        HistoricalMonth rows, so closed years feed the multi-year comparison
        automatically going forward."""
        import datetime as dt
        from decimal import Decimal
        from django.db.models import Sum
        from django.db.models.functions import ExtractMonth
        from giving.models import Transaction
        from .models import HistoricalYear, HistoricalMonth
        s, e = dt.date(y, 1, 1), dt.date(y, 12, 31)
        coll = (Transaction.objects.confirmed_credits().filter(
                date__gte=s, date__lte=e, excluded_from_income=False)
                .aggregate(t=Sum("amount"))["t"] or Decimal(0))
        trust = (Transaction.objects.confirmed_credits().filter(
                 date__gte=s, date__lte=e, department__fund_type="TRUST",
                 excluded_from_income=False)
                 .aggregate(t=Sum("amount"))["t"] or Decimal(0))
        exp = spend.total(spend.NOT_LIABILITY, s, e)
        HistoricalYear.objects.update_or_create(
            year=y, defaults=dict(collection=coll, trust_fund=trust,
                                  expenditure=exp, note=f"Captured at year-end close of {y}"))
        # per-month detail for seasonality
        def by_month(qs):
            return {r["m"]: r["t"] for r in qs.annotate(m=ExtractMonth("date"))
                    .values("m").annotate(t=Sum("amount"))}
        mc = by_month(Transaction.objects.confirmed_credits().filter(
            date__gte=s, date__lte=e, excluded_from_income=False))
        mt = by_month(Transaction.objects.confirmed_credits().filter(
            date__gte=s, date__lte=e, department__fund_type="TRUST",
            excluded_from_income=False))
        me = {m: amount for (_, m), amount in
              spend.by_month(spend.NOT_LIABILITY, s, e).items()}
        # A previously populated month can now be empty after correction.
        # Replace all twelve together so the new snapshot cannot retain old activity.
        HistoricalMonth.objects.filter(year=y).delete()
        HistoricalMonth.objects.bulk_create([
            HistoricalMonth(year=y, month=m, collection=mc.get(m, 0),
                            trust_fund=mt.get(m, 0), expenditure=me.get(m, 0))
            for m in range(1, 13)])


def _duplicate_expenses(year=None):
    """Likely duplicate expenses: same Sabbath week + same person paid (claimant)
    + same amount + same fund + same description. Grouping by the Sabbath (rather
    than the whole month) keeps the flag tight — only re-entries within the same
    counting week show up. Bank / M-Pesa charges are excluded — they're naturally
    identical across many payments and would flood the list with false positives."""
    from cashbook.models import Expense
    from core.utils import sabbath_of
    expenses = (Expense.objects.exclude(category=Expense.Category.BANK_CHARGE)
                .exclude(status=Expense.Status.REJECTED))
    if year:
        expenses = expenses.filter(date__range=(dt.date(year, 1, 1) - dt.timedelta(days=6),
                                               dt.date(year, 12, 31) + dt.timedelta(days=6)))
    rows = expenses.values("id", "date", "amount", "department_id", "department__name",
                           "description", "claimant", "payee", "voucher_no").iterator()
    # Bank / M-Pesa charges are naturally identical across many payments and would
    # flood the list with false positives. We already drop the BANK_CHARGE
    # category above; also drop anything whose description reads as a transaction
    # charge, in case a charge was recorded under a different category.
    def _is_charge(desc):
        d = (desc or "").lower()
        return ("transaction charge" in d or "m-pesa charge" in d
                or "mpesa charge" in d or "bank charge" in d
                or "withdrawal charge" in d or "paybill charge" in d)
    buckets = {}
    for r in rows:
        if _is_charge(r["description"]):
            continue
        key = (sabbath_of(r["date"]), r["amount"], r["department_id"],
               " ".join(r["description"].casefold().split()),
               " ".join((r["payee"] or r["claimant"]).casefold().split()))
        buckets.setdefault(key, []).append(r)
    out = []
    for key, grp in buckets.items():
        if len(grp) < 2 or (year and not any(r["date"].year == year for r in grp)):
            continue
        first = grp[0]
        dates = sorted(r["date"] for r in grp)
        out.append({"date": dates[-1], "first": dates[0], "amount": first["amount"],
                    "fund": first["department__name"], "description": first["description"],
                    "claimant": first["payee"] or first["claimant"] or "—", "count": len(grp),
                    "sabbath": key[0], "vouchers": grp})
    out.sort(key=lambda c: c["date"], reverse=True)
    return out[:50]


class ControlsDuplicatesView(TreasurerRequiredMixin, View):
    """Computes possible duplicates on demand (button-triggered) so the controls
    page itself loads fast and these heavier scans run only when asked for."""
    def get(self, request, kind):
        try:
            year = ControlsView._year(request.GET["year"]) if "year" in request.GET else None
        except (ValueError, TypeError):
            return HttpResponseBadRequest("Select a valid year.")
        if kind == "expenses":
            return render(request, "controls/_dup_expenses.html",
                          {"dup_expenses": _duplicate_expenses(year), "year": year})
        if kind == "offerings":
            return render(request, "controls/_dup_offerings.html",
                          {"dup_offerings": _duplicate_offerings(year=year), "year": year})
        return HttpResponseBadRequest("unknown check")


def _duplicate_offerings(window_days=7, *, year=None):
    """Likely duplicate offerings - only signals that actually indicate a double
    count, so neither a shared paybill reference nor two genuinely separate gifts
    of the same amount weeks apart are flagged.

    A true bank+envelope double count is the SAME gift counted on BOTH channels:
    same giver, same amount, and close in time. We therefore require the bank and
    envelope entries to fall within `window_days` of each other (not merely the
    same calendar month, which produced many false positives - #14).

    A split offering (e.g. Combined Offering) is one bank credit posted across
    several funds as sibling rows. Those siblings are collapsed back into a single
    gift here (summing the parts) so the halves of a split are never mistaken for
    duplicates of each other or of the envelope that receipts the whole split
    (#13). A bank credit properly reconciled to its envelope is a memo
    (excluded_from_income) and never reaches here at all.
    """
    from collections import defaultdict
    from giving.models import Transaction
    from members.services.matching import name_key

    credits = Transaction.objects.confirmed_credits().filter(
        excluded_from_income=False, channel__in=[Transaction.Channel.BANK, Transaction.Channel.ENVELOPE])
    if year:
        overlap = dt.timedelta(days=window_days)
        credits = credits.filter(date__range=(dt.date(year, 1, 1) - overlap,
                                              dt.date(year, 12, 31) + overlap))
    rows = credits.values("id", "date", "amount", "payer_name", "member__name",
                          "channel", "reference", "core_ref", "mpesa_ref").iterator()

    def _split_key(r):
        if r["core_ref"]:
            return ("cref", r["core_ref"].split("-S")[0])
        if r["mpesa_ref"]:
            return ("mref", r["mpesa_ref"].lower(), r["date"])
        if r["reference"]:
            return ("ref", r["reference"].lower(), r["date"], r["channel"],
                    name_key(r["payer_name"] or r["member__name"] or ""))
        return ("id", r["id"])

    collapsed = {}
    for r in rows:
        k = _split_key(r)
        if k in collapsed:
            collapsed[k]["amount"] = (collapsed[k]["amount"] or 0) + (r["amount"] or 0)
        else:
            collapsed[k] = dict(r)
    gifts = list(collapsed.values())

    by_name = defaultdict(list)
    for g in gifts:
        name = g["payer_name"] or g["member__name"] or ""
        nk = name_key(name)
        if not nk or not g["amount"]:
            continue
        by_name[nk, g["amount"]].append(g)

    out = []
    for nk, grp in by_name.items():
        banks = [g for g in grp if g["channel"] == Transaction.Channel.BANK]
        envs = [g for g in grp if g["channel"] == Transaction.Channel.ENVELOPE]
        used_env = set()
        for b in banks:
            for ev in envs:
                if year and year not in (b["date"].year, ev["date"].year):
                    continue
                if id(ev) in used_env:
                    continue
                if b["amount"] == ev["amount"] and \
                        abs((b["date"] - ev["date"]).days) <= window_days:
                    used_env.add(id(ev))
                    first = min(b["date"], ev["date"])
                    last = max(b["date"], ev["date"])
                    out.append({
                        "date": last, "first": first, "amount": b["amount"],
                        "payer": (b["payer_name"] or b["member__name"]
                                  or ev["payer_name"] or ev["member__name"] or "-"),
                        "count": 2, "by": f"bank + envelope within {window_days} days",
                        "reference": b["reference"] or ev["reference"] or "-",
                        "channel": "bank+envelope"})
                    break

    out.extend(_duplicate_envelopes(year))
    out.sort(key=lambda c: ((c.get("payer") or "~").upper(), c["date"]))
    return out[:100]


def _fuzzy_name_duplicates(base, seen_refs, threshold=0.86):
    """Clusters of credits with the SAME amount + channel within 3 days whose
    payer names are near-matches (above a similarity threshold) but not identical.
    Surfaces probable re-entries where a name was misspelt on a manual receipt."""
    from difflib import SequenceMatcher
    from members.services.matching import name_key
    rows = list(base.exclude(payer_name="")
                .values("date", "amount", "payer_name", "reference", "channel"))
    # bucket by amount + channel so we only compare plausibly-related gifts
    buckets = {}
    for r in rows:
        if r["reference"] and r["reference"] in seen_refs:
            continue
        if not (r["payer_name"] or "").strip():
            continue
        buckets.setdefault((r["amount"], r["channel"]), []).append(r)

    def close(a, b):
        ka, kb = name_key(a), name_key(b)
        if not ka or not kb or ka == kb:
            return False                      # identical handled by exact pass (2)
        return SequenceMatcher(None, ka, kb).ratio() >= threshold

    out = []
    for (amt, channel), grp in buckets.items():
        if len(grp) < 2:
            continue
        grp.sort(key=lambda r: r["date"])
        used = [False] * len(grp)
        for i in range(len(grp)):
            if used[i]:
                continue
            cluster = [grp[i]]
            for j in range(i + 1, len(grp)):
                if used[j]:
                    continue
                if abs((grp[j]["date"] - grp[i]["date"]).days) <= 3 \
                        and close(grp[i]["payer_name"], grp[j]["payer_name"]):
                    cluster.append(grp[j]); used[j] = True
            if len(cluster) > 1:
                used[i] = True
                names = sorted({c["payer_name"] for c in cluster})
                dates = sorted(c["date"] for c in cluster)
                out.append({"date": dates[-1], "first": dates[0], "amount": amt,
                            "payer": " / ".join(names), "count": len(cluster),
                            "reference": "", "by": "near-match name",
                            "channel": channel})
    return out


def _duplicate_envelopes(year=None):
    """Same giver + same total on the same Sabbath, recorded as more than one
    envelope — a probable re-typed envelope."""
    from envelopes.models import Envelope
    from members.services.matching import name_key
    envelopes = Envelope.objects.filter(date__year=year) if year else Envelope.objects.all()
    rows = envelopes.values("date", "total", "contributor_name", "receipt_no").iterator()
    byk = {}
    for r in rows:
        nk = name_key(r["contributor_name"])
        if nk and r["total"]:
            byk.setdefault((nk, r["total"], r["date"]), []).append(r)
    out = []
    for (nk, amt, date), grp in byk.items():
        if len(grp) < 2:
            continue
        out.append({"date": date, "first": date, "amount": amt,
                    "payer": grp[0]["contributor_name"] or "—",
                    "count": len(grp), "by": "envelope",
                    "reference": ", ".join(r["receipt_no"] for r in grp if r["receipt_no"])[:40] or "—",
                    "channel": "envelope"})
    return out


def _off_cluster(c):
    return {"date": c[-1]["date"], "first": c[0]["date"], "amount": c[0]["amount"],
            "payer": c[0]["payer_name"], "count": len(c),
            "reference": next((r["reference"] for r in c if r["reference"]), "—"),
            "by": "name+amount", "channel": c[0].get("channel", "")}


class ElderDashboardView(ElderRequiredMixin, TemplateView):
    """A simple, board-level landing page for church elders: a handful of the
    same headline KPIs shown on the Executive overview, plus a prominent link
    there for full detail. Elders get this and the Executive overview by
    default; broader "reports" access is a separately assignable right a
    treasurer can grant to a specific elder, not switched on for everyone."""
    template_name = "elder_dashboard.html"

    def get_context_data(self, **kwargs):
        from .services import dashboard
        from .rights import has_right
        ctx = super().get_context_data(**kwargs)
        all_cards = dashboard.cards()
        # a curated subset — the figures a board member actually wants at a
        # glance, not the full operational KPI strip built for a treasurer
        wanted = {"Collections this month", "Collections (year to date)",
                  "Cash & bank balance", "Outstanding trust"}
        ctx["cards"] = [c for c in all_cards if c["label"] in wanted]
        ctx["can_view_reports"] = has_right(self.request.user, "view_reports")
        return ctx


class ExecutiveDashboardView(ExecutiveAccessMixin, View):
    """Executive overview: KPI cards, Chart.js trends, and health/anomaly alerts."""
    template_name = "executive.html"

    @staticmethod
    def _key(a):
        from django.utils.text import slugify
        return a.get("key") or slugify(a.get("title", ""))[:60]

    def get(self, request):
        from decimal import Decimal
        from django.db.models import Sum, F, Value, OuterRef, Subquery
        from django.db.models.functions import Coalesce, Greatest
        from .services import dashboard, health, forecast
        from core.models import SiteConfig
        from pledges.models import Pledge, PledgePayment
        from core.utils import parse_period
        start, end = parse_period(request)
        ch = dashboard.charts(start, end)
        paid_sq = (PledgePayment.objects.filter(pledge_id=OuterRef("pk"))
                   .values("pledge_id").annotate(s=Sum("amount")).values("s")[:1])
        pledges_out = (
            Pledge.objects.filter(status=Pledge.Status.ACTIVE)
            .annotate(paid_amt=Coalesce(Subquery(paid_sq), Value(Decimal("0"))))
            .annotate(out=Greatest(F("amount") - F("paid_amt"), Value(Decimal("0"))))
            .aggregate(t=Sum("out"))["t"] or Decimal(0)
        )
        from cashbook.views import outstanding_advances_total, _petty_balance_asof
        return render(request, self.template_name, {
            "start": start, "end": end,
            "forecast": forecast.horizons(),
            "pledges_outstanding": pledges_out,
            "advances_outstanding": outstanding_advances_total(end),
            "petty_balance": _petty_balance_asof(end),
            "cards": dashboard.cards(start, end),
            "insights": dashboard.insights(start, end),
            "kpis": health.kpis(),
            "facts": dashboard.quick_facts(start, end),
            "charts_json": safe_json(ch),
            "ai_enabled": SiteConfig.get().llm_enabled,
        })

    def post(self, request):
        return redirect("executive")


class ExecutiveInsightsView(ReadAccessMixin, View):
    """AJAX: AI-generated executive briefing (costs one LLM call, so on demand)."""
    def get(self, request):
        from django.http import JsonResponse
        from core.services.assistant import executive_insights
        text, err = executive_insights()
        if err:
            low = err.lower()
            if "switched off" in low or "disabled" in low:
                witty = ("🙈 The AI assistant is taking a Sabbath rest — it's switched "
                         "off. Flip it on in Settings → Assistant and I'll crunch the "
                         "numbers for you.")
            elif "key" in low or "401" in low or "403" in low or "auth" in low:
                witty = ("🔑 I'd love to share my wisdom, but my API key isn't opening "
                         "any doors. Pop a valid key into Settings → Assistant and "
                         "I'll be back with insights — and possibly a stewardship pun.")
            elif "model" in low or "404" in low or "non-json" in low or "base url" in low:
                witty = ("🤔 I tried to think deep thoughts, but the assistant's model "
                         "or address looks off. Check the provider, model and base URL "
                         "in Settings → Assistant — then ask me again.")
            else:
                witty = ("😅 My crystal ball is cloudy right now (" + err[:80] + "). "
                         "The figures on this page are solid, though — give it another "
                         "go in a moment.")
            return JsonResponse({"ok": False, "error": witty})
        return JsonResponse({"ok": True, "insights": text})


class NotificationListView(LoginRequiredMixin, View):
    template_name = "notifications.html"

    def get(self, request):
        from core.services.notifications import visible_to
        # only unread are shown — marking read makes them disappear from here
        from core.services.notifications import hide_off_modules
        from core.modules import off_modules
        qs = visible_to(request.user).filter(read=False).order_by("-created_at")
        if off_modules():
            # hide notices of switched-off modules BEFORE taking the newest
            # 100, so older notices of modules that are on still show
            shown = []
            for chunk_start in range(0, qs.count(), 500):
                shown += hide_off_modules(qs[chunk_start:chunk_start + 500])
                if len(shown) >= 100:
                    break
            notes = shown[:100]
        else:
            notes = list(qs[:100])
        return render(request, self.template_name, {"notifications": notes})

    def post(self, request):
        from core.services.notifications import visible_to
        from core.services.notifications import hide_off_modules
        base = visible_to(request.user).filter(read=False)
        one = request.POST.get("id")
        if one:
            base.filter(pk=one).update(read=True)
        else:
            # "mark all read" marks what was on the page: a notice of a
            # switched-off module stays unread for when the module returns
            base.filter(pk__in=[n.pk for n in hide_off_modules(base)]).update(read=True)
            messages.success(request, "Notifications marked as read.")
        return redirect("notifications")


class TelegramSetPinView(ReadAccessMixin, View):
    """Each signed-in user sets/clears their own Telegram PIN."""
    def post(self, request):
        from core.models import TelegramProfile
        pin = (request.POST.get("pin") or "").strip()
        target = reverse("settings") + "?tab=telegram"
        if request.POST.get("clear_pin"):
            pin = ""
        elif not pin:
            messages.error(request, "Enter a new PIN or choose Remove my PIN.")
            return redirect(target)
        if pin and (not pin.isascii() or not pin.isdigit() or not (4 <= len(pin) <= 8)):
            messages.error(request, "PIN must be 4–8 digits.")
            return redirect(target)
        # personal PINs must be unique so the bot can identify the user
        if pin:
            clash = TelegramProfile.user_for_pin(pin)
            if clash and clash.id != request.user.id:
                messages.error(request, "That PIN is already taken — choose another.")
                return redirect(target)
        prof, _ = TelegramProfile.objects.get_or_create(user=request.user)
        prof.pin = pin
        prof.save()
        messages.success(request, "Your Telegram PIN was updated."
                         if pin else "Your personal Telegram PIN was cleared.")
        return redirect(target)


class BackupView(TreasurerRequiredMixin, View):
    """Download the full backup: database + uploaded files, as one .zip."""
    right = "download_backup"
    def get(self, request):
        from core.services.backup import database_backup_response
        return database_backup_response()


class DataExportView(TreasurerRequiredMixin, View):
    """Download all operational data as a multi-sheet Excel workbook."""
    right = "download_backup"
    def get(self, request):
        from core.services.backup import full_excel_export_response
        return full_excel_export_response()


class RestoreView(TreasurerRequiredMixin, View):
    """Restore the database from an uploaded backup. Destructive — requires an
    explicit typed confirmation and takes a safety backup of current data first."""
    def post(self, request):
        from core.services.backup import database_restore, web_restore_allowed
        if not web_restore_allowed(request.user):
            messages.error(request, "Ask the server administrator to restore a trusted backup.")
            return redirect("settings")
        f = request.FILES.get("backup_file")
        confirm = request.POST.get("confirm", "").strip().upper()
        if confirm != "RESTORE":
            messages.error(request, 'Type RESTORE to confirm — the database was not changed.')
            return redirect("settings")
        if not f:
            messages.error(request, "Choose a backup file to restore.")
            return redirect("settings")
        ok, msg = database_restore(f, recovery_key=request.POST.get("recovery_key", ""))
        if not ok:
            messages.error(request, msg)
            return redirect("settings")

        # A successful restore has just replaced the database — and both the
        # session and the flash messages live in it.
        #
        # This request's own session row was written when the treasurer signed
        # in, which was necessarily AFTER the backup was taken, so it does not
        # exist in the file that has just been put in its place. Django's
        # session middleware then tries to save that session at the end of the
        # request, finds no row to update, and raises SessionInterrupted — which
        # Django renders as a 400. The restore had already succeeded, so the
        # treasurer saw a stack trace on a screen and their data half-arrived,
        # with nothing to say which.
        #
        # Signing out is not a workaround, it is the truth: the account that was
        # signed in a moment ago may not exist in the restored database, and if
        # it does its password is whatever it was when the backup was taken.
        # Flushing leaves an empty session, which the middleware clears rather
        # than saves, so there is nothing left to fail.
        from django.contrib.auth import logout as auth_logout
        auth_logout(request)

        # Rendered directly rather than redirected with a flash message: those
        # are stored in the session too, so the message would be written into
        # the very thing just emptied and never seen.
        safety = ""
        marker = "was saved as "
        if marker in msg:
            safety = msg.split(marker, 1)[1].rstrip(".")
        return render(request, "restore_done.html",
                      {"message": msg, "safety": safety})


class UpdateRunView(TreasurerRequiredMixin, View):
    """Start an in-app update (button-triggered) and show a live progress page."""
    template_name = "update_run.html"

    def get(self, request):
        from core.services.updates import (update_status, update_available,
                                           latest_release, token_diagnosis)
        from django.conf import settings
        # visiting the update page = an explicit "check now", so bypass the cache
        avail, tag, cur = update_available(force=True)
        # diagnostics so the treasurer can see WHY no update shows
        repo = getattr(settings, "GITHUB_REPO", "") or ""
        token_set = bool(getattr(settings, "GITHUB_TOKEN", "") or "")
        rel = latest_release(force=True)
        if not repo:
            diag = "No GITHUB_REPO is configured, so the app can't check for updates."
        elif rel is None:
            # What GitHub actually said, rather than a guess at it. The old
            # message advised setting GITHUB_TOKEN even when one was set and
            # being rejected, which is the least useful moment to be told that.
            from core.services.updates import last_failure_reason
            _tok = token_diagnosis()
            if _tok.get("note"):
                # The reason GitHub gave, and then the thing it cannot know:
                # which token the server actually sent.
                diag = (last_failure_reason() or "") + " " + _tok["note"]
                diag = diag.strip()
            else:
                diag = last_failure_reason() or (
                    f"Couldn't read releases or tags from '{repo}', and GitHub "
                    f"gave no reason. Check the repository name (owner/name).")
        elif not tag:
            diag = f"Connected to '{repo}', but no releases or tags were found yet."
        else:
            # Releases found — but if the token is the wrong length, say so
            # anyway. A public repo can succeed unauthenticated after a 401;
            # the mangled token is still wrong and will break the next private
            # check or a future lock-down of the repository.
            _tok = token_diagnosis()
            diag = _tok.get("note") or None
        return render(request, self.template_name, {
            "status": update_status(), "update_tag": tag,
            "current": cur, "available": avail,
            "repo": repo, "token_set": token_set, "diag": diag,
            "token_shape": token_diagnosis().get("shape", "")})

    def post(self, request):
        from core.services.updates import start_update
        result = start_update()
        from core.services.updates import platform_managed
        if result is None and platform_managed():
            messages.info(request, "Treasury is updated for every church at once by the "
                          "Treasury team, so there is nothing to do here.")
            return redirect("settings")
        if result is None:
            messages.error(request, "This instance isn't a git checkout, so it "
                           "can't update itself. Update from the server with ./update.sh.")
            return redirect("settings")
        if result is False:
            messages.info(request, "An update is already running.")
        return redirect("update_run")


class UpdateStatusView(TreasurerRequiredMixin, View):
    """JSON polling endpoint for the update progress page."""
    def get(self, request):
        from core.services.updates import update_status
        from django.http import JsonResponse
        return JsonResponse(update_status())


from django.contrib.auth.decorators import login_not_required as _login_not_required
from django.utils.decorators import method_decorator as _method_decorator


@_method_decorator(_login_not_required, name="dispatch")
class HealthCheckView(View):
    """Lightweight health/readiness probe for hosting platforms and uptime
    monitors. Returns 200 with a tiny JSON body if the app and database are up.
    No authentication required (exempt from the P1-1 login gate); exposes no
    sensitive data."""
    def get(self, request):
        from django.http import JsonResponse
        from django.db import connection
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT 1")
            db_ok = True
        except Exception:
            from core.utils import log_exception as _lx; _lx('core/views.py')
            db_ok = False
        from core.version import get_version
        status = 200 if db_ok else 503
        return JsonResponse({"status": "ok" if db_ok else "degraded",
                             "database": db_ok, "version": get_version()},
                            status=status)


# ---- custom error handlers (witty pages + admin alert on 500) --------------
def error_500(request):
    """500 handler: alert the admin (best-effort) then render the friendly page."""
    from django.shortcuts import render
    try:
        from core.services.notifications import alert_admins_error
        alert_admins_error(f"server error on {request.path}")
    except Exception:
        from core.utils import log_exception as _lx; _lx('core/views.py')
        pass
    return render(request, "500.html", status=500)


def error_404(request, exception=None):
    from django.shortcuts import render
    return render(request, "404.html", status=404)


def error_403(request, exception=None):
    from django.shortcuts import render
    return render(request, "403.html", status=403)


# ---------------------------------------------------------------------------
# Appearance & Preferences (per-user)
# ---------------------------------------------------------------------------
class PreferencesView(LoginRequiredMixin, View):
    """The Appearance & Preferences page. GET renders the form; POST saves the
    full form (non-JS fallback). Live changes use PreferenceUpdateView."""
    template_name = "preferences.html"

    def get(self, request):
        from core.appearance import LOOKS
        from core.models import UserPreference
        from core.forms import UserPreferenceForm
        pref = UserPreference.get_for(request.user)
        form = UserPreferenceForm(instance=pref)
        return render(request, self.template_name, {
            "form": form, "pref": pref,
            "widgets": pref.merged_widgets(),
            "accent_presets": UserPreference.ACCENT_PRESETS,
            "looks": LOOKS,
            "initial_prefs": {key: getattr(pref, key) for key in form.fields},
        })

    def post(self, request):
        from core.models import UserPreference
        from core.forms import UserPreferenceForm
        pref = UserPreference.get_for(request.user)
        if "reset" in request.POST:
            pref.reset_to_defaults()
            messages.success(request, "Preferences reset to defaults.")
            return redirect("preferences")
        form = UserPreferenceForm(request.POST, instance=pref)
        if form.is_valid():
            form.save()
            messages.success(request, "Preferences saved.")
            return redirect("preferences")
        # Render the bound full form, including its validation feedback.
        pref.refresh_from_db()
        return render(request, self.template_name, {"form": form, "pref": pref})


class PreferenceUpdateView(LoginRequiredMixin, View):
    """Lightweight JSON endpoint to persist a single preference (or the widget
    order) live, without a page reload."""
    ALLOWED = {
        "theme", "chart_palette", "accent", "accent_custom", "sidebar", "sidebar_style", "font_size", "font_family",
        "layout_width", "card_style", "landing_page", "rows_per_page",
        "density", "high_contrast", "reduced_motion", "large_targets",
        "focus_indicators", "toasts_enabled", "toast_duration",
        "desktop_notifications",
        "heading_font", "figure_font", "negatives", "table_stripes", "table_grid",
        "sticky_headers",
    }
    BOOLS = {"high_contrast", "reduced_motion", "large_targets",
             "focus_indicators", "toasts_enabled", "desktop_notifications",
             "table_stripes", "sticky_headers"}

    def post(self, request):
        import json
        from django.http import JsonResponse
        from core.appearance import LOOKS
        from core.forms import UserPreferenceForm
        from core.models import UserPreference

        pref = UserPreference.get_for(request.user)
        key = request.POST.get("key", "")
        raw = request.POST.get("value", "")

        def invalid():
            return JsonResponse({"ok": False, "error": "Invalid preference."}, status=400)

        if key == "dashboard_widgets":
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                return invalid()
            allowed = {w["key"] for w in UserPreference.DEFAULT_WIDGETS}
            if not isinstance(data, list) or not data or len(data) > len(allowed):
                return invalid()
            cleaned = []
            for w in data:
                if (not isinstance(w, dict) or not isinstance(w.get("key"), str)
                        or w["key"] not in allowed or type(w.get("visible", True)) is not bool):
                    return invalid()
                allowed.remove(w["key"])
                cleaned.append({"key": w["key"], "visible": w.get("visible", True)})
            pref.dashboard_widgets = cleaned
            pref.save(update_fields=["dashboard_widgets", "updated_at"])
            return JsonResponse({"ok": True})

        if key == "look" and raw in LOOKS:
            changes = LOOKS[raw]
        elif key == "accent_custom":
            # A picker or typed colour is one change. Never persist the
            # selector separately from the colour it activates.
            changes = {"accent": "custom", "accent_custom": raw}
        elif key in self.ALLOWED:
            if key in self.BOOLS:
                if raw.lower() not in ("1", "true", "on", "yes", "0", "false", "off", "no"):
                    return invalid()
                raw = raw.lower() in ("1", "true", "on", "yes")
            if key == "landing_page" and not raw:
                return invalid()
            changes = {key: raw}
        else:
            return invalid()

        # Reuse the full form's validation but bind only submitted fields.
        # An unchecked checkbox on a different tab must keep its saved value.
        form = UserPreferenceForm(changes, instance=pref)
        form.fields = {k: form.fields[k] for k in changes}
        if not form.is_valid():
            return invalid()
        pref.save(update_fields=[*changes, "updated_at"])
        return JsonResponse({"ok": True, "value": getattr(pref, key) if key != "look" else raw,
                             "values": form.cleaned_data, "fill": pref.accent_fill})


class PostLoginRedirectView(LoginRequiredMixin, View):
    """Sends the user to their chosen landing page after login."""
    def get(self, request):
        from core.models import UserPreference
        from django.urls import reverse, NoReverseMatch
        from core import roles
        # A self-service member has exactly one landing page, and the landing
        # preference does not apply to them: every choice it offers is an office
        # screen the confinement middleware would refuse. Routed explicitly
        # here rather than left to that middleware to bounce — relying on the
        # bounce works, but it sends the member through a page they may not
        # open to get to the one they may, which is an odd first impression and
        # an accident waiting to be optimised away.
        if roles.is_portal_only(request.user):
            return redirect("portal_home")

        pref = UserPreference.get_for(request.user)
        target = (pref.landing_page if pref else "dashboard") or "dashboard"
        # leaders always land on their scoped dashboard
        if roles.is_leader(request.user) and not request.user.is_superuser:
            target = "leader_dashboard"
        valid = {c[0] for c in UserPreference.LANDING_CHOICES} | {"leader_dashboard"}
        if target not in valid:
            target = "dashboard"
        # a landing page in a switched-off module falls back to the dashboard
        # (a leader's own dashboard is left alone: it explains the module is off)
        from core.modules import is_on, module_for_url_name
        if target != "leader_dashboard" and not is_on(module_for_url_name(target)):
            target = "dashboard"
        try:
            return redirect(reverse(target))
        except NoReverseMatch:
            return redirect("dashboard")


class CleanReceiptMessagesView(TreasurerRequiredMixin, View):
    """Re-run the configured strip-strings over every already-saved receipt
    message (Settings → branding). Lets the treasurer add a new boilerplate
    phrase and clean up messages imported before it was configured."""

    def post(self, request):
        from cashbook.models import ExpenseAttachment, clean_receipt_text
        changed = 0
        qs = ExpenseAttachment.objects.exclude(text="")
        for att in qs.iterator():
            cleaned = clean_receipt_text(att.text)
            if cleaned != att.text:
                # go through the queryset update to avoid re-triggering save()
                ExpenseAttachment.objects.filter(pk=att.pk).update(text=cleaned)
                changed += 1
        messages.success(request, f"Cleaned {changed} saved receipt message(s) "
                         f"out of {qs.count()} checked.")
        return redirect("/settings/?tab=branding")


class AllocationPriorityView(TreasurerRequiredMixin, View):
    """The order allocation sources are tried in, and a tester for it.

    Treasurer-level: this decides which fund money lands in, which is a
    statement-of-accounts question rather than a data-entry one.

    The tester is on the same page as the ordering on purpose. Reordering
    allocation blind is how a church fixes one wrong fund and creates two more;
    being able to type the reference that went astray, see which sources
    claimed it, reorder, and check again before saving is the whole workflow.
    """
    template_name = "core/allocation_priority.html"

    def _context(self, request, order=None, probe=None, problems=()):
        from core.models import SiteConfig
        from core.services import allocation_priority as ap

        cfg = SiteConfig.get()
        order = order or ap.parse_order(cfg.allocation_priority)
        return {
            "stages": [ap.STAGE_BY_KEY[k] for k in order],
            "order": order,
            "is_default": order == ap.default_order(),
            "draft": order != ap.parse_order(cfg.allocation_priority),
            "problems": list(problems),
            "probe": probe,
            "probe_reference": request.POST.get("reference", "") or
                               request.GET.get("reference", ""),
            "probe_name": request.POST.get("name", "") or request.GET.get("name", ""),
            "probe_phone": request.POST.get("phone", "") or request.GET.get("phone", ""),
        }

    def get(self, request):
        from core.services import allocation_priority as ap
        probe = None
        ref = request.GET.get("reference", "").strip()
        if ref:
            probe = ap.explain(ref, name=request.GET.get("name", ""),
                               phone=request.GET.get("phone", ""))
        return render(request, self.template_name, self._context(request, probe=probe))

    def post(self, request):
        from core.models import SiteConfig
        from core.services import allocation_priority as ap

        action = request.POST.get("action") or "save"

        if action == "test":
            # Preview the proposed order without saving. Keep the reference
            # and every move when correcting a missing field.
            keys = request.POST.getlist("order")
            problems = ap.validate(keys) if keys else []
            ref = (request.POST.get("reference") or "").strip()
            if not ref:
                problems.append("Type a reference to test first.")
            if problems:
                order = ap.parse_order("\n".join(keys)) if keys else None
                return render(request, self.template_name,
                              self._context(request, order=order, problems=problems))
            probe = ap.explain(ref, name=request.POST.get("name", ""),
                               phone=request.POST.get("phone", ""), order=keys)
            return render(request, self.template_name,
                          self._context(request, order=keys, probe=probe))

        if action == "reset":
            cfg = SiteConfig.get()
            cfg.allocation_priority = ""
            cfg.save(update_fields=["allocation_priority"])
            messages.success(request, "Allocation order restored to the built-in one.")
            return redirect("allocation_priority")

        keys = [k for k in request.POST.getlist("order") if k]
        problems = ap.validate(keys)
        if problems:
            # Re-rendered with what they tried, not with what is saved: being
            # bounced back to the stored order would lose the work and hide
            # which move was refused.
            return render(request, self.template_name,
                          self._context(request, order=ap.parse_order("\n".join(keys)),
                                        problems=problems))
        cfg = SiteConfig.get()
        cfg.allocation_priority = "" if keys == ap.default_order() else "\n".join(keys)
        cfg.save(update_fields=["allocation_priority"])
        messages.success(
            request, "Allocation order saved. It applies to money imported from "
                     "now on — contributions already allocated are unchanged.")
        return redirect("allocation_priority")


class EnvelopeColumnsView(TreasurerRequiredMixin, View):
    """Which fund columns a new Sabbath envelope sheet opens with.

    The list was a constant in the source (`envelopes.services.posting.PREFERRED`),
    so a church collecting under different headings re-picked its columns by
    hand on every new sheet — every Sabbath, for as long as it had been using
    the system.

    Treasurer-level, and deliberately only about what a sheet OPENS with: every
    column stays available on the sheet itself, so this can never stop money
    being recorded against a fund. It only decides what is already there.
    """
    template_name = "core/envelope_columns.html"

    def _context(self, chosen=None):
        from envelopes.services.posting import (PREFERRED, column_catalog,
                                                configured_default_keys)
        cols = column_catalog()
        chosen = chosen if chosen is not None else configured_default_keys()
        by_key = {c["key"]: c for c in cols}
        # Selected first, in the church's own order; then the rest to add from.
        selected = [by_key[k] for k in chosen if k in by_key]
        if not selected:
            selected = [c for c in cols if c["default"]]
        rest = [c for c in cols if c not in selected]
        return {
            "selected": selected,
            "available": sorted(rest, key=lambda c: c["label"].lower()),
            "is_default": not configured_default_keys(),
            "built_in": ", ".join(PREFERRED),
        }

    def get(self, request):
        return render(request, self.template_name, self._context())

    def post(self, request):
        from core.models import SiteConfig
        from envelopes.services.posting import column_catalog

        if request.POST.get("action") == "reset":
            cfg = SiteConfig.get()
            cfg.envelope_default_funds = ""
            cfg.save(update_fields=["envelope_default_funds"])
            messages.success(request, "Restored the built-in envelope columns.")
            return redirect("envelope_columns")

        valid = {c["key"] for c in column_catalog()}
        keys, seen = [], set()
        for k in request.POST.getlist("columns"):
            if k in valid and k not in seen:
                seen.add(k)
                keys.append(k)
        if not keys:
            # An empty sheet is not a configuration, it is a mistake — and one
            # nobody would notice until the next Sabbath's entry.
            messages.error(request, "Choose at least one column for a new sheet.")
            return render(request, self.template_name, self._context())

        cfg = SiteConfig.get()
        cfg.envelope_default_funds = "\n".join(keys)
        cfg.save(update_fields=["envelope_default_funds"])
        messages.success(
            request, f"New envelope sheets will open with {len(keys)} "
                     f"column{'' if len(keys) == 1 else 's'}. Sheets already "
                     f"started are unchanged.")
        return redirect("envelope_columns")
