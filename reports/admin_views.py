"""Report administration views — Designer, Library, Feature Adoption Dashboard,
Schedules and Branding. These are the human entry points to the
configuration-driven reporting platform.

Access is gated to staff/admin (TreasurerRequiredMixin for edit actions,
ReportAccessMixin for read-only library). No accounting logic lives here — these
views arrange registered components and read the registries; every figure still
comes from the Financial Metrics Registry via the engine.
"""
from __future__ import annotations

import json

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from core.permissions import ReportAccessMixin, TreasurerRequiredMixin


# ===========================================================================
# Report Library — the central entry point
# ===========================================================================

class ReportLibraryView(ReportAccessMixin, TemplateView):
    """Central catalogue of every report — code-defined and designed — with
    categories, tags, search, favourites, and recently/frequently used."""
    template_name = "reports/library.html"

    def get_context_data(self, **kwargs):
        from core.reporting import registry
        from reports.models import (ReportDefinition, ReportFavourite,
                                    ReportUsage, ReportSchedule, ReportSnapshot)
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        q = (self.request.GET.get("q") or "").strip().lower()

        # ensure enabled designed reports are registered so they appear here
        try:
            from reports.services.designer import register_definition, DefinitionError
            for d in ReportDefinition.objects.filter(enabled=True):
                if registry.get(d.engine_key) is None:
                    try:
                        register_definition(d)
                    except DefinitionError:
                        pass
        except Exception:  # noqa: BLE001
            pass

        reports = registry.visible_to(user)
        # attach designed-report metadata (tags/category already on Report)
        items = []
        fav_keys = set(ReportFavourite.objects.filter(user=user)
                       .values_list("report_key", flat=True))
        for r in reports:
            if q and q not in r.title.lower() and q not in r.key.lower() \
                    and q not in (r.description or "").lower():
                continue
            items.append({
                "key": r.key, "title": r.title, "category": r.category,
                "description": r.description,
                "is_favourite": r.key in fav_keys,
                "designed": r.key.startswith("def__"),
            })
        by_category = {}
        for it in items:
            by_category.setdefault(it["category"], []).append(it)

        # recently used (this user) and frequently used (all)
        recent = list(ReportUsage.objects.filter(user=user)
                      .values_list("report_key", flat=True)[:20])
        seen, recent_unique = set(), []
        for k in recent:
            if k not in seen:
                seen.add(k); recent_unique.append(k)
        from django.db.models import Count
        frequent = list(ReportUsage.objects.values("report_key")
                        .annotate(n=Count("id")).order_by("-n")[:8])

        ctx.update({
            "by_category": by_category,
            "favourites": [it for it in items if it["is_favourite"]],
            "recent": recent_unique[:8],
            "frequent": frequent,
            "q": q,
            "definition_count": ReportDefinition.objects.count(),
            "schedule_count": ReportSchedule.objects.filter(enabled=True).count(),
            "snapshot_count": ReportSnapshot.objects.count(),
        })
        return ctx


class ToggleFavouriteView(ReportAccessMixin, View):
    def post(self, request, key):
        from reports.models import ReportFavourite
        fav, created = ReportFavourite.objects.get_or_create(
            report_key=key, user=request.user)
        if not created:
            fav.delete()
        return redirect(request.META.get("HTTP_REFERER") or reverse("report_library"))


# ===========================================================================
# Feature Adoption Dashboard
# ===========================================================================

