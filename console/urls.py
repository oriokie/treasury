"""Church-side URLs of the console app: support access, setup, and help."""
from django.urls import path

from console import church_cases, church_views

urlpatterns = [
    path("support/enter/", church_views.SupportEnterView.as_view(), name="support_enter"),
    path("support/exit/", church_views.SupportExitView.as_view(), name="support_exit"),
    path("settings/setup/", church_views.ChurchSetupView.as_view(), name="church_setup"),
    path("settings/support/", church_views.SupportAccessView.as_view(), name="support_access"),
    path("support/cant-sign-in/", church_cases.CantSignInView.as_view(),
         name="support_signin"),
    path("support/cases/", church_cases.CaseListView.as_view(), name="support_cases"),
    path("support/cases/new/", church_cases.CaseNewView.as_view(), name="support_case_new"),
    path("support/cases/<int:pk>/", church_cases.CaseDetailView.as_view(), name="support_case"),
    path("support/cases/files/<int:pk>/", church_cases.CaseFileView.as_view(),
         name="support_case_file"),
]
