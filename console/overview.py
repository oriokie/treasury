"""What the console's Overview shows: what needs doing first, then the
churches by licence state, the money, and what happened lately."""
import datetime as dt
from decimal import Decimal

from django.utils import timezone

from console.models import AuditEntry, PlatformSettings, ProvisionJob, Signup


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


def todo(*, cases, held, jobs, last_jobs, signups, unmatched, overdue, lapsed, drafts, currency):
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


def _axis_top(value):
    """A round number at or above ``value`` for the chart's top line."""
    if value <= 0:
        return 0
    step = Decimal(10) ** (len(str(int(value))) - 1)
    for m in (1, 2, 4, 5, 6, 8, 10):
        if step * m >= value:
            return int(step * m)
    return int(step * 10)


def _short(n):
    """10000 is 10K, 1500000 is 1.5M: for the axis only."""
    for size, unit in ((1_000_000, "M"), (1_000, "K")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + unit
    return f"{n:g}"


def income_chart(rows):
    top = _axis_top(max((r["received"] for r in rows), default=0))
    bars = []
    for r in rows:
        day = dt.date.fromisoformat(r["month"] + "-01")
        bars.append({"day": day, "received": r["received"],
                     # as text: a CSS height, never written with a local decimal mark
                     "height": f"{100 * float(r['received']) / top:.1f}" if top else "0"})
    return {"bars": bars, "top": _short(top), "half": _short(top / 2), "any": bool(top)}


def context(today=None):
    from billing.models import Invoice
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
    income = reports.income_by_month(today=today)
    outstanding = reports.outstanding(today)
    overdue = [r for r in outstanding if r["overdue"]]
    ps = PlatformSettings.get()
    currency = LicenceSettings.get().currency
    jobs = list(ProvisionJob.objects.using("control").filter(status__in=(
        ProvisionJob.PENDING, ProvisionJob.RUNNING, ProvisionJob.FAILED))[:10])
    signups = list(Signup.objects.using("control").filter(status=Signup.PENDING))
    # an archived church's licence is history, not something to act on
    codes = {c.code for c in live}
    ending = [r for r in reports.ending(today=today) if r["code"] in codes]
    return {
        "today": today, "currency": currency, "churches": len(live),
        "states": [{"key": s, "label": licensing.STATE_LABELS[s], "n": states[s]}
                   for s in order if states.get(s)],
        "todo": todo(
            cases=cases.counts(),
            held=list(Church.objects.using("control").filter(update_held=True)),
            jobs=jobs, last_jobs=ps.last_jobs_run, signups=signups,
            unmatched=payments.unmatched().count(), overdue=overdue,
            lapsed=[r for r in reports.lapsed(today) if r["code"] in codes],
            drafts=Invoice.objects.using("control").filter(status=Invoice.DRAFT).count(),
            currency=currency),
        "running": [j for j in jobs if j.status != ProvisionJob.FAILED],
        "income": income[-1]["received"], "income_year": sum(r["received"] for r in income),
        "chart": income_chart(income),
        "owed": sum((r["balance"] for r in outstanding), Decimal("0")),
        "outstanding_count": len(outstanding), "overdue_count": len(overdue),
        "ending": ending[:6], "ending_count": len(ending),
        "audit": AuditEntry.objects.using("control").select_related("church")
        .exclude(action__in=("staff.login", "staff.logout"))[:8],
    }