class AdoptionDashboardView(ReportAccessMixin, TemplateView):
    """Platform-health dashboard: registry adoption, engine adoption, narrative
    coverage, component reuse, renderer usage, snapshot coverage, remaining
    legacy reports, deferred recommendations, consistency status, and report
    generation stats."""
    template_name = "reports/adoption_dashboard.html"

    def get_context_data(self, **kwargs):
        from core.reporting import registry, renderer_registry
        from core.reporting.components import component_registry
        from core.reporting.narrative import narrative_registry
        from core.metrics import metrics
        from reports.models import ReportSnapshot, ReportUsage, ReportSchedule
        from django.db.models import Count, Avg
        ctx = super().get_context_data(**kwargs)

        engine_reports = list(registry.all())
        # component reuse across engine reports
        comp_use = {}
        for r in engine_reports:
            for s in r.sections:
                ck = getattr(s, "key", "")
                comp_use[ck] = comp_use.get(ck, 0) + 1

        # snapshot coverage: which reports have at least one snapshot
        snap_keys = set(ReportSnapshot.objects.values_list(
            "report_key", flat=True).distinct())

        # generation stats
        usage_stats = ReportUsage.objects.aggregate(
            n=Count("id"), avg_ms=Avg("render_ms"))
        top_reports = list(ReportUsage.objects.values("report_key")
                           .annotate(n=Count("id")).order_by("-n")[:10])

        # deferred recommendations count (parse docs/recommendations.md headings)
        deferred = self._count_deferred()

        ctx.update({
            "metrics_count": len(metrics.registry),
            "engine_report_count": len(engine_reports),
            "component_count": len(component_registry._factories),
            "narrative_count": len(narrative_registry.keys()),
            "renderer_formats": renderer_registry.formats(),
            "component_reuse": sorted(comp_use.items(),
                                      key=lambda kv: -kv[1])[:15],
            "snapshot_report_count": len(snap_keys),
            "snapshot_total": ReportSnapshot.objects.count(),
            "usage_total": usage_stats["n"] or 0,
            "avg_render_ms": round(usage_stats["avg_ms"] or 0, 1),
            "top_reports": top_reports,
            "active_schedules": ReportSchedule.objects.filter(enabled=True).count(),
            "failed_runs": self._failed_runs(),
            "deferred_recommendations": deferred,
            "legacy_remaining": self._legacy_remaining(),
        })
        return ctx

    @staticmethod
    def _count_deferred():
        try:
            import os
            from django.conf import settings
            path = os.path.join(settings.BASE_DIR, "docs", "recommendations.md")
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            # count headings that are not marked ADDRESSED
            import re
            heads = re.findall(r"^## \d+\.(.+)$", text, re.M)
            return sum(1 for h in heads if "ADDRESSED" not in h.upper())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _failed_runs():
        from reports.models import ScheduleRun
        return ScheduleRun.objects.filter(
            status=ScheduleRun.Status.FAILED).count()

    @staticmethod
    def _legacy_remaining():
        # a static, honest list mirroring docs/REPORT_MIGRATION_STATUS.md
        return [
            "Detailed Statement of Financial Position (NBV/prepayments/advances)",
            "Operational registers (Cash Book, Payment/Receipt/Cheque, Journal, "
            "Ledger, Asset/Depreciation, Envelope, Pledge, Audit)",
            "Member & ministry statements (Member/Contribution/Giving history, "
            "Donor, Ministry, Leader)",
        ]


# ===========================================================================
# Report Designer
# ===========================================================================

class DesignerListView(TreasurerRequiredMixin, TemplateView):
    template_name = "reports/designer_list.html"

    def get_context_data(self, **kwargs):
        from reports.models import ReportDefinition
        ctx = super().get_context_data(**kwargs)
        from reports.services import designer_templates
        defs = list(ReportDefinition.objects.select_related("owner")
                    .order_by("-updated_at"))
        for d in defs:
            d.section_count = len(d.sections) if isinstance(d.sections, list) else 0
        ctx["definitions"] = defs
        ctx["categories"] = sorted({d.category for d in defs})
        ctx["templates"] = designer_templates.summaries()
        return ctx


