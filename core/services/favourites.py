"""Favourite pages: each user pins the pages they use most to the top of the
sidebar (B4 follow-up). Starred reports keep working beside them."""
from django.db import transaction
from django.db.models import Max
from django.urls import Resolver404, resolve

from core.models import FavouritePage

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


def pages_for(user):
    if not (user and user.is_authenticated):
        return []
    return list(FavouritePage.objects.filter(user=user).values("id", "path", "title"))


@transaction.atomic
def toggle(user, path, title=""):
    """Pin the page, or unpin it if it is already pinned. Returns True when it
    is now pinned."""
    clean = clean_path(path)
    if clean is None:
        raise FavouriteError("That page can't be added to favourites.")
    existing = FavouritePage.objects.select_for_update().filter(user=user, path=clean).first()
    if existing:
        existing.delete()
        return False
    if FavouritePage.objects.filter(user=user).count() >= MAX_PAGES:
        raise FavouriteError(f"You can pin up to {MAX_PAGES} pages. Remove one first.")
    top = FavouritePage.objects.filter(user=user).aggregate(m=Max("position"))["m"]
    FavouritePage.objects.create(user=user, path=clean, title=clean_title(title, clean),
                                 position=(top or 0) + 1)
    return True


def rename(user, pk, title):
    fav = FavouritePage.objects.filter(user=user, pk=pk).first()
    if fav is None:
        raise FavouriteError("That favourite no longer exists.")
    fav.title = clean_title(title, fav.path)
    fav.save(update_fields=["title"])


def remove(user, pk):
    FavouritePage.objects.filter(user=user, pk=pk).delete()


@transaction.atomic
def move(user, pk, step):
    """Move a favourite one place up (step -1) or down (step +1)."""
    favs = list(FavouritePage.objects.select_for_update().filter(user=user))
    idx = next((i for i, f in enumerate(favs) if f.pk == pk), None)
    if idx is None:
        return
    j = idx + step
    if 0 <= j < len(favs):
        favs[idx], favs[j] = favs[j], favs[idx]
    for n, f in enumerate(favs, start=1):
        if f.position != n:
            f.position = n
            f.save(update_fields=["position"])
