"""The platform's own address: billing callbacks (phase 5), the platform
console and the public signup pages (phase 6). See tenants.platform."""
from django.urls import path

from billing import platform_views
from console import views, views_billing as vb, views_ops as vo, views_people as vp

urlpatterns = [
    path("", vo.root),
    path("healthz/", platform_views.health, name="platform_health"),
    path("platform/pay/<str:token>/<str:kind>/", platform_views.payment_callback,
         name="platform_payment_callback"),
    # public
    path("signup/", vo.signup_view),
    path("signup/check/", vo.signup_check),
    path("signup/confirm/<str:token>/", vo.signup_confirm),
    path("terms/", vo.legal, {"which": "terms"}),
    path("privacy/", vo.legal, {"which": "privacy"}),
    path("dpa/", vo.legal, {"which": "dpa"}),
    # console
    path("console/login/", views.login_view),
    path("console/logout/", views.logout_view),
    path("console/account/", views.account),
    path("console/", views.dashboard),
    path("console/churches/", views.churches),
    path("console/churches/new/", views.church_new),
    path("console/churches/new/check/", views.church_new_check),
    path("console/churches/<str:code>/", views.church_detail),
    path("console/churches/<str:code>/do/<str:action>/", views.church_action),
    path("console/churches/<str:code>/users/<int:pk>/", vp.user_detail),
    path("console/users/", vp.users),
    path("console/cases/", vp.case_list),
    path("console/cases/new/", vp.case_new),
    path("console/cases/<int:pk>/", vp.case_detail),
    path("console/cases/files/<int:pk>/", vp.case_file),
    path("console/jobs/<int:pk>/", views.job_detail),
    path("console/jobs/<int:pk>/<str:key>/<str:action>/", views.job_step),
    path("console/signups/", views.signups),
    path("console/signups/<int:pk>/<str:action>/", views.signup_action),
    path("console/billing/", vb.invoices),
    path("console/billing/invoices/<int:pk>/", vb.invoice_detail),
    path("console/billing/invoices/<int:pk>/pdf/", vb.invoice_pdf, {"kind": "invoice"}),
    path("console/billing/invoices/<int:pk>/<str:action>/", vb.invoice_action),
    path("console/billing/credit-notes/<int:pk>/pdf/", vb.invoice_pdf, {"kind": "credit"}),
    path("console/billing/receipts/<int:pk>/pdf/", vb.invoice_pdf, {"kind": "receipt"}),
    path("console/billing/payments/", vb.payments_list),
    path("console/billing/reminders/", vb.reminders),
    path("console/billing/reports/", vb.reports),
    path("console/billing/settings/", vb.billing_settings),
    path("console/billing/settings/register-urls/", vb.register_urls),
    path("console/plans/", vb.plans),
    path("console/releases/", vo.releases),
    path("console/releases/runs/<int:pk>/", vo.migration_run),
    path("console/health/", vo.health),
    path("console/announcements/", vo.announcements),
    path("console/staff/", vo.staff_list),
    path("console/settings/", vo.settings_view),
    path("console/audit/", views.audit_log),
]