class DesignerEditView(TreasurerRequiredMixin, View):
    """Create/edit a report definition in the visual Report Builder: add a
    component from the palette (click or drag), fill in its fields with real
    form controls, drag or arrow-key to reorder, and watch a live preview
    beside the editor. "Build your own" components let a treasurer choose the
    figures, data, columns, conditions and chart type, all from the metrics
    registry. The wire format saved to ``ReportDefinition`` is unchanged (JSON
    section/filter lists, plus ``page_settings`` and ``tags``), and an
    "Advanced" panel still shows the raw JSON, kept in sync both ways."""
    template_name = "reports/designer_edit.html"

    def _palette(self):
        from core.reporting import builder
        from core.reporting.components import component_registry
        from core.reporting.narrative import narrative_registry
        from reports.services import designer_templates
        from reports.services.designer import PAGE_SETTING_CHOICES
        components = component_registry.by_category(designer_safe_only=True)
        # "Build your own" first: it is what most people come here for
        ordered = {}
        if "Build your own" in components:
            rank = {"metric_cards": 0, "data_table": 1, "data_chart": 2}
            ordered["Build your own"] = sorted(components.pop("Build your own"),
                                              key=lambda c: rank.get(c["key"], 9))
        for k in ("Text", "Summary", "Financial"):
            if k in components:
                ordered[k] = components.pop(k)
        ordered.update(components)
        return {
            # designer_safe_only: components needing Python code (chart,
            # appendix, financial_statement) are excluded — see the
            # designer_safe flag on ComponentRegistry.register().
            "components": ordered,
            "narratives": [{"key": n.key, "title": n.title}
                          for n in narrative_registry.all()],
            "builder": builder.catalogue(),
            "templates": designer_templates.summaries(),
            "page_choices": PAGE_SETTING_CHOICES,
        }

    def _ctx(self, definition, *, sections, filters, page_settings, tags,
             template_key=""):
        return {
            "definition": definition,
            "palette": self._palette(),
            "sections_data": sections,
            "filters_data": filters,
            "meta_data": {
                "page_settings": page_settings or {},
                "tags": tags or [],
                "key": definition.key if definition and definition.pk else "",
                "version": definition.template_version if definition and definition.pk else 0,
                "template": template_key,
            },
        }

    def get(self, request, key=None):
        from reports.models import ReportDefinition
        from reports.services.designer_templates import get_template
        definition = None
        if key:
            definition = get_object_or_404(ReportDefinition, key=key)
            return render(request, self.template_name, self._ctx(
                definition, sections=definition.sections,
                filters=definition.filters,
                page_settings=definition.page_settings, tags=definition.tags))
        tpl = get_template(request.GET.get("template") or "")
        if tpl and tpl["key"] != "blank":
            draft = ReportDefinition(title=tpl["label"], category=tpl["category"],
                                     description=tpl["description"])
            return render(request, self.template_name, self._ctx(
                draft, sections=tpl["sections"], filters=tpl["filters"],
                page_settings=tpl.get("page_settings", {}), tags=[],
                template_key=tpl["key"]))
        return render(request, self.template_name, self._ctx(
            None, sections=[], filters=[], page_settings={}, tags=[]))

    def post(self, request, key=None):
        from reports.models import ReportDefinition
        from reports.services.designer import (validate_definition,
                                              register_definition,
                                              DefinitionError)
        from django.utils.text import slugify
        data = request.POST
        try:
            sections = json.loads(data.get("sections") or "[]")
            filters = json.loads(data.get("filters") or "[]")
            page_settings = json.loads(data.get("page_settings") or "{}")
        except json.JSONDecodeError as e:
            messages.error(request, f"Invalid JSON: {e}")
            return redirect(request.path)
        if not isinstance(page_settings, dict):
            page_settings = {}
        tags = [t.strip() for t in (data.get("tags") or "").split(",") if t.strip()][:20]

        new_key = key or slugify(data.get("key") or data.get("title") or "")[:100]
        if not new_key:
            messages.error(request, "A key or title is required.")
            return redirect(reverse("designer_new"))

        definition = (ReportDefinition.objects.filter(key=key).first()
                      if key else ReportDefinition(key=new_key))
        if definition is None:
            definition = ReportDefinition(key=new_key)
        if not key and ReportDefinition.objects.filter(key=new_key).exists():
            messages.error(request, f"A report with the key '{new_key}' already "
                                    "exists — choose another title or key.")
            draft = ReportDefinition(title=data.get("title") or new_key,
                                     description=data.get("description", ""),
                                     category=data.get("category") or "Custom",
                                     permission=data.get("permission") or "reports",
                                     enabled=data.get("enabled") == "on")
            return render(request, self.template_name, self._ctx(
                draft, sections=sections, filters=filters,
                page_settings=page_settings, tags=tags))
        definition.title = data.get("title") or definition.title or new_key
        definition.description = data.get("description", "")
        definition.category = data.get("category") or "Custom"
        definition.permission = data.get("permission") or "reports"
        definition.enabled = data.get("enabled") == "on"
        definition.sections = sections
        definition.filters = filters
        definition.page_settings = page_settings
        definition.tags = tags
        if definition.pk:
            definition.bump_version()
        if not definition.owner_id:
            definition.owner = request.user

        # validate before saving so an invalid config can't be persisted-live —
        # every problem is a specific, human-readable sentence (never a raw
        # traceback), so the builder can list them precisely rather than one
        # generic failure message.
        problems = validate_definition(definition)
        if problems:
            for p in problems:
                messages.error(request, p)
            return render(request, self.template_name, self._ctx(
                definition, sections=sections, filters=filters,
                page_settings=page_settings, tags=tags))
        definition.save()
        from core.reporting import registry
        if definition.enabled:
            try:
                register_definition(definition)
            except DefinitionError as e:
                messages.warning(request, f"Saved but not live: {e}")
        else:
            registry._reports.pop(definition.engine_key, None)
        messages.success(request, f"Report '{definition.title}' saved.")
        return redirect(reverse("designer_edit", args=[definition.key]))


