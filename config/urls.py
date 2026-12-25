from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_not_required
from accounts import views as accounts_views
from accounts import password_reset as self_reset_views
from benevolent import views_claim as benevolent_claim_views
from core import views_pwa

from core.views import DashboardView
from accounts.auth import TwoFactorLoginView

urlpatterns = [
    path("admin/", admin.site.urls),
    # Installing the app on a phone (G1)
    path("manifest.webmanifest", login_not_required(views_pwa.ManifestView.as_view()),
         name="pwa_manifest"),
    path("sw.js", login_not_required(views_pwa.ServiceWorkerView.as_view()), name="pwa_sw"),
    path("offline/", login_not_required(views_pwa.OfflineView.as_view()), name="pwa_offline"),
    path("accounts/login/", login_not_required(TwoFactorLoginView.as_view()), name="login"),
    path("accounts/logout/", accounts_views.SignOutView.as_view(), name="logout"),
    path("accounts/password_change/", auth_views.PasswordChangeView.as_view(
        template_name="registration/password_change.html",
        success_url="/accounts/login/"), name="password_change"),

    # Self-service password reset — SMS one-time-code channel (custom)
    path("accounts/forgot-password/",
         login_not_required(self_reset_views.SelfPasswordResetRequestView.as_view()),
         name="self_reset_request"),
    # A member opening their own portal login from the roll's phone number (D2).
    path("accounts/portal-claim/",
         login_not_required(benevolent_claim_views.PortalClaimStartView.as_view()),
         name="portal_claim_start"),
    path("accounts/portal-claim/verify/",
         login_not_required(benevolent_claim_views.PortalClaimVerifyView.as_view()),
         name="portal_claim_verify"),
    path("accounts/forgot-password/verify/",
         login_not_required(self_reset_views.SelfPasswordResetVerifyView.as_view()),
         name="self_reset_verify"),

    # Second half of the email channel: the link Django's PasswordResetForm
    # (called internally by SelfPasswordResetRequestView) emails out. Django's
    # own well-tested token mechanism; degrades to a no-op console backend if
    # SMTP isn't configured, same as the rest of this app's outbound email.
    path("accounts/forgot-password/email/confirm/<uidb64>/<token>/",
         login_not_required(auth_views.PasswordResetConfirmView.as_view(
             template_name="registration/self_reset_confirm.html",
             success_url="/accounts/login/")), name="password_reset_confirm"),

    path("", DashboardView.as_view(), name="dashboard"),
    path("", include("core.urls")),
    # multi-church: a training copy's Reset button (404 everywhere else)
    path("", include("tenants.urls")),
    path("", include("billing.urls")),
    path("", include("console.urls")),
    path("", include("accounts.urls")),
    path("", include("departments.urls")),
    path("", include("members.urls")),
    path("", include("giving.urls")),
    path("", include("statements.urls")),
    path("", include("cashbook.urls")),
    path("", include("envelopes.urls")),
    path("reports/", include("reports.urls")),
    path("loans/", include("loans.urls")),
    path("vendors/", include("vendors.urls")),
    path("benevolent/", include("benevolent.urls")),
    # The member self-service portal. Its own top-level prefix so the
    # confinement middleware has a single path to allow — see
    # core.middleware.PortalConfinementMiddleware.
    path("portal/", include("benevolent.urls_portal")),
    path("", include("assets.urls")),
    path("", include("ledger.urls")),
    path("", include("pledges.urls")),
    path("", include("leaders.urls")),
]

if settings.DEBUG:
    from tenants.storage import serve_church_media
    urlpatterns += static(settings.MEDIA_URL, view=serve_church_media)


handler500 = "core.views.error_500"
handler404 = "core.views.error_404"
handler403 = "core.views.error_403"
