"""Quarterly or annual giving summaries by SMS or email (D3).

A plan, then a send. ``plan`` works out who would get what, by which channel,
how many SMS messages that takes and what they would cost, and sends nothing.
``send`` re-reads the same plan at the moment of sending and writes a
``GivingSummaryLog`` row per person, so a summary is never sent twice for the
same period and channel even if the button is pressed again.

Figures come from ``reports.services.member_giving.statement``, the same
statement the office and the member portal show.
"""
import datetime as dt
from decimal import Decimal
from django.db import transaction
from django.db.models import Q

from core.models import SiteConfig
from members.models import GivingSummaryLog, Member, normalize_phone
from reports.services.member_giving import statement

CHANNEL_SMS = "sms"
CHANNEL_EMAIL = "email"
CHANNEL_PREFER_EMAIL = "prefer_email"
CHANNELS = [(CHANNEL_SMS, "SMS"), (CHANNEL_EMAIL, "Email"),
            (CHANNEL_PREFER_EMAIL, "Email where we have one, otherwise SMS")]

_GSM_BASIC = set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
                 "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
#: The GSM extension table: each of these is sent as an escape plus the
#: character, so it takes two of the 160 places.
_GSM_EXT = set("^{}\\[~]|€\f")


def sms_units(text):
    """(length in billing units, GSM or not): septets for GSM text, UTF-16
    code units otherwise (an emoji outside the basic plane counts two)."""
    text = text or ""
    if all(c in _GSM_BASIC or c in _GSM_EXT for c in text):
        return sum(2 if c in _GSM_EXT else 1 for c in text), True
    return len(text.encode("utf-16-le")) // 2, False


