"""Background job pages (B6): progress, cancel, and whether the worker runs."""
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.views import View
from django.views.generic import TemplateView

from core.models import BackgroundJob
from core.permissions import ReadAccessMixin, TreasurerRequiredMixin
from core.services import jobs


class JobListView(ReadAccessMixin, TemplateView):
    template_name = "core/jobs.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["jobs"] = BackgroundJob.objects.select_related("created_by")[:100]
        ctx["worker"] = jobs.worker_status()
        ctx["enabled"] = jobs.enabled()
        return ctx


class JobDetailView(ReadAccessMixin, TemplateView):
    template_name = "core/job_detail.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["job"] = get_object_or_404(BackgroundJob, pk=kwargs["pk"])
        ctx["worker"] = jobs.worker_status()
        return ctx


class JobStatusView(ReadAccessMixin, View):
    """JSON for the progress bar."""

    def get(self, request, pk):
        job = get_object_or_404(BackgroundJob, pk=pk)
        w = jobs.worker_status()
        return JsonResponse({
            "status": job.status, "status_label": job.get_status_display(),
            "done": job.done, "failed": job.failed, "total": job.total,
            "pct": job.pct, "open": job.is_open, "result": job.result,
            "worker_ok": w["ok"]})


class JobActionView(TreasurerRequiredMixin, View):
    """Cancel a job, or run a queued import here and now when the worker is
    not running."""

    def post(self, request, pk):
        job = get_object_or_404(BackgroundJob, pk=pk)
        action = request.POST.get("action")
        if action == "cancel" and job.is_open:
            if jobs.cancel(job):
                messages.success(request, "Cancelled. Nothing more will be sent or imported.")
            else:
                messages.error(request, "This import is already running and cannot be "
                                        "stopped part-way. It will finish and report what it did.")
        elif (action == "run_here" and job.kind == BackgroundJob.Kind.STATEMENT_IMPORT
              and job.status == BackgroundJob.Status.QUEUED):
            if jobs._claim(job.pk):
                jobs.run_job(BackgroundJob.objects.get(pk=job.pk))
                messages.success(request, "Import run.")
        return redirect("job_detail", pk=job.pk)
