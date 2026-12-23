"""Lightweight in-app notifications (with optional email) for office staff.

Who hears about what is decided by ROLE. Each kind of notice names the same
permission check that guards the page where the notice is acted on, so the
bell only ever tells a person about something they can actually do:

  * an expense, claim or budget proposal awaiting approval, a contribution
    link that failed, an error alert  -> whoever may approve (treasurers)
  * an advance line deleted           -> whoever manages staff advances
  * a benevolent case event           -> the benevolent officer for that step
  * a member pledge needing review    -> whoever may approve THAT pledge
                                         (treasurers, and the leaders of the
                                         fund it was made to)

Because those checks honour assigned profiles as well as role groups
(core.roles / core.rights), a church that hands advances or benevolent work
to someone through a profile gets the notices routed to them too.

A notice is never broadcast. An earlier version wrote one row with no
recipient whenever nobody matched (typically when the only treasurer was a
superuser outside the Treasurer group), and a row with no recipient showed on
every office user's bell: leaders, elders, auditors and assistants all saw
approvals, pledges and benevolent cases that were not theirs.
"""
import logging

from django.contrib.auth.models import User
from django.db.models import Q

from core import roles
from core.models import Notification, SiteConfig

log = logging.getLogger(__name__)


# kind -> name of the core.roles check a user must pass to receive it.
# Kinds not listed go to whoever may approve (the treasurers), which is where
# every notice was meant to go before.
KIND_AUDIENCE = {
    "APPROVAL": "can_approve",
    "REMITTANCE": "can_approve",
    "BUDGET": "can_approve",
    "GENERAL": "can_approve",
    "ERROR": "can_approve",
    "pledge": "can_approve",
    "advance_line_deleted": "can_manage_advances",
    # benevolent staff notices (benevolent.services.cases._notify)
    "BENEVOLENT_CASE_SUBMITTED": "can_manage_benevolent_cases",
    "BENEVOLENT_COMMITTEE_PENDING": "can_approve_benevolent",
    "BENEVOLENT_CASE_APPROVED": "can_manage_benevolent_cases",
    "BENEVOLENT_CASE_REJECTED": "can_manage_benevolent_cases",
    "BENEVOLENT_PAYOUT_RAISED": "can_approve",
    "BENEVOLENT_FUNDING_TARGET_REACHED": "can_manage_benevolent_finance",
}
DEFAULT_AUDIENCE = "can_approve"


def audience_for(kind):
    return getattr(roles, KIND_AUDIENCE.get(kind, DEFAULT_AUDIENCE))


def office_users():
    """Active users who work in the church office (or are superusers). A
    portal member never receives an office notice, whatever a profile says."""
    qs = (User.objects.filter(is_active=True)
          .prefetch_related("groups", "profiles").order_by("pk"))
    return [u for u in qs
            if u.is_superuser or roles.OFFICE_ROLES & roles.user_roles(u)]


def notify(kind, message, link="", recipients=None, email=None, audience=None,
           exclude=None):
    """Create a notification for each recipient and, if enabled, send an email
    too.

    Without explicit `recipients` the notice goes to every office user who
    passes `audience` (a callable taking a user), or by default the check that
    `kind` maps to in KIND_AUDIENCE. `exclude` drops one user, such as the
    person whose own action raised it. When nobody qualifies nothing is
    written: a notice is never shown to everyone. Never raises into the caller.
    """
    try:
        from core.modules import path_is_on
        if link and str(link).startswith("/") and not path_is_on(str(link)):
            # about a switched-off module (Settings -> Modules): nobody can
            # open it, so neither the bell nor an email should raise it
            log.info("notification %s skipped, its module is off: %s",
                     kind, message[:80])
            return
        if recipients is not None:
            users = [u for u in recipients if u is not None]
        else:
            check = audience or audience_for(kind)
            skip = getattr(exclude, "pk", exclude)
            users = [u for u in office_users() if u.pk != skip and check(u)]
        if not users:
            log.info("notification %s had no one to go to: %s", kind, message[:80])
            return
        Notification.objects.bulk_create(
            [Notification(recipient=u, kind=kind, message=message[:255], link=link)
             for u in users])
        cfg = SiteConfig.get()
        if (email if email is not None else cfg.notify_email_enabled):
            _email(users, message)
    except Exception:
        log.exception("could not create notification %s", kind)


def visible_to(user):
    """The notifications `user` may see: their own, plus any old broadcast row
    (recipient left empty by earlier versions) only if they are a treasurer,
    which is who those rows were meant for."""
    if not getattr(user, "is_authenticated", False):
        return Notification.objects.none()
    q = Q(recipient=user)
    if roles.can_approve(user):
        q |= Q(recipient__isnull=True)
    return Notification.objects.filter(q)


def tell_user(user, message, link="", phone="", kind="REQUEST"):
    """Tell one person about their own request: in-app always, SMS when SMS is
    on and a phone is given, and Telegram when they have linked the bot. Never
    raises: a failed text must not undo the action that caused it."""
    notify(kind, message, link=link, recipients=[user])
    try:
        from core.models import TelegramSession
        cfg = SiteConfig.get()
        if cfg.sms_active and phone:
            from core.services.sms import send_sms
            send_sms(phone, f"{cfg.church_name}: {message}"[:300], cfg)
        if cfg.telegram_active:
            chats = list(TelegramSession.objects.filter(user=user)
                         .values_list("chat_id", flat=True))
            if chats:
                from core.services.telegram_bot import send_message
                for chat in chats:
                    send_message(chat, message, cfg)
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("could not notify user %s", user.pk)


def _email(users, message):
    from core.services.email import send_email, is_configured
    if not is_configured():
        return
    addrs = [u.email for u in users if getattr(u, "email", "")]
    if addrs:
        send_email("Church treasury notification", message, addrs)


def alert_admins_error(summary, detail=""):
    """Alert the admin that an unexpected error occurred, via whichever channels
    are enabled (in-app + email always; SMS / WhatsApp if turned on and a number
    is set). Never raises into the caller — error handling must not error."""
    try:
        cfg = SiteConfig.get()
        msg = f"Treasury error: {summary}"[:255]
        # always record an in-app notification for treasurers
        notify("ERROR", msg, email=cfg.error_alerts_enabled and cfg.notify_email_enabled)
        if not cfg.error_alerts_enabled:
            return
        phone = (cfg.error_alert_phone or "").strip()
        if phone and cfg.sms_enabled:
            from core.services.sms import send_sms
            send_sms(phone, msg, cfg, system=True)
        if phone and cfg.whatsapp_enabled:
            from core.services.whatsapp import send_whatsapp
            send_whatsapp(phone, msg, cfg, system=True)
    except Exception:
        pass


def unread_count(user):
    if not getattr(user, "is_authenticated", False):
        return 0
    qs = visible_to(user).filter(read=False)
    from core.modules import off_modules
    if not off_modules():
        return qs.count()
    return len(hide_off_modules(qs.only("id", "link")))


def hide_off_modules(notifications):
    """Notifications without those about a switched-off module (their link
    opens one of its pages). They are kept, and show again when it is back."""
    from core.modules import links_on
    return links_on(list(notifications), key="link")
