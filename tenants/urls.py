from django.urls import path

from tenants.views import TrainingResetView

urlpatterns = [
    path("training/reset/", TrainingResetView.as_view(), name="training_reset"),
]
