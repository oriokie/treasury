"""Split from reports/views.py (P1-2). Behaviour identical; the
package __init__ reproduces the original module namespace."""
from django.utils import timezone
from django.views.generic import TemplateView
from core.permissions import (ReportAccessMixin, TreasurerRequiredMixin,
                              RightRequiredMixin, ReportAccessMixin)
from core.models import SiteConfig


class MetricsCatalogueView(ReportAccessMixin, TemplateView):
    """The Financial Metrics Registry catalogue — every named financial
    calculation the system recognises, its accounting definition and its
    authoritative implementation. This is the human view of the Semantic
    Reporting Layer: new reports should source figures from these metrics
    rather than re-deriving accounting logic."""
    template_name = "reports/metrics_catalogue.html"

    def get_context_data(self, **kwargs):
        from core.metrics import metrics
        ctx = super().get_context_data(**kwargs)
        ctx["by_category"] = metrics.by_category()
        ctx["count"] = len(metrics.registry)
        return ctx

class EngineReportView(ReportAccessMixin, TemplateView):
    """Generic view for any report registered on the Generic Report Engine.

    It is a thin adapter: it looks the report up by key, runs the engine's
    render pipeline (which enforces the report's own permission, resolves
    filters and builds ONE shared ReportContext), then hands the result to a
    renderer chosen from the Renderer Registry (?export=csv|xlsx|pdf|docx, or
    ?print=1). HTML is the default. New engine reports need only be registered;
    they get a URL, HTML, filters, drill-down, dependency map and every
    registered export format for free — no per-report or per-format code.
    """
    template_name = "reports/engine_report.html"

    def post(self, request, key):
        """Check a fresh rendering against the figures on the review screen."""
        from django.core.exceptions import PermissionDenied
        from django.contrib import messages
        from django.shortcuts import redirect
        from core.reporting import registry
        from reports.services import statement_copies as copies
        from reports.services.snapshots import create_snapshot

        report = registry.get(key)
        if not copies.permitted(request.user, report):
            raise PermissionDenied
        rendered = report.render(request)
        self._annotate_narrative(rendered, key)
        ctx = rendered.context
        statement = copies.capture(rendered)
        if (not ctx.end or (ctx.start and ctx.start > ctx.end)
                or request.POST.get("reviewed") != copies.fingerprint(statement)):
            messages.error(request, "The dates, filters or figures have changed. "
                           "Review the updated report before saving a copy.")
            return redirect(request.get_full_path())
        snapshot = create_snapshot(rendered, user=request.user, formats=(),
                                   reviewed_statement=statement)
        return redirect("snapshot_statement", pk=snapshot.pk)

    def get(self, request, key):
        from django.core.exceptions import PermissionDenied
        from django.http import Http404, JsonResponse
        from core.reporting import (registry, renderer_registry,
                                    PermissionDenied_, build_dependency_map)
        report = registry.get(key)
        if report is None and key.startswith("def__"):
            # a designed report not yet registered this process — compile it now
            report = self._resolve_definition(key)
        if report is None:
            raise Http404("Unknown report")
        import time as _time
        _t0 = _time.monotonic()
        # A report asked for "as reported" is rendered inside that basis, so
        # every section of it answers as at the same moment. Entering the basis
        # once here — rather than passing a flag to each aggregate — is what
        # makes a mixed statement impossible: suspense and fund balances either
        # both move or neither does.
        from reports.services import asat
        as_reported_at = self._as_reported_at(request, report)
        try:
            with asat.as_reported(as_reported_at):
                rendered = report.render(request)
                _render_ms = int((_time.monotonic() - _t0) * 1000)
                self._record_usage(request, key, _render_ms)
                self._annotate_narrative(rendered, key)
        except PermissionDenied_:
            raise PermissionDenied
        rendered.context.as_reported_at = as_reported_at

        # dependency map endpoint (documentation / debugging / impact analysis)
        if request.GET.get("deps") == "json":
            return JsonResponse(build_dependency_map(rendered).as_dict())

        from reports.services import statement_copies as copies
        church = SiteConfig.get().church_name
        export = request.GET.get("export")
        if export:
            # downloading a file is its own right ("Export reports"), so a
            # profile can let someone read reports on screen but not take them
            # away; every staff role holds it by default
            from core.rights import has_right
            if not has_right(request.user, "export_reports"):
                from django.contrib import messages
                from django.shortcuts import redirect
                messages.error(request, "Downloading reports needs the "
                                        "'Export reports' right.")
                q = request.GET.copy()
                q.pop("export", None)
                return redirect(f"{request.path}?{q.urlencode()}" if q
                                else request.path)
        # a report's own extra download (e.g. a detailed workbook)
        if export and export in getattr(report, "export_labels", {}) \
                and export in getattr(report, "exporters", {}):
            return report.exporters[export](rendered, request)
        fmt = export if export in ("csv", "xlsx", "pdf", "docx") else None
        if request.GET.get("print") == "1":
            fmt = "print"
        if fmt and fmt in getattr(report, "exporters", {}):
            return report.exporters[fmt](rendered, request)
        if fmt:
            renderer = renderer_registry.get(fmt)
            if renderer is not None:
                out = renderer.render(rendered, church=church, request=request)
                if isinstance(out, dict):        # print renderer returns ctx
                    out["querystring"] = copies.fixed_query(request, rendered)
                    out["dep_map"] = build_dependency_map(rendered)
                    out["chart_json"] = self._chart_json(rendered)
                    out.update(self._grouped_context(rendered))
                    return self.render_to_response(
                        out, template=self._template_for(report))
                return out

        ctx = rendered.context
        reviewed = None
        if (ctx.end and (not ctx.start or ctx.start <= ctx.end)
                and copies.permitted(request.user, report)):
            reviewed = copies.fingerprint(copies.capture(rendered))
        return self.render_to_response({
            "statement_review": reviewed,
            "provisional": (report.key in copies.STATEMENTS and ctx.end
                            and ctx.end > timezone.localdate()),
            "report": report,
            "rendered": rendered,
            "actions_html": self._actions_html(request, report, rendered),
            "sections": rendered.sections,
            "filters": rendered.filters,
            "querystring": copies.fixed_query(request, rendered),
            "dep_map": build_dependency_map(rendered),
            "chart_json": self._chart_json(rendered),
            "is_favourite": self._is_favourite(request, key),
            **self._grouped_context(rendered),
        }, template=self._template_for(report))

    @staticmethod
    def _actions_html(request, report, rendered):
        """The report's actions panel (forms and links for work done from the
        report), or "" when it has none."""
        tpl = getattr(report, "actions_template", "")
        if not tpl:
            return ""
        from django.template.loader import render_to_string
        extra = report.actions(request, rendered) if report.actions else {}
        return render_to_string(tpl, {"report": report, "rendered": rendered,
                                      "filters": rendered.filters,
                                      **(extra or {})}, request=request)

    def render_to_response(self, context, template=None, **kwargs):
        if template:
            self.template_name = template
        return super().render_to_response(context, **kwargs)

    @staticmethod
    def _template_for(report):
        """A report may declare its own presentation template; otherwise the
        generic engine template is used. Section data is identical either way."""
        return getattr(report, "html_template", None) or \
            "reports/engine_report.html"

    @staticmethod
    def _grouped_context(rendered):
        """Group the rendered sections by their ``LayoutMeta.group`` in layout
        order, so a purpose-built template (e.g. the board pack) can render
        grouped, navigable sections. The generic template ignores this and reads
        the flat ``sections`` list, so this is additive and backward-compatible.
        """
        from core.reporting.layout import LayoutMeta
        groups = []
        index = {}
        for s in rendered.sections:
            layout_raw = s.extra.get("layout")
            layout = LayoutMeta.from_dict(layout_raw) if layout_raw else LayoutMeta()
            name = layout.group or "Report"
            if name not in index:
                index[name] = {"name": name, "sections": [], "order": layout.order}
                groups.append(index[name])
            index[name]["sections"].append(s)
            index[name]["order"] = min(index[name]["order"], layout.order)
        groups.sort(key=lambda g: g["order"])
        # a stable anchor id per group for the table of contents
        import re as _re
        break_groups = set()
        for g in groups:
            g["anchor"] = "grp-" + _re.sub(r"[^a-z0-9]+", "-", g["name"].lower()).strip("-")
        # groups whose first section requests a page break -> break before the group
        for s in rendered.sections:
            layout_raw = s.extra.get("layout")
            if not layout_raw:
                continue
            layout = LayoutMeta.from_dict(layout_raw)
            if layout.page_break_before and layout.group:
                break_groups.add(layout.group)
        # drop a break on the very first group (nothing to break from)
        if groups:
            break_groups.discard(groups[0]["name"])

        out = {"section_groups": groups, "break_groups": break_groups}
        # what the printed page states about itself: the filters set, the
        # period in words, and whether a wide table wants landscape paper
        from core.reporting.renderers import filter_labels, period_label
        widest = max((len(s.columns) for s in rendered.sections
                      if s.kind == "table" and s.columns), default=0)
        out.update({"print_filters": filter_labels(rendered),
                    "print_period": period_label(rendered),
                    "print_wide": EngineReportView._print_wide(rendered.report, widest)})
        if getattr(rendered.report, "html_template", None):
            out.update(EngineReportView._cover_health(rendered))
        return out

    @staticmethod
    def _print_wide(report, widest_table):
        """Landscape paper: when the report asks for it, or (left on auto)
        when a table is wider than portrait comfortably holds."""
        orientation = getattr(report, "print_orientation", "") or ""
        if orientation == "landscape":
            return True
        if orientation == "portrait":
            return False
        return widest_table > 7

    @staticmethod
    def _as_reported_at(request, report):
        """The moment to report as at, or None for the ordinary restated basis.

        Only reports that declare the ``as_reported`` filter offer it, so the
        query parameter cannot quietly change the basis of a report that was
        never designed for it.
        """
        if not any(getattr(f, "name", "") == "as_reported"
                   for f in (getattr(report, "filters", None) or [])):
            return None
        raw = request.GET.get("as_reported", "")
        if str(raw).lower() not in ("1", "true", "on", "yes"):
            return None
        from core.utils import parse_period
        return parse_period(request)[1]

    @staticmethod
    def _annotate_narrative(rendered, key):
        """Give every section its explanation — generated from the section's own
        figures, or the treasurer's stored wording where they have edited it.
        Purely additive: a report that ignores the annotation renders exactly as
        it did before, and a failure here never costs the reader the report."""
        try:
            from reports.services import narratives
            narratives.annotate(rendered, key)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _cover_health(rendered):
        """Compute the health-score band shown on the board-pack cover, reusing
        the shared ReportContext (so its metrics are already memoized). Purely
        presentational; never blocks a render if intelligence is unavailable."""
        try:
            from core.intelligence import compute_health_score
            hs = compute_health_score(rendered.context)
            tone = "good" if hs.overall >= 75 else ("warn" if hs.overall >= 55
                                                    else "bad")
            return {"health_overall": hs.overall, "health_band": hs.band,
                    "health_tone": tone}
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _resolve_definition(key):
        """Compile and register a designed report on demand (lazy) so its URL
        works without a startup DB query."""
        try:
            from reports.models import ReportDefinition
            from reports.services.designer import register_definition, DefinitionError
            d = ReportDefinition.objects.filter(
                key=key[len("def__"):], enabled=True).first()
            if d is None:
                return None
            return register_definition(d)
        except (DefinitionError, Exception):  # noqa: BLE001
            return None

    @staticmethod
    def _is_favourite(request, key):
        try:
            from reports.models import ReportFavourite
            return ReportFavourite.objects.filter(
                report_key=key, user=request.user).exists()
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _record_usage(request, key, render_ms):
        try:
            from reports.models import ReportUsage
            ReportUsage.objects.create(
                report_key=key,
                user=request.user if request.user.is_authenticated else None,
                render_ms=render_ms,
                export_format=request.GET.get("export", ""))
        except Exception:  # noqa: BLE001 — usage tracking must never break a report
            pass

    @staticmethod
    def _chart_json(rendered):
        """Collect chart sections into a {section_key: chartjs_config} JSON blob
        the template feeds to Chart.js — components stay render-agnostic; the
        view marshals their specs for the HTML medium."""
        from core.utils import safe_json
        charts = {}
        for s in rendered.sections:
            if s.kind == "chart" and s.extra.get("chart"):
                charts[s.key] = s.extra["chart"]
        return safe_json(charts) if charts else ""

