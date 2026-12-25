"""The daily billing run: raise renewal invoices before licences end, and
chase them on the schedule in the billing settings.

Each reminder is logged once per licence end date, day, channel and
recipient, so a re-run or a missed day never sends one twice. When a day is
missed, the latest reminder due is sent, not every one before it, and its
words describe the church as it is on the day it goes. The day a church is
suspended always has a reminder of its own, so the suspended notice (with
the data download link) goes out whatever the schedule says. Nothing goes
to a training copy, a church whose reminders are paused, or a licence with
no end date.

A dry run (``billing daily --dry-run``) counts what would be raised and
sent, and changes nothing: no invoice number is used and nothing is logged.
"""
import datetime as dt
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from billing.models import BillingSettings, ChurchBilling, Invoice, ReminderLog
from billing.services import invoices as inv_service
from billing.services import notify
from tenants import licensing
from tenants.models import Church, Licence

logger = logging.getLogger(__name__)


def _d(day):
    return day.strftime("%-d %b %Y")


def _pay_words(invoice, settings):
    """The open invoice and its Pay Bill number, for the end of a reminder."""
    if invoice is None or invoice.balance <= 0:
        return ""
    pay = f" Invoice {invoice.number} for {invoice.currency} {invoice.balance:,.2f} is due."
    if settings.mpesa_shortcode:
        pay += (f" Pay by M-Pesa Pay Bill {settings.mpesa_shortcode}, account "
                f"{invoice.payment_reference}.")
    return pay


def message(info, day, invoice, settings, church=None):
    """(subject, text, to every office user?) for a reminder ``day`` days from
    the licence end date."""
    end = info.end
    ms = info.milestones()
    pay = _pay_words(invoice, settings)
    if day < 0:
        n = -day
        return (f"Treasury licence ends on {_d(end)}",
                f"Your Treasury licence ends on {_d(end)}, in {n} day{'s' if n != 1 else ''}."
                + pay, False)
    if day == 0:
        return (f"Treasury licence ends today",
                f"Your Treasury licence ends today, {_d(end)}. Everything keeps working "
                f"until {_d(ms['grace_ends'])}, then Treasury becomes read-only until it "
                f"is renewed." + pay, True)
    state = info.state(end + dt.timedelta(days=day))
    if state == licensing.GRACE:
        return (f"Treasury becomes read-only on {_d(ms['grace_ends'] + dt.timedelta(days=1))}",
                f"Your Treasury licence ended on {_d(end)}. On "
                f"{_d(ms['grace_ends'] + dt.timedelta(days=1))} Treasury becomes read-only: "
                f"you can still see everything, but not add or change anything." + pay, True)
    if state == licensing.READONLY:
        return ("Treasury is read-only",
                f"Your Treasury licence ended on {_d(end)}, so Treasury is read-only. Every "
                f"page, report and backup is still there. On "
                f"{_d(ms['readonly_ends'] + dt.timedelta(days=1))} it will be suspended."
                + pay, True)
    link = _data_link(church)
    return ("Treasury is suspended",
            f"Your Treasury licence ended on {_d(end)} and Treasury is now suspended. Your "
            f"records are kept safely: a treasurer can sign in to renew or to download "
            f"all of the church's data"
            + (f" at {link}" if link else "") + "." + pay, True)


def _data_link(church):
    if church is None:
        return ""
    dom = church.domains.using("control").order_by("-is_primary", "host").first()
    return f"https://{dom.host}/backup/data-export/" if dom else ""


def due_day(schedule, day):
    """The latest scheduled day on or before ``day``, or None."""
    past = [d for d in schedule if d <= day]
    return max(past) if past else None


#: how late an ordinary reminder may still go out after a missed day
STALE_DAYS = 7
#: how late the suspended notice may still go out
SUSPENDED_STALE_DAYS = 30


def full_schedule(schedule, info):
    """The settings' schedule plus the first day of suspension."""
    return sorted(set(schedule) | {info.readonly_until_day + 1})