class DesignerDuplicateView(TreasurerRequiredMixin, View):
    def post(self, request, key):
        from reports.models import ReportDefinition
        from django.utils.text import slugify
        src = get_object_or_404(ReportDefinition, key=key)
        new_key = slugify(f"{src.key}-copy")[:100]
        i = 1
        while ReportDefinition.objects.filter(key=new_key).exists():
            i += 1
            new_key = slugify(f"{src.key}-copy-{i}")[:100]
        ReportDefinition.objects.create(
            key=new_key, title=f"{src.title} (copy)", description=src.description,
            category=src.category, sections=src.sections, filters=src.filters,
            page_settings=src.page_settings, permission=src.permission,
            enabled=False, owner=request.user, tags=src.tags)
        messages.success(request, "Report duplicated (disabled until you enable it).")
        return redirect(reverse("designer_edit", args=[new_key]))


class DesignerDeleteView(TreasurerRequiredMixin, View):
    def post(self, request, key):
        from reports.models import ReportDefinition
        from core.reporting import registry
        d = get_object_or_404(ReportDefinition, key=key)
        registry._reports.pop(d.engine_key, None)
        d.delete()
        messages.success(request, "Report definition deleted.")
        return redirect(reverse("designer_list"))


# ===========================================================================
# Schedules
# ===========================================================================

class ScheduleListView(TreasurerRequiredMixin, TemplateView):
    template_name = "reports/schedule_list.html"

    def get_context_data(self, **kwargs):
        from reports.models import ReportSchedule
        from core.reporting import registry
        ctx = super().get_context_data(**kwargs)
        from core.modules import report_allowed
        ctx["schedules"] = ReportSchedule.objects.all()
        # a switched-off module's reports can't be newly scheduled
        ctx["reports"] = [r for r in registry.all() if report_allowed(r)]
        ctx["frequencies"] = ReportSchedule.Frequency.choices
        ctx["periods"] = ReportSchedule.PERIOD_CHOICES
        return ctx

    def post(self, request):
        from reports.models import ReportSchedule
        from core.modules import get as get_module, is_on, module_for_report
        module_key = module_for_report(request.POST.get("report_key") or "")
        if not is_on(module_key):
            messages.error(request, f"{get_module(module_key).label} is switched "
                                    f"off, so its reports can't be scheduled.")
            return redirect(reverse("schedule_list"))
        s = ReportSchedule.objects.create(
            name=request.POST.get("name") or "Untitled schedule",
            report_key=request.POST.get("report_key"),
            frequency=request.POST.get("frequency") or "MONTHLY",
            period_policy=request.POST.get("period_policy") or "prev_month",
            formats=[f for f in request.POST.getlist("formats")] or ["csv"],
            recipients=[r.strip() for r in
                        (request.POST.get("recipients") or "").split(",") if r.strip()],
            created_by=request.user)
        s.next_run = s.compute_next_run()
        s.save(update_fields=["next_run"])
        messages.success(request, f"Schedule '{s.name}' created.")
        return redirect(reverse("schedule_list"))


