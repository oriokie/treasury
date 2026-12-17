"""Favourite pages: each user pins the pages they use most to the top of the
sidebar (B4 follow-up). Starred reports keep working beside them.

Stored as an ordered list on the user's ``UserPreference`` row, which every
page already reads once, so the menu costs no extra query."""
from django.db import transaction
from django.urls import Resolver404, resolve

from core.models import UserPreference

MAX_PAGES = 15
# Pages that make no sense as a shortcut: actions, sign-out, the favourites
# screens themselves, and things that only answer POST or JSON.
_NOT_PINNABLE = {"logout", "favourite_toggle", "favourites", "inbox_count",
                 "preference_update", "table_state", "pwa_manifest", "pwa_sw",
                 "pwa_offline"}


class FavouriteError(ValueError):
    pass


def clean_path(path):
    """A local path that resolves to one of this app's pages, or None."""
    path = (path or "").strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path or len(path) > 300:
        return None
    try:
        match = resolve(path.split("?", 1)[0])
    except Resolver404:
        return None
    if match.url_name in _NOT_PINNABLE:
        return None
    return path


def clean_title(title, path):
    title = " ".join((title or "").split())[:80]
    return title or path.split("?", 1)[0].strip("/").replace("/", " › ")[:80] or "Home"


def _valid(items):
    out = []
    for it in items or []:
        if isinstance(it, dict) and isinstance(it.get("path"), str) and it.get("path"):
            out.append({"path": it["path"], "title": str(it.get("title") or it["path"])[:80]})
    return out


def pages_for(user, pref=None):
    """[{id, path, title}] in menu order; id is the position, from 1."""
    if not (user and getattr(user, "is_authenticated", False)):
        return []
    pref = pref or UserPreference.get_for(user)
    if pref is None:
        return []
    return [dict(it, id=n) for n, it in enumerate(_valid(pref.favourite_pages), start=1)]


@transaction.atomic
def _edit(user, fn):
    UserPreference.get_for(user)                     # make sure the row exists
    pref = UserPreference.objects.select_for_update().get(user=user)
    items = _valid(pref.favourite_pages)
    result = fn(items)
    pref.favourite_pages = items
    pref.save(update_fields=["favourite_pages", "updated_at"])
    # keep this request's cached copy in step
    from core.numberstyle import _pref_slot
    slot = _pref_slot.get()
    if slot is not None and slot.get("user_id") == user.pk:
        slot["pref"].favourite_pages = items
    return result


def toggle(user, path, title=""):
    """Pin the page, or unpin it if already pinned. True when now pinned."""
    clean = clean_path(path)
    if clean is None:
        raise FavouriteError("That page can't be added to favourites.")

    def go(items):
        for i, it in enumerate(items):
            if it["path"] == clean:
                del items[i]
                return False
        if len(items) >= MAX_PAGES:
            raise FavouriteError(f"You can pin up to {MAX_PAGES} pages. Remove one first.")
        items.append({"path": clean, "title": clean_title(title, clean)})
        return True
    return _edit(user, go)


def _index(items, pk):
    i = (pk or 0) - 1
    if not 0 <= i < len(items):
        raise FavouriteError("That favourite no longer exists.")
    return i


def rename(user, pk, title):
    def go(items):
        i = _index(items, pk)
        items[i]["title"] = clean_title(title, items[i]["path"])
    _edit(user, go)


def remove(user, pk):
    def go(items):
        del items[_index(items, pk)]
    _edit(user, go)


def move(user, pk, step):
    """Move a favourite one place up (step -1) or down (step +1)."""
    def go(items):
        i = _index(items, pk)
        j = i + step
        if 0 <= j < len(items):
            items[i], items[j] = items[j], items[i]
    _edit(user, go)
