"""Outgoing email via the SMTP settings stored in SiteConfig (Settings → Email).

Builds a runtime connection from the DB config rather than static Django settings,
so the treasurer can configure email from the UI. All sends are best-effort.

A church on the shared service that has not set up its own email sends
through Treasury's own email instead (``Church.platform_email``), from
"<church name> <DEFAULT_FROM_EMAIL>" with replies going to the church. A
church that has its own email always uses it. A single-church install, and
any church with the switch off (KWS), works exactly as before.
"""
from email.utils import formataddr, parseaddr

from django.conf import settings

from core.models import SiteConfig


def _connection(cfg):
    from django.core.mail import get_connection
    port = cfg.email_port or 587
    # Port 465 is implicit SSL (SMTPS); 587 is STARTTLS. They are mutually
    # exclusive in Django's SMTP backend, and using STARTTLS against a 465 port
    # makes the socket hang until it times out — the cause of the disconnect.
    use_ssl = bool(getattr(cfg, "email_use_ssl", False)) or port == 465
    use_tls = bool(cfg.email_use_tls) and not use_ssl
    return get_connection(
        backend="django.core.mail.backends.smtp.EmailBackend",
        host=cfg.email_host, port=port,
        username=cfg.email_host_user or None,
        password=cfg.email_host_password or None,
        use_tls=use_tls, use_ssl=use_ssl,
        timeout=30)


def own_configured(cfg=None):
    """True when the church has set up its own outgoing email."""
    cfg = cfg or SiteConfig.get()
    return bool(cfg.email_enabled and cfg.email_host and cfg.email_from)


def platform_fallback(cfg=None):
    """True when this church's email goes through Treasury's own: it has no
    email of its own, the console allows it for this church, and Treasury's
    email (DJANGO_EMAIL_HOST) is set up."""
    from tenants import context
    if not context.multi_church() or not getattr(settings, "PLATFORM_EMAIL_READY", False):
        return False
    church = context.current()
    if church is None or not getattr(church, "platform_email", False):
        return False
    return not own_configured(cfg)


def is_configured(cfg=None):
    """True when email can be sent: the church's own, or Treasury's for it."""
    cfg = cfg or SiteConfig.get()
    return own_configured(cfg) or platform_fallback(cfg)


def _platform_sender(cfg):
    """(from address, reply-to list) for an email sent through Treasury's own
    email on the church's behalf."""
    from tenants import context
    church = context.current()
    name = (cfg.church_name or getattr(church, "name", "") or "Treasury").strip()
    address = parseaddr(getattr(settings, "DEFAULT_FROM_EMAIL", "") or "")[1]
    sender = formataddr((name, address)) if address else settings.DEFAULT_FROM_EMAIL
    reply = parseaddr(cfg.email_from or "")[1] or _church_contact_email(church)
    return sender, [reply] if reply else None


def _church_contact_email(church):
    """The church's billing contact address, for replies, or ""."""
    if church is None:
        return ""
    try:
        from billing.models import ChurchBilling
        b = ChurchBilling.objects.using("control").filter(church_id=church.pk).first()
        return (b.email or "").strip() if b else ""
    except Exception:  # noqa: BLE001
        return ""


def send_email(subject, body, to, cfg=None, html=None, attachments=None):
    """Send an email. Returns (ok, detail). Never raises into the caller.
    `attachments` is a list of (filename, content_bytes, mimetype)."""
    cfg = cfg or SiteConfig.get()
    if not is_configured(cfg):
        return False, "Email is not enabled/configured in Settings → Email."
    recipients = [to] if isinstance(to, str) else list(to)
    recipients = [r for r in recipients if r]
    if not recipients:
        return False, "No recipient email address."
    try:
        from django.core.mail import EmailMultiAlternatives
        if own_configured(cfg):
            msg = EmailMultiAlternatives(subject, body, cfg.email_from, recipients,
                                         connection=_connection(cfg))
        else:
            sender, reply_to = _platform_sender(cfg)
            msg = EmailMultiAlternatives(subject, body, sender, recipients,
                                         reply_to=reply_to)
        if html:
            msg.attach_alternative(html, "text/html")
        for (fname, content, mimetype) in (attachments or []):
            msg.attach(fname, content, mimetype)
        msg.send(fail_silently=False)
        return True, f"Sent to {', '.join(recipients)}."
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def test_email(to, cfg=None):
    """Tests the church's own settings, so it never passes on Treasury's email."""
    cfg = cfg or SiteConfig.get()
    if not own_configured(cfg) and platform_fallback(cfg):
        return False, ("Fill in and switch on the email settings first. Until then, "
                       "Treasury sends your church's emails for you.")
    return send_email("Church treasury — test email",
                      "This is a test email from your church treasury system. "
                      "If you received it, email is configured correctly.", to, cfg)