class ScheduleRunView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from reports.models import ReportSchedule
        from reports.services.scheduling import execute_schedule
        sched = get_object_or_404(ReportSchedule, pk=pk)
        run = execute_schedule(sched, user=request.user)
        if run.status == "SUCCESS":
            messages.success(request, f"Ran '{sched.name}': {run.detail}")
        else:
            messages.error(request, f"Run failed: {run.detail}")
        return redirect(reverse("schedule_list"))


class ScheduleToggleView(TreasurerRequiredMixin, View):
    def post(self, request, pk):
        from reports.models import ReportSchedule
        sched = get_object_or_404(ReportSchedule, pk=pk)
        sched.enabled = not sched.enabled
        sched.save(update_fields=["enabled"])
        return redirect(reverse("schedule_list"))


# ===========================================================================
# Snapshot history / versioning
# ===========================================================================

class StatementCopyView(ReportAccessMixin, TemplateView):
    """Render only the saved rows, even if the period has since reopened."""
    template_name = "reports/engine_report.html"

    def get_context_data(self, **kwargs):
        from django.http import Http404
        from core.reporting import registry
        from reports.models import ReportSnapshot
        from reports.services import statement_copies as copies

        snap = get_object_or_404(ReportSnapshot, pk=kwargs["pk"],
                                 finalised=True, schema_version=2)
        report = registry.get(snap.report_key)
        if not copies.permitted(self.request.user, report):
            raise Http404
        header = snap.payload.get("statement", {})
        if (header.get("key") != snap.report_key
                or snap.checksums.get("payload") != copies.fingerprint(snap.payload)):
            raise Http404("This copy could not be verified.")
        sections = [copies.replay(s) for s in snap.payload["sections"]]
        return {
            "saved_copy": snap, "preview_mode": True,
            "provisional": snap.period_end > timezone.localdate(snap.generated_at),
            "report": header, "sections": sections,
            "print_filters": header["filters"], "print_period": header["end"],
            "print_wide": any(len(s.columns) > 7 for s in sections),
            "CHURCH_NAME": header["church"], "FIELD_NAME": header["field"],
            "CURRENCY": header["currency"],
        }


class SnapshotHistoryView(ReportAccessMixin, TemplateView):
    template_name = "reports/snapshot_history.html"

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator
        from reports.services.statement_copies import visible_snapshots

        ctx = super().get_context_data(**kwargs)
        key = self.request.GET.get("report_key")
        allowed = visible_snapshots(self.request.user)
        qs = allowed.select_related("generated_by").defer("payload")
        if key:
            qs = qs.filter(report_key=key)
        page = Paginator(qs.order_by("-generated_at", "-pk"), 50).get_page(
            self.request.GET.get("page"))
        for snap in page:
            snap.can_open = snap.schema_version == 2
        ctx["snapshots"] = page
        ctx["report_key"] = key
        ctx["report_keys"] = list(allowed.order_by("report_key").values_list(
            "report_key", flat=True).distinct())
        return ctx


