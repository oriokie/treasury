"""Lightweight in-app notifications (with optional email) for treasurers."""
from django.contrib.auth.models import User

from core.models import Notification, SiteConfig
from core.roles import TREASURER


def _treasurers():
    return User.objects.filter(groups__name=TREASURER, is_active=True).distinct()


def notify(kind, message, link="", recipients=None, email=None):
    """Create a notification for each recipient (default: all treasurers) and,
    if enabled, send an email too. Never raises into the caller."""
    try:
        users = list(recipients) if recipients is not None else list(_treasurers())
        objs = [Notification(recipient=u, kind=kind, message=message[:255], link=link)
                for u in users] or [Notification(kind=kind, message=message[:255], link=link)]
        Notification.objects.bulk_create(objs)
        cfg = SiteConfig.get()
        if (email if email is not None else cfg.notify_email_enabled):
            _email(users, message)
    except Exception:
        pass


def tell_user(user, message, link="", phone="", kind="REQUEST"):
    """Tell one person about their own request: in-app always, SMS when SMS is
    on and a phone is given, and Telegram when they have linked the bot. Never
    raises: a failed text must not undo the action that caused it."""
    notify(kind, message, link=link, recipients=[user])
    try:
        from core.models import TelegramSession
        cfg = SiteConfig.get()
        if cfg.sms_enabled and phone:
            from core.services.sms import send_sms
            send_sms(phone, f"{cfg.church_name}: {message}"[:300], cfg)
        if getattr(cfg, "telegram_enabled", False):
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
            send_sms(phone, msg, cfg)
        if phone and cfg.whatsapp_enabled:
            from core.services.whatsapp import send_whatsapp
            send_whatsapp(phone, msg, cfg)
    except Exception:
        pass


def unread_count(user):
    if not getattr(user, "is_authenticated", False):
        return 0
    from django.db.models import Q
    return Notification.objects.filter(
        Q(recipient=user) | Q(recipient__isnull=True), read=False).count()
