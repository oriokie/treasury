"""Ending a user's sessions, for the church's own Users page and for
Treasury support's sign-in resets."""


def end_all(user):
    """Sign ``user`` out of every browser. Returns how many sessions ended."""
    from django.contrib.sessions.models import Session
    ended = 0
    for s in Session.objects.all():
        try:
            if str(s.get_decoded().get("_auth_user_id")) == str(user.pk):
                s.delete()
                ended += 1
        except Exception:  # noqa: BLE001 - an unreadable session is nobody's
            continue
    return ended
