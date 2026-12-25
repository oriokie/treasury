"""What the console's Overview shows: what needs doing first, then the
churches by licence state, the money, and what happened lately."""
import datetime as dt
from decimal import Decimal

from django.db.models import Count, Sum
from django.utils import timezone

from console import infographics
from console.models import (AuditEntry, ChurchUsage, PlatformSettings, ProvisionJob,
                            Signup)


def _count(n, one, many=None):
    return f"{n} {one if n == 1 else many or one + 's'}"


def _names(names, most=3):
    """"Hope, Grace and 2 more"."""
    names = list(names)
    if len(names) > most:
        return f"{', '.join(names[:most])} and {len(names) - most} more"
    if len(names) > 1:
        return f"{', '.join(names[:-1])} and {names[-1]}"
    return names[0] if names else ""


def todo(*, cases, held, jobs, last_jobs, signups, unmatched, overdue, lapsed, drafts, currency,
         opening=()):
    """Everything waiting for someone, the most serious first. Each is
    dict(red, icon, title, detail, url, go)."""
    from console import ops
    out = []

    def add(title, detail, url, go, icon="alert", red=False):
        out.append({"title": title, "detail": detail, "url": url, "go": go,
                    "icon": icon, "red": red})

    if held:
        one = len(held) == 1
        add(f"An update failed for {_count(len(held), 'church', 'churches')}",
            f"{_names(c.name for c in held)} {'is' if one else 'are'} read-only until the "
            f"update is retried.", "/console/releases/", "See releases", "release", red=True)
    if last_jobs is None:
        add("The scheduled jobs have never run here",
            "Texts, imports and reminders wait for them. Check the run_jobs cron line.",
            "/console/health/", "See health", "clock", red=True)
    elif timezone.now() - last_jobs > dt.timedelta(minutes=ops.JOBS_STALE_MINUTES):
        add("The scheduled jobs have stopped",
            f"They last ran {timezone.localtime(last_jobs):%-d %b at %H:%M}. Check the "
            f"run_jobs cron line.", "/console/health/", "See health", "clock", red=True)
    for j in jobs:
        if j.status == ProvisionJob.FAILED:
            add(f"Setting up {j.church_name} failed", j.error or "Open its log for the reason.",
                f"/console/jobs/{j.pk}/", "Open the log", "church", red=True)
    if cases["open"]:
        late = cases["late"]
        add(f"{_count(cases['open'], 'support case')} {'needs' if cases['open'] == 1 else 'need'} a reply",
            ", ".join(filter(None, [f"{late} late" if late else "",
                                    f"{cases['urgent']} urgent" if cases["urgent"] else ""]))
            or "None is late.",
            "/console/cases/?view=late" if late else "/console/cases/", "Answer", "lifebuoy",
            red=bool(late))
    if opening:
        add(f"{_count(len(opening), 'new church', 'new churches')} not open yet",
            f"{_names(j.church_name for j in opening)}: see what is left to do.",
            f"/console/jobs/{opening[0].pk}/", "Carry on", "church")
    if signups:
        add(f"{_count(len(signups), 'signup')} to approve",
            _names(s.church_name for s in signups), "/console/signups/", "Review", "inbox")
    if unmatched:
        add(f"{_count(unmatched, 'payment')} to match",
            "The account number typed matched no invoice.",
            "/console/billing/payments/", "Match", "receipt")
    if overdue:
        owed = sum((r["balance"] for r in overdue), Decimal("0"))
        add(f"{_count(len(overdue), 'invoice')} overdue",
            f"{currency} {owed:,.0f} from {_names(dict.fromkeys(r['church'] for r in overdue))}",
            "/console/billing/?status=overdue", "See invoices", "receipt")
    if lapsed:
        add(f"{_count(len(lapsed), 'licence')} past the end date",
            "; ".join(f"{r['church']}: {r['state'].lower()}" for r in lapsed[:3])
            + (f"; and {len(lapsed) - 3} more" if len(lapsed) > 3 else ""),
            f"/console/churches/{lapsed[0]['code']}/#licence" if len(lapsed) == 1
            else "/console/billing/reports/#lapsed", "See licences", "clock")
    if drafts:
        add(f"{_count(drafts, 'draft invoice')} not issued yet",
            "A draft isn't sent until you issue it.",
            "/console/billing/?status=draft", "See drafts", "receipt")
    return out


