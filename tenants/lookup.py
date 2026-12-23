"""Finding the church for an address, with a short in-process cache so most
requests do not read the control database at all."""
import threading
import time

from tenants.models import Church, ChurchDomain, normalise_host

TTL_SECONDS = 60
_lock = threading.Lock()
_cache = {}     # host -> (expires_at, church or None)


def clear():
    with _lock:
        _cache.clear()


def church_for_host(host):
    """The church answering on ``host``, or None. Cached for a minute; a
    church that is unknown is cached too, so a scan of made-up addresses does
    not reach the control database every time."""
    host = normalise_host(host)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(host)
        if hit and hit[0] > now:
            return hit[1]
    domain = (ChurchDomain.objects.using("control").select_related("church")
              .filter(host=host).first())
    church = domain.church if domain else None
    with _lock:
        if len(_cache) > 10000:
            _cache.clear()
        _cache[host] = (now + TTL_SECONDS, church)
    return church


def church_by_code(code):
    return Church.objects.using("control").filter(code=code).first()


def active_churches():
    return list(Church.objects.using("control")
                .filter(status=Church.ACTIVE).order_by("code"))
