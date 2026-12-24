"""Church-side URLs of the console app: support access."""
from django.urls import path

from console import church_views

urlpatterns = [
    path("support/enter/", church_views.SupportEnterView.as_view(), name="support_enter"),
    path("support/exit/", church_views.SupportExitView.as_view(), name="support_exit"),
    path("settings/setup/", church_views.ChurchSetupView.as_view(), name="church_setup"),
    path("settings/support/", church_views.SupportAccessView.as_view(), name="support_access"),
]