def systems(ps, held, usage, church_count):
    """What keeps the platform running, as lights: dict(name, ok, detail).
    Quick to work out; the Health page checks each church in turn."""
    from console import ops
    now = timezone.now()

    def beat(name, stamp, limit):
        if stamp is None:
            return {"name": name, "ok": False, "detail": "Never run"}
        return {"name": name, "ok": now - stamp <= limit,
                "detail": f"Ran {timezone.localtime(stamp):%-d %b, %H:%M}"}

    lost = [u for u in usage if not u.reachable]
    stale = sum(now - u.measured_at > dt.timedelta(hours=ops.USAGE_STALE_HOURS)
                for u in usage if u.reachable)
    missing = church_count - len(usage)
    waiting = sum(bool(u.pending_migrations) for u in usage if u.reachable)
    unknown = ", ".join(filter(None, [
        f"{len(lost)} unreachable" if lost else "",
        f"{missing} not checked" if missing else "",
        f"{_count(stale, 'check')} out of date" if stale else ""]))
    updates = ", ".join(filter(None, [
        f"Failed for {_count(len(held), 'church', 'churches')}" if held else "",
        f"{waiting} awaiting updates" if waiting else ""]))

    return [
        beat("Scheduled jobs", ps.last_jobs_run, dt.timedelta(minutes=ops.JOBS_STALE_MINUTES)),
        beat("Daily billing", ps.last_billing_daily, dt.timedelta(hours=ops.BILLING_STALE_HOURS)),
        {"name": "Church databases", "ok": not unknown,
         "detail": unknown or ("All reachable" if church_count else "No churches yet")},
        {"name": "Updates", "ok": not updates,
         "detail": updates or ("Not fully checked" if unknown else "No known updates waiting")}]


def yearly_value(licences, today):
    """What the running paid licences bring in over a year, and which plans
    they are on. Trials, free licences and closed churches add nothing."""
    from tenants import licensing
    total, plans = Decimal("0"), {}
    for lic in licences:
        if lic.term not in ("monthly", "annual") or not lic.price:
            continue
        if lic.church.status != lic.church.ACTIVE:      # closed by staff
            continue
        if licensing.info_from_licence(lic).state(today) in licensing.SHUT:
            continue
        total += lic.price * (12 if lic.term == "monthly" else 1)
        name = lic.plan.name if lic.plan_id else "Custom"
        plans[name] = plans.get(name, 0) + 1
    return {"total": total, "churches": sum(plans.values()),
            "plans": sorted(plans.items(), key=lambda p: (-p[1], p[0]))}


def greeting(now=None):
    hour = timezone.localtime(now).hour
    return "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"