class SnapshotCompareView(ReportAccessMixin, TemplateView):
    """Compare two snapshots' payloads section-by-section — the versioning diff."""
    template_name = "reports/snapshot_compare.html"

    def get_context_data(self, **kwargs):
        from django.http import Http404
        from reports.services import statement_copies as copies

        ctx = super().get_context_data(**kwargs)
        allowed = copies.visible_snapshots(self.request.user)
        a = get_object_or_404(allowed, pk=kwargs["a"])
        b = get_object_or_404(allowed, pk=kwargs["b"])
        for snap in (a, b):
            if (snap.schema_version == 2
                    and snap.checksums.get("payload") != copies.fingerprint(snap.payload)):
                raise Http404("This copy could not be verified.")
        ctx["a"], ctx["b"] = a, b
        ctx["diff"] = self._diff(a, b)
        return ctx

    @staticmethod
    def _diff(a, b):
        """Section-title-keyed comparison of the two payloads' totals/rows."""
        def _index(snap):
            return {s["title"]: s for s in snap.payload.get("sections", [])}
        ia, ib = _index(a), _index(b)
        rows = []
        for title in sorted(set(ia) | set(ib)):
            sa, sb = ia.get(title), ib.get(title)
            status = ("unchanged" if sa == sb else
                      "added" if sa is None else
                      "removed" if sb is None else "changed")
            rows.append({"title": title, "status": status})
        return rows


from django.utils.decorators import method_decorator
from django.views.decorators.clickjacking import xframe_options_sameorigin


@method_decorator(xframe_options_sameorigin, name="dispatch")
class DesignerPreviewView(TreasurerRequiredMixin, View):
    """Render the report the designer is CURRENTLY building — unsaved — either
    in a new tab or (``embed=1``) in the live preview pane beside the editor.
    The builder posts its live sections/filters/page settings here, plus the
    preview period; the exact same compiler that runs a saved definition
    compiles it in memory, and the exact same engine template renders it.
    Nothing is persisted, registered or recorded. Validation problems come
    back as a plain list on the page (the same per-section sentences the save
    path produces), never a traceback.
    """

    def post(self, request, key=None):
        import json as _json
        from django.http import QueryDict
        from core.reporting import build_dependency_map
        from reports.services.designer import (DefinitionError,
                                              compile_definition,
                                              validate_definition)
        from reports.views import EngineReportView

        embed = request.POST.get("embed") == "1"

        def _problems(items, status=200):
            return render(request, "reports/designer_preview_problems.html",
                          {"problems": items, "embed": embed}, status=status)

        try:
            sections = _json.loads(request.POST.get("sections") or "[]")
            filters = _json.loads(request.POST.get("filters") or "[]")
            page_settings = _json.loads(request.POST.get("page_settings") or "{}")
        except _json.JSONDecodeError as e:
            return _problems([f"Invalid JSON: {e}"], status=400)

        definition = {
            "key": "__preview__",
            "title": request.POST.get("title") or "Untitled report (preview)",
            "description": request.POST.get("description") or "",
            "category": request.POST.get("category") or "Custom",
            "sections": sections,
            "filters": filters,
            "page_settings": page_settings if isinstance(page_settings, dict) else {},
        }
        problems = validate_definition(definition)
        if problems:
            return _problems(problems)

        # the preview period comes from the builder's period picker; the
        # engine reads the period from the query string, so put it there
        q = QueryDict(mutable=True)
        for name in ("start", "end", "period"):
            v = request.POST.get("preview_" + name)
            if v:
                q[name] = v
        request.GET = q

        try:
            report = compile_definition(definition)
            rendered = report.render(request)     # same permission/context pipeline
        except DefinitionError as e:
            return _problems([str(e)])
        helper = EngineReportView()
        helper.request = request
        context = {
            "report": report,
            "rendered": rendered,
            "sections": rendered.sections,
            "filters": rendered.filters,
            "querystring": "",
            "dep_map": build_dependency_map(rendered),
            "chart_json": helper._chart_json(rendered),
            "is_favourite": False,
            "preview_mode": True,     # template hides filters/exports/AI links
            "embed": embed,
            **helper._grouped_context(rendered),
        }
        return render(request, "reports/engine_report.html", context)
