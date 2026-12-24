from django.urls import path

from tenants.views import LicenceBillingView, TrainingResetView

urlpatterns = [
    path("training/reset/", TrainingResetView.as_view(), name="training_reset"),
    path("settings/plan/", LicenceBillingView.as_view(), name="licence_billing"),
]