def context(today=None):
    from console import onboarding, ops
    from billing.models import Invoice, Payment
    from billing.services import payments, reports
    from console import cases
    from tenants import licensing
    from tenants.models import Church, Licence, LicenceSettings
    today = today or timezone.localdate()
    live = list(Church.objects.using("control").filter(is_training=False)
                .exclude(status=Church.ARCHIVED))
    licences = {lic.church_id: lic for lic in Licence.objects.using("control")
                .select_related("church", "plan").filter(church__in=live)}
    states = {}
    for church in live:
        lic = licences.get(church.pk)
        # no licence row is every module with no end date: active
        state = licensing.info_from_licence(lic).state(today) if lic else licensing.ACTIVE
        states[state] = states.get(state, 0) + 1
    order = (licensing.ACTIVE, licensing.TRIAL, licensing.EXPIRING, licensing.GRACE,
             licensing.READONLY, licensing.SUSPENDED, licensing.ARCHIVED)
    # two years, so each month can stand beside the same month a year earlier
    two_years = reports.income_by_month(months=24, today=today)
    income, before = two_years[12:], two_years[:12]
    outstanding = reports.outstanding(today)
    overdue = [r for r in outstanding if r["overdue"]]
    ps = PlatformSettings.get()
    currency = LicenceSettings.get().currency
    jobs = list(ProvisionJob.objects.using("control").filter(status__in=(
        ProvisionJob.PENDING, ProvisionJob.RUNNING, ProvisionJob.FAILED))
        .only("church_name", "status", "host", "created_at", "error"))
    signups = list(Signup.objects.using("control").filter(status=Signup.PENDING))
    # an archived church's licence is history, not something to act on
    codes = {c.code for c in live}
    held = list(Church.objects.using("control").filter(update_held=True)
                .exclude(status=Church.ARCHIVED))
    usage = list(ChurchUsage.objects.using("control").filter(church__in=live)
                 .select_related("church"))
    ends = []
    for church in live:
        lic = licences.get(church.pk)
        info = licensing.info_from_licence(lic) if lic else None
        if info and info.end:
            state = info.state(today)
            ends.append({"name": church.name, "code": church.code, "end": info.end,
                         "state": state, "label": licensing.STATE_LABELS[state], "price": lic.price if lic.term in (
                             "monthly", "annual") else Decimal("0")})
    soon = [e for e in ends if 0 <= (e["end"] - today).days <= infographics.AHEAD]
    start = dt.date.fromisoformat(income[0]["month"] + "-01")
    billed = Invoice.objects.using("control").filter(issue_date__range=(start, today)).exclude(
        status__in=(Invoice.DRAFT, Invoice.VOID))
    paid_by = (reports.matched_payments(start, today)
               .values_list("method").annotate(Sum("amount"), Count("pk")).order_by())
    lights = systems(ps, held, usage, len(live))
    usage = [u for u in usage if u.has_snapshot]
    seats = [(u.office_users, licences[u.church_id].staff_user_limit) for u in usage
             if u.church_id in licences and licences[u.church_id].staff_user_limit]
    # Last-known membership and seat counts remain useful. Never present last
    # month's receipts as activity for the new month.
    this_month = [u for u in usage if timezone.localdate(u.measured_at).replace(day=1)
                  == today.replace(day=1)]
    gaps = [s["detail"] for s in lights[2:] if not s["ok"]]
    backup_problems = [c for c in ops.backup_checks(ps, timezone.now()) if not c["ok"]]
    # whole months only: this one isn't over, so it would look like a fall
    done, done_before = (sum(r["received"] for r in rows[:-1]) for rows in (income, before))
    parts = [{"key": s, "label": licensing.STATE_LABELS[s], "n": states[s]}
             for s in order if states.get(s)]
    return {
        "today": today, "greeting": greeting(), "currency": currency, "churches": len(live),
        "states": infographics.ring(parts),
        "todo": todo(
            cases=cases.counts(),
            held=held, jobs=jobs, last_jobs=ps.last_jobs_run, signups=signups,
            unmatched=payments.unmatched().count(), overdue=overdue,
            lapsed=[r for r in reports.lapsed(today) if r["code"] in codes],
            drafts=Invoice.objects.using("control").filter(status=Invoice.DRAFT).count(),
            currency=currency, opening=onboarding.unfinished()),
        "running": [j for j in jobs if j.status != ProvisionJob.FAILED],
        "systems": lights, "down": [s for s in lights if not s["ok"]],
        "income": income[-1]["received"], "income_year": sum(r["received"] for r in income),
        "income_average": done / (len(income) - 1),
        # only fair when the year before was a full one
        "growth": round(infographics.share(done - done_before, done_before))
        if before[0]["received"] else None,
        "chart": infographics.income_columns(income, before),
        "value": yearly_value(licences.values(), today),
        "renewals": sum((e["price"] for e in soon), Decimal("0")), "renewals_count": len(soon),
        "money": infographics.collected(billed, today),
        "ways": infographics.ways_to_pay(paid_by, dict(Payment.METHOD_CHOICES)),
        "owed": sum((r["balance"] for r in outstanding), Decimal("0")),
        "outstanding_count": len(outstanding), "overdue_count": len(overdue),
        "runway": infographics.runway(ends, today),
        "members": sum(u.members for u in usage),
        "usage_gaps": gaps, "backup_problems": backup_problems,
        "measured_count": len(usage), "month_count": len(this_month),
        "gifts": sum(u.transactions_month for u in this_month),
        "seats_used": sum(a for a, _ in seats) if seats else sum(u.office_users for u in usage),
        "seats": sum(b for _, b in seats),
        "work": infographics.at_work([
            {"name": u.church.name, "code": u.church.code, "gifts": u.transactions_month,
             "last": u.last_activity} for u in this_month],
            timezone.now()),
        "measured": min((u.measured_at for u in this_month), default=None),
        "audit": AuditEntry.objects.using("control").select_related("church")
        .exclude(action__in=("staff.login", "staff.logout"))[:7],
    }
