"""Favourite pages (B4 follow-up): pin any page to the top of the sidebar."""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from core import roles
from core.services import favourites as fav


class _NotPortal(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and roles.is_portal_member(request.user):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class FavouriteToggleView(_NotPortal, View):
    """The star beside each page's title: pin or unpin the page."""

    def post(self, request):
        path = request.POST.get("path", "")
        try:
            pinned = fav.toggle(request.user, path, request.POST.get("title", ""))
        except fav.FavouriteError as exc:
            if request.headers.get("Accept", "").startswith("application/json"):
                return JsonResponse({"ok": False, "error": str(exc)}, status=400)
            messages.error(request, str(exc))
            pinned = None
        if request.headers.get("Accept", "").startswith("application/json"):
            return JsonResponse({"ok": True, "pinned": pinned})
        if pinned is not None:
            messages.success(request, "Added to your favourites." if pinned
                             else "Removed from your favourites.")
        back = path if url_has_allowed_host_and_scheme(
            path, allowed_hosts={request.get_host()}) and fav.clean_path(path) else "favourites"
        return redirect(back)


class FavouritesView(_NotPortal, View):
    """Rename, reorder and remove favourite pages."""
    template_name = "core/favourites.html"

    def get(self, request):
        return render(request, self.template_name, {
            "pages": fav.pages_for(request.user), "max_pages": fav.MAX_PAGES})

    def post(self, request):
        action = request.POST.get("action")
        try:
            pk = int(request.POST.get("id") or 0)
        except ValueError:
            pk = 0
        try:
            if action == "rename":
                fav.rename(request.user, pk, request.POST.get("title", ""))
                messages.success(request, "Renamed.")
            elif action == "remove":
                fav.remove(request.user, pk)
                messages.success(request, "Removed from your favourites.")
            elif action in ("up", "down"):
                fav.move(request.user, pk, -1 if action == "up" else 1)
        except fav.FavouriteError as exc:
            messages.error(request, str(exc))
        return redirect("favourites")
