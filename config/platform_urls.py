"""The platform's own address: billing callbacks (phase 5) and the platform
console (phase 6). See tenants.platform."""
from django.urls import path

from billing import platform_views

urlpatterns = [
    path("healthz/", platform_views.health, name="platform_health"),
    path("platform/pay/<str:token>/<str:kind>/", platform_views.payment_callback,
         name="platform_payment_callback"),
]
