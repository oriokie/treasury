"""Tests for the Report Builder: data-driven designer components, starter
layouts, page settings, the live preview pane and the designed-reports list.

What must hold:

1. ``metric_cards``, ``data_table`` and ``data_chart`` are designer-safe,
   validated up front (one sentence per problem, never an exception) and
   render through the engine like any other component: KPI cards with
   comparisons and calculations, tables with chosen columns/conditions/
   grouping/sorting/top-N/totals, charts of every type with "All others".
2. A condition value of ``@name`` follows a report filter, and is ignored
   when the reader leaves that filter blank.
3. Two instances of one builder component in a report get their own section
   keys, so two charts both draw.
4. Every starter layout validates, saves, and renders.
5. Page settings (opening period, printed orientation) and tags persist and
   take effect; unknown values are refused.
6. The live preview accepts a period, honours ``embed`` and may be framed by
   the designer page (same origin) only.
7. Every measure and dataset the designer offers resolves against a real
   ledger without error, so nothing on the palette can break a report.
"""
import datetime as dt
import json
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.reporting import builder, registry
from core.reporting.components import component_registry
from core.reporting.context import ReportContext
from core.roles import TREASURER
from departments.models import Department


def _staff(username, role=TREASURER):
    u = User.objects.create_user(username, password="x")
    u.groups.add(Group.objects.get_or_create(name=role)[0])
    return u


def _build(sections, filters=None, page_settings=None):
    from reports.services.designer import compile_definition
    return compile_definition({"key": "t", "title": "T", "sections": sections,
                               "filters": filters or [],
                               "page_settings": page_settings or {}})


def _render(report, filters=None, start=dt.date(2026, 1, 1), end=dt.date(2026, 12, 31)):
    ctx = ReportContext.for_period(start, end)
    return [s.build(ctx, filters or {}) for s in report.sections]


class _Funds(TestCase):
    def setUp(self):
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.building = Department.objects.create(name="Building", fund_type="LOCAL",
                                                  opening_balance=Decimal("5000"))
        self.youth = Department.objects.create(name="Youth", fund_type="LOCAL",
                                               opening_balance=Decimal("-200"))


class RegistrationTests(TestCase):
    def test_builder_components_are_designer_safe_with_validators(self):
        for key in ("metric_cards", "data_table", "data_chart"):
            self.assertTrue(component_registry.has(key), key)
            self.assertTrue(component_registry.is_designer_safe(key), key)
            meta = component_registry._meta[key]
            self.assertTrue(callable(meta["validate_params"]))
            self.assertTrue(meta["unique_key"])

    def test_palette_json_carries_no_callables(self):
        palette = component_registry.by_category(designer_safe_only=True)
        json.dumps(palette)       # would raise on a function
        self.assertIn("Build your own", palette)

    def test_create_accepts_a_key_kwarg(self):
        comp = component_registry.create("data_table", key="x_1", dataset="funds")
        self.assertEqual(comp.key, "x_1")


