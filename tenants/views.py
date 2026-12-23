"""The Reset button of a training church."""
import threading

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views import View

from tenants import context


def may_reset_training(user):
    if user is None or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    from core import roles
    return roles.TREASURER in roles.user_roles(user)


class TrainingResetView(View):
    """Only a training church has this page; only its treasurer may use it.
    The copy runs in the background and takes a few minutes."""

    template_name = "tenants/training_reset.html"

    def _church(self, request):
        church = context.current()
        if church is None or not church.is_training:
            raise Http404
        if not may_reset_training(request.user):
            raise Http404
        return church

    def get(self, request):
        church = self._church(request)
        return render(request, self.template_name, {"church": church})

    def post(self, request):
        church = self._church(request)
        if request.POST.get("confirm") != "RESET":
            messages.error(request, "Type RESET to confirm.")
            return redirect("training_reset")
        from tenants import lookup, training
        fresh = lookup.church_by_code(church.code)

        def run():
            try:
                training.reset(fresh)
            except Exception:  # noqa: BLE001
                import logging
                logging.getLogger(__name__).exception(
                    "Training reset failed for %s", fresh.code)
        threading.Thread(target=run, name="training-reset", daemon=True).start()
        messages.success(request, "Reset started. The training data is copied fresh "
                                  "from the real books and scrambled; it takes a few "
                                  "minutes, and you will need to sign in again.")
        return redirect("training_reset")
