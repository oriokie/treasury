"""Banners from the platform on every church page: Treasury support inside
the church, announcements, and the setup steps of a new church. Nothing is
shown in single-church mode, so KWS today sees no difference."""
import threading
import time

from django.utils import timezone

_lock = threading.Lock()
_cache = {}
TTL = 60


def _announcements(church):
    from django.db.models import Q
    from console.models import Announcement
    now_m = time.monotonic()
    with _lock:
        hit = _cache.get(church.pk)
        if hit and hit[0] > now_m:
            return hit[1]
    now = timezone.now()
    qs = (Announcement.objects.using("control")
          .filter(starts_at__lte=now)
          .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
          .filter(Q(all_churches=True) | Q(churches=church)).distinct())
    if church.is_training:
        qs = qs.filter(include_training=True) | qs.filter(churches=church)
    rows = [{"id": a.pk, "title": a.title, "body": a.body, "level": a.level}
            for a in qs.distinct().order_by("-starts_at")[:3]]
    with _lock:
        _cache[church.pk] = (now_m + TTL, rows)
    return rows


def clear():
    with _lock:
        _cache.clear()


def platform(request):
    from tenants import context
    church = context.current()
    if church is None or not context.multi_church():
        return {}
    out = {}
    try:
        from console import support
        out.update(support.banner(request))
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            out["ANNOUNCEMENTS"] = _announcements(church)
            out["SETUP_PENDING"] = _setup_pending(user)
            out["HELP_CASES"] = _help(church, user)
        else:
            from console import cases
            out["HELP_SIGNIN"] = cases.available(church)
    except Exception:  # noqa: BLE001 - a banner must never break a page
        pass
    return out


def _help(church, user):
    """The Help and support menu item: None hides it, else how many replies
    from support haven't been opened."""
    from console import cases
    from core.roles import is_portal_only
    if not cases.available(church) or is_portal_only(user):
        return None
    return {"unread": cases.for_church_user(church, user).filter(church_unread=True).count()}


def _setup_pending(user):
    from core.models import SiteConfig
    from core.roles import is_treasurer
    if not is_treasurer(user):
        return False
    return bool(getattr(SiteConfig.get(), "setup_pending", False))