class ValidationTests(TestCase):
    def _problems(self, sections, **kw):
        from reports.services.designer import validate_definition
        return validate_definition({"sections": sections, **kw})

    def test_valid_builder_sections_pass(self):
        self.assertEqual(self._problems([
            {"component": "metric_cards", "params": {"cards": [
                {"measure": "total_income", "compare": "prior"},
                {"measure": "tithe", "op": "pct", "measure_b": "total_income"}]}},
            {"component": "data_table", "params": {
                "dataset": "funds", "columns": ["fund", "closing"],
                "conditions": [{"column": "fund_type", "op": "eq", "value": "@t"}],
                "group_by": "fund_type", "aggregate": "sum", "sort_by": "closing",
                "sort_dir": "asc", "limit": 5}},
            {"component": "data_chart", "params": {
                "dataset": "monthly", "chart_type": "area",
                "label_column": "month", "value_columns": ["collections", "net"]}},
        ]), [])

    def test_each_problem_is_a_sentence_never_an_exception(self):
        problems = self._problems([
            {"component": "metric_cards", "params": {"cards": [
                {"measure": "nope"}, {"measure": "tithe", "op": "pct"}, "junk"]}},
            {"component": "metric_cards", "params": {}},
            {"component": "data_table", "params": {"dataset": "nope"}},
            {"component": "data_table", "params": {}},
            {"component": "data_chart", "params": {
                "dataset": "funds", "value_columns": ["fund", "zz"], "chart_type": "radar",
                "group_by": "closing", "limit": "lots", "sort_dir": "up",
                "conditions": [{"column": "x", "op": "like"}, 3], "columns": "fund"}},
        ])
        text = " | ".join(problems)
        for needle in ("unknown figure 'nope'", "choose the second figure",
                       "card 3 must be an object", "add at least one figure",
                       "unknown data source 'nope'", "choose the data to show",
                       "'columns' must be a list"):
            self.assertIn(needle, text)
        problems = self._problems([{"component": "data_chart", "params": {
            "dataset": "funds", "value_columns": ["fund", "zz"], "chart_type": "radar",
            "group_by": "closing", "limit": "lots", "sort_dir": "up",
            "conditions": [{"column": "x", "op": "like"}, 3]}}])
        text = " | ".join(problems)
        for needle in ("is text and can't be charted", "'zz' isn't part of",
                       "unknown chart type 'radar'", "group by a text column",
                       "row limit must be a whole number", "sort direction",
                       "condition 1: choose a column", "unknown comparison 'like'",
                       "condition 2 must be an object"):
            self.assertIn(needle, text)

    def test_unknown_page_settings_refused(self):
        problems = self._problems([{"component": "heading", "params": {"text": "x"}}],
                                  page_settings={"default_period": "decade",
                                                 "orientation": "sideways"})
        self.assertEqual(len(problems), 2)