def sms_parts(text):
    """How many SMS messages ``text`` is billed as: 160 GSM units for one,
    153 each when split; 70 and 67 when it needs Unicode."""
    n, gsm = sms_units(text)
    one, many = (160, 153) if gsm else (70, 67)
    return 1 if n <= one else -(-n // many)


def period_for(kind, year, quarter=None):
    """(start, end, label) for a year or one of its quarters."""
    if kind == "quarter" and quarter in (1, 2, 3, 4):
        start = dt.date(year, 3 * (quarter - 1) + 1, 1)
        end = (dt.date(year + (quarter == 4), (3 * quarter) % 12 + 1, 1)
               - dt.timedelta(days=1))
        return start, end, f"Q{quarter} {year}"
    return dt.date(year, 1, 1), dt.date(year, 12, 31), str(year)


def _money(x):
    return f"{x:,.0f}"


def sms_text(st, label, cfg):
    first = (st["member"].name or "").split()[0].title() if st["member"].name else "Friend"
    funds = ", ".join(f"{(r['department__name'] or 'General')} {_money(r['total'])}"
                      for r in st["by_fund"][:3])
    more = " and others" if len(st["by_fund"]) > 3 else ""
    church = cfg.church_name or "the church"
    return (f"Dear {first}, thank you for giving KES {_money(st['total'])} to "
            f"{church} in {label}: {funds}{more}. God bless you.")


def email_text(st, label, cfg):
    church = cfg.church_name or "the church"
    lines = [f"Dear {st['member'].name.title()},", "",
             f"Thank you for your faithful giving to {church}. Here is your giving "
             f"for {label} ({st['start']:%d %b %Y} to {st['end']:%d %b %Y}).", ""]
    for r in st["by_fund"]:
        lines.append(f"  {(r['department__name'] or 'General'):<30} "
                     f"KES {_money(r['total']):>12}  ({r['n']} gift{'s' if r['n'] != 1 else ''})")
    lines += ["", f"  {'Total':<30} KES {_money(st['total']):>12}", "",
              "If anything here does not match your own records, please let the "
              "treasurer know.", "", church]
    subject = f"Your giving to {church}: {label}"
    return subject, "\n".join(lines)


def _route(member, channel):
    """('SMS'|'EMAIL', address) or (None, reason)."""
    phone = normalize_phone(member.receipt_phone or "")
    email = (member.email or "").strip()
    if channel == CHANNEL_EMAIL:
        return ("EMAIL", email) if email else (None, "No email address")
    if channel == CHANNEL_PREFER_EMAIL and email:
        return "EMAIL", email
    return ("SMS", phone) if phone else (None, "No phone number")


def plan(start, end, label, channel, cfg=None):
    """Everything a send would do, without sending: rows per member, counts,
    SMS messages and estimated cost."""
    from core.services import email as email_svc
    from accounts.password_reset import _sms_really_configured
    cfg = cfg or SiteConfig.get()
    from core.metrics import income_credits
    givers = (income_credits(start, end).filter(member__isnull=False)
              .values_list("member_id", flat=True).distinct())
    members = Member.objects.filter(active=True, pk__in=givers).order_by("name")
    done = set(GivingSummaryLog.objects.filter(start=start, end=end)
               .filter(Q(ok=True) | Q(detail=SENDING))
               .values_list("member_id", "channel"))
    rows, skipped = [], []
    sms_count = email_count = parts = 0
    for m in members:
        st = statement(m, start, end)
        if st["total"] <= 0:
            continue
        how, to = _route(m, channel)
        if how is None:
            skipped.append((m, to))
            continue
        if (m.pk, how) in done:
            skipped.append((m, "Already sent for this period"))
            continue
        if how == "SMS":
            text = sms_text(st, label, cfg)
            n = sms_parts(text)
            parts += n
            sms_count += 1
            rows.append({"member": m, "channel": how, "to": to, "total": st["total"],
                         "text": text, "parts": n, "st": st})
        else:
            subject, body = email_text(st, label, cfg)
            email_count += 1
            rows.append({"member": m, "channel": how, "to": to, "total": st["total"],
                         "subject": subject, "text": body, "parts": 0, "st": st})
    price = cfg.sms_cost_per_message or Decimal(0)
    return {
        "start": start, "end": end, "label": label, "channel": channel,
        "rows": rows, "skipped": skipped,
        "sms_count": sms_count, "email_count": email_count, "sms_parts": parts,
        "sms_price": price, "sms_cost": price * parts,
        "sms_ready": _sms_really_configured() and cfg.sms_active, "email_ready": email_svc.is_configured(cfg),
    }


def send(start, end, label, channel, member_ids, user=None, cfg=None):
    """Send to the listed members who are still in the plan. Returns
    (sent, failed) counts."""
    from core.services.email import send_email
    from core.services.sms import send_sms
    cfg = cfg or SiteConfig.get()
    p = plan(start, end, label, channel, cfg)
    wanted = set(member_ids)
    sent = failed = 0
    for r in p["rows"]:
        if r["member"].pk not in wanted:
            continue
        entry = _reserve(r, start, end, user)
        if entry is None:
            continue      # someone else's send got to this member first
        if r["channel"] == "SMS":
            if not p["sms_ready"]:
                ok, detail = False, "SMS is not set up"
            else:
                log = send_sms(r["to"], r["text"], cfg)
                ok, detail = log.status == log.Status.SENT, log.get_status_display()
        else:
            ok, detail = send_email(r["subject"], r["text"], r["to"], cfg)
        entry.ok, entry.detail = ok, (detail or "")[:200]
        entry.save(update_fields=["ok", "detail"])
        sent += ok
        failed += not ok
    return sent, failed


#: A log entry's detail while its message is on the way. Counts as sent for
#: the plan, so a second Send pressed meanwhile skips this member.
SENDING = "Sending…"


def _reserve(row, start, end, user):
    """Claim this member's summary for the period and channel before
    contacting the provider: the member row is locked while the log is
    checked and the claim written, so two overlapping Sends can't both send.
    A failed attempt is not a claim, so it can be retried."""
    with transaction.atomic():
        Member.objects.select_for_update().filter(pk=row["member"].pk).first()
        taken = (GivingSummaryLog.objects.filter(
            member=row["member"], start=start, end=end, channel=row["channel"])
            .filter(Q(ok=True) | Q(detail=SENDING)).exists())
        if taken:
            return None
        return GivingSummaryLog.objects.create(
            member=row["member"], start=start, end=end, channel=row["channel"],
            total=row["total"], ok=False, detail=SENDING, sent_by=user)