def letter(church, subject, text, invoice, settings, office):
    """A reminder as an email: the same words, with every way to pay and a
    button to renew."""
    pay = _pay_words(invoice, settings)
    blocks = [text.removesuffix(pay)]
    if pay:
        blocks += [f"Invoice {invoice.number} for {invoice.currency} "
                   f"{invoice.balance:,.2f} is due.",
                   notify.Facts(notify.pay_facts(invoice, settings))]
    url = notify.church_url(church, "/settings/plan/")
    if url:
        # office users who aren't treasurers get the later notices too
        blocks.append(notify.Button("Renew the licence", url,
                                    "for treasurers" if office else ""))
    return notify.letter(church, subject, blocks)


def _deliver(church, lic_end, day, invoice, subject, text, office, settings, today,
             dry_run=False):
    emails, phones = notify.recipients(church, office=office)
    sent = 0
    channels = []
    if settings.remind_by_email:
        channels += [("email", e) for e in emails]
    if settings.remind_by_sms:
        channels += [("sms", p) for p in phones]
    for channel, to in channels:
        if dry_run:
            if not ReminderLog.objects.using("control").filter(
                    church=church, licence_end=lic_end, day=day, channel=channel,
                    recipient=to[:200]).exists():
                sent += 1
            continue
        log = ReminderLog(church=church, invoice=invoice, licence_end=lic_end, day=day,
                          channel=channel, recipient=to[:200], subject=subject[:200])
        try:
            with transaction.atomic(using="control"):
                log.save(using="control")
        except IntegrityError:
            continue                    # already sent to this person
        try:
            if channel == "email":
                notify.email([to], subject,
                             letter(church, subject, text, invoice, settings, office))
            else:
                notify.sms(to, f"{church.name}: {text}"[:480])
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
            log.status = ReminderLog.FAILED
            log.detail = f"{type(exc).__name__}: {exc}"[:2000]
            log.save(using="control", update_fields=["status", "detail"])
    return sent


def run(today=None, send=True, dry_run=False):
    """One daily pass over every church's licence. Returns a summary.
    ``send=False`` raises invoices without emailing them and sends no
    reminders; ``dry_run`` only counts what a real run would do."""
    today = today or timezone.localdate()
    settings = BillingSettings.get()
    schedule = settings.schedule()
    summary = {"invoices": 0, "reminders": 0, "skipped": 0}
    if not dry_run:
        # a payment whose renewal failed part-way is finished first
        from billing.services import payments
        summary["applied"] = payments.finish_unapplied()
    licences = (Licence.objects.using("control").select_related("church", "plan")
                .filter(ends_on__isnull=False, church__is_training=False)
                .exclude(church__status=Church.ARCHIVED))
    for lic in licences:
        church = lic.church
        try:
            info = licensing.info_from_licence(lic)
            end = info.end
            day = (today - end).days
            billing = ChurchBilling.for_church(church)
            invoice = inv_service.open_renewal(lic)
            # the renewal invoice, from its day until the church is suspended
            if invoice is None and -settings.invoice_days_before <= day <= info.readonly_until_day \
                    and lic.term != "open":
                if dry_run:
                    lines = inv_service.renewal_lines(lic, today, settings)[3]
                    if sum((line.amount for line in lines), 0) > 0:
                        summary["invoices"] += 1
                else:
                    invoice = inv_service.raise_renewal(lic, today=today, send=send)
                    if invoice is not None:
                        summary["invoices"] += 1
            if invoice is not None and invoice.status == Invoice.PAID:
                continue
            if billing.paused(today):
                summary["skipped"] += 1
                continue
            rday = due_day(full_schedule(schedule, info), day)
            if rday is None:
                continue
            stale = (SUSPENDED_STALE_DAYS if info.state(today) == licensing.SUSPENDED
                     else STALE_DAYS)
            if day - rday > stale:
                continue                 # too stale to send now
            # logged under the scheduled day, worded for today
            subject, text, office = message(info, day, invoice, settings, church)
            if send or dry_run:
                summary["reminders"] += _deliver(church, end, rday, invoice, subject, text,
                                                 office, settings, today, dry_run=dry_run)
        except Exception:  # noqa: BLE001 - one church must not stop the rest
            logger.exception("Billing run failed for %s", church.code)
    return summary