class RenderingTests(_Funds):
    def test_metric_cards_values_calc_and_compare(self):
        r = _build([{"component": "metric_cards", "params": {"cards": [
            {"measure": "fund_closing_total", "label": "Balances"},
            {"measure": "fund_closing_total", "op": "sub", "measure_b": "fund_opening_total"},
            {"measure": "tithe", "op": "pct", "measure_b": "total_income"},   # 0 / 0
            {"measure": "active_member_count"},
            {"measure": "total_income", "compare": "last_year"},
        ]}}])
        kpi = _render(r)[0]
        self.assertEqual(kpi.kind, "kpi")
        cells = [row.cells for row in kpi.rows]
        self.assertEqual(cells[0]["label"], "Balances")
        self.assertEqual(cells[0]["value"], Decimal("4800"))
        self.assertIn("minus", cells[1]["label"])
        self.assertEqual(cells[1]["value"], Decimal("0"))
        self.assertEqual(cells[2]["display"], "—")          # divide by zero -> dash
        self.assertEqual(cells[3]["display"], "0")          # a count, not money
        self.assertIn("last year", cells[4]["sub"])

    def test_table_columns_conditions_sort_total_and_limit(self):
        r = _build([{"component": "data_table", "params": {
            "dataset": "funds", "columns": ["closing", "fund"],
            "conditions": [{"column": "fund_type", "op": "eq", "value": "local"}],
            "sort_by": "closing", "sort_dir": "asc", "limit": 1}}])
        t = _render(r)[0]
        self.assertEqual([c.key for c in t.columns], ["closing", "fund"])
        self.assertEqual([row.cells["fund"] for row in t.rows], ["Youth"])
        self.assertEqual(t.total.cells["fund"], "Total")
        self.assertIn("top 1 of 2", t.note)

    def test_table_group_by_sums_numbers(self):
        r = _build([{"component": "data_table", "params": {
            "dataset": "funds", "group_by": "fund_type", "sort_by": "fund_type",
            "sort_dir": "asc", "show_total": False}}])
        t = _render(r)[0]
        self.assertEqual([row.cells["fund_type"] for row in t.rows], ["Local", "Trust"])
        self.assertEqual(t.rows[0].cells["opening"], Decimal("4800"))
        self.assertNotIn("fund", [c.key for c in t.columns])
        self.assertIsNone(t.total)

    def test_filter_bound_condition(self):
        sec = {"component": "data_table", "params": {
            "dataset": "funds", "columns": ["fund"],
            "conditions": [{"column": "fund_type", "op": "eq", "value": "@kind"}]}}
        r = _build([sec], filters=[{"name": "kind", "label": "Kind", "kind": "choice",
                                    "choices": [["Trust", "Trust"], ["Local", "Local"]]}])
        trust = _render(r, {"kind": "Trust"})[0]
        self.assertEqual([x.cells["fund"] for x in trust.rows], ["Tithe"])
        every = _render(r, {"kind": ""})[0]
        self.assertEqual(len(every.rows), 3)

    def test_every_chart_type_renders_with_other_slice(self):
        for ctype in builder.CHART_TYPES:
            r = _build([{"component": "data_chart", "params": {
                "dataset": "funds", "chart_type": ctype, "label_column": "fund",
                "value_columns": ["opening", "closing"], "limit": 2}}])
            c = _render(r)[0]
            self.assertEqual(c.kind, "chart", ctype)
            cfg = c.extra["chart"]
            self.assertEqual(cfg["data"]["labels"][-1], "All others", ctype)
            self.assertEqual(len(cfg["data"]["labels"]), 3)
            n_series = 1 if ctype in ("pie", "doughnut") else 2
            self.assertEqual(len(cfg["data"]["datasets"]), n_series, ctype)
            if ctype == "hbar":
                self.assertEqual(cfg["options"]["indexAxis"], "y")

    def test_two_charts_get_distinct_keys(self):
        r = _build([
            {"component": "data_chart", "params": {"dataset": "funds"}},
            {"component": "heading", "params": {"text": "x"}},
            {"component": "data_chart", "params": {"dataset": "funds"}},
        ])
        keys = [s.key for s in r.sections]
        self.assertEqual(keys[0], "data_chart_1")
        self.assertEqual(keys[2], "data_chart_3")

    def test_every_measure_and_dataset_resolves(self):
        ctx = ReportContext.for_period(dt.date(2026, 1, 1), dt.date(2026, 12, 31))
        for key in builder.MEASURES:
            v = builder.measure_value(ctx, key)
            self.assertTrue(v is None or isinstance(v, Decimal), key)
        for key, ds in builder.DATASETS.items():
            rows = ds["fn"](ctx, {})
            cols = {c["key"] for c in ds["columns"]}
            for row in rows:
                self.assertEqual(set(row) - cols, set(), key)
            self.assertIn(ds["default_value"], cols, key)


class StarterTemplateTests(_Funds):
    def test_every_template_validates_and_renders(self):
        from reports.services.designer import validate_definition
        from reports.services.designer_templates import TEMPLATES
        for t in TEMPLATES:
            if not t["sections"]:
                continue
            d = {"key": t["key"], "title": t["label"], "sections": t["sections"],
                 "filters": t["filters"], "page_settings": t.get("page_settings", {})}
            self.assertEqual(validate_definition(d), [], t["key"])
            _render(_build(t["sections"], t["filters"], t.get("page_settings")))

    def test_new_page_opens_a_template(self):
        self.client.force_login(_staff("tpl_tr"))
        r = self.client.get(reverse("designer_new") + "?template=board_snapshot")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Board snapshot")
        self.assertContains(r, "metric_cards")
        r = self.client.get(reverse("designer_new") + "?template=nope")
        self.assertEqual(r.status_code, 200)