class ComponentCatalogueView(ReportAccessMixin, TemplateView):
    """The report component library catalogue — every reusable component the
    Generic Report Engine offers, grouped by category, plus the registered
    engine reports and the available render formats. The human view of the
    component-based reporting architecture: new reports are composed from these
    components, all fed by the Semantic Reporting Layer."""
    template_name = "reports/component_catalogue.html"

    def get_context_data(self, **kwargs):
        from core.reporting import (component_registry, registry,
                                    renderer_registry)
        ctx = super().get_context_data(**kwargs)
        ctx["by_category"] = component_registry.by_category()
        from core.metrics import metrics
        from core.modules import report_allowed

        entries = {item["key"]: item for items in ctx["by_category"].values()
                   for item in items}
        ctx["component_count"] = len(entries)
        ctx["reports"] = [r for r in registry.visible_to(self.request.user)
                          if report_allowed(r)]
        # Use the registry metadata without running any financial queries.
        # Only link to examples and sections the current reader can open.
        for report in ctx["reports"]:
            for section in report.sections:
                entry = entries.get(section.key)
                if entry is None or not section.visible_to(self.request.user):
                    continue
                entry.setdefault("examples", {})[report.key] = report.title
                for name in getattr(section, "declared_metrics", ()):
                    metric = metrics.get(name)
                    if metric:
                        entry.setdefault("measures", {})[name] = metric.label
        ctx["formats"] = [(r.fmt, r.label) for r in renderer_registry.all()]
        return ctx