class SaveAndPreviewTests(_Funds):
    def setUp(self):
        super().setUp()
        self.client.force_login(_staff("rb_tr"))

    def _post(self, **extra):
        data = {"title": "Builder Report", "key": "builder_report", "category": "Board",
                "permission": "reports", "enabled": "on", "tags": "board, monthly ,",
                "sections": json.dumps([
                    {"component": "metric_cards", "params": {"cards": [{"measure": "tithe"}]}},
                    {"component": "data_chart", "params": {"dataset": "funds"}}]),
                "filters": "[]",
                "page_settings": json.dumps({"default_period": "last_year",
                                             "orientation": "landscape"})}
        data.update(extra)
        return self.client.post(reverse("designer_new"), data)

    def test_save_persists_settings_and_tags_and_they_take_effect(self):
        r = self._post()
        self.assertEqual(r.status_code, 302)
        from reports.models import ReportDefinition
        d = ReportDefinition.objects.get(key="builder_report")
        self.assertEqual(d.tags, ["board", "monthly"])
        self.assertEqual(d.page_settings["orientation"], "landscape")
        report = registry.get(d.engine_key)
        self.assertEqual(report.print_orientation, "landscape")
        live = self.client.get(reverse("engine_report", args=[d.engine_key]))
        self.assertEqual(live.status_code, 200)
        y = dt.date.today().year - 1
        self.assertContains(live, f"01 Jan {y}")
        self.assertContains(live, "size:A4 landscape")
        self.assertContains(live, 'id="chart_data_chart_2"')

    def test_designed_report_exports(self):
        self._post()
        url = reverse("engine_report", args=["def__builder_report"])
        for fmt in ("csv", "xlsx", "pdf", "docx"):
            r = self.client.get(url + f"?start=2026-01-01&end=2026-12-31&export={fmt}")
            self.assertEqual(r.status_code, 200, fmt)

    def test_chart_figures_reach_csv_and_percent_cells_stay_visible(self):
        self.client.post(reverse("designer_new"), {
            "title": "Mixed", "key": "mixed", "enabled": "on", "filters": "[]",
            "sections": json.dumps([
                {"component": "data_chart", "title": "Balances chart",
                 "params": {"dataset": "funds", "label_column": "fund",
                            "value_columns": ["opening"]}},
                {"component": "data_table", "params": {"dataset": "income_channels"}}])})
        url = reverse("engine_report", args=["def__mixed"]) + "?start=2026-01-01&end=2026-12-31"
        csv = self.client.get(url + "&export=csv").content.decode()
        self.assertIn("Balances chart", csv)
        self.assertIn("Building", csv)
        self.assertIn("5000", csv.replace(",", ""))
        # a count column is a display string, not money with ".00"
        t = _render(_build([{"component": "data_table", "params": {
            "dataset": "budget"}}]))[0]
        self.assertFalse(next(c for c in t.columns if c.key == "pct").numeric)
        page = self.client.get(url).content.decode()
        self.assertIn('id="chart_data_chart_1"', page)

    def test_duplicate_key_is_refused_not_a_500(self):
        self._post()
        r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("already exists" in str(m) for m in r.context["messages"]))

    def test_saving_not_live_unregisters(self):
        self._post()
        self.assertIsNotNone(registry.get("def__builder_report"))
        self.client.post(reverse("designer_edit", args=["builder_report"]), {
            "title": "Builder Report", "sections": json.dumps([
                {"component": "heading", "params": {"text": "x"}}]), "filters": "[]"})
        self.assertIsNone(registry.get("def__builder_report"))

    def test_preview_embed_period_and_framing(self):
        r = self.client.post(reverse("designer_preview"), {
            "title": "P", "embed": "1", "preview_start": "2025-02-01",
            "preview_end": "2025-02-28",
            "sections": json.dumps([{"component": "data_table",
                                     "params": {"dataset": "funds"}}]),
            "filters": "[]", "page_settings": "{}"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("X-Frame-Options"), "SAMEORIGIN")
        h = r.content.decode()
        self.assertIn("01 Feb 2025", h)
        self.assertIn("display:none!important", h)      # app chrome hidden
        self.assertIn("Building", h)

    def test_preview_problems_page_in_embed(self):
        r = self.client.post(reverse("designer_preview"), {
            "embed": "1", "sections": json.dumps([{"component": "data_table"}]),
            "filters": "[]"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "can't be previewed yet")
        self.assertContains(r, "choose the data to show")

    def test_list_page_shows_cards_and_templates(self):
        self._post()
        r = self.client.get(reverse("designer_list"))
        self.assertContains(r, "Builder Report")
        self.assertContains(r, "#board")
        self.assertContains(r, "?template=monthly_summary")
