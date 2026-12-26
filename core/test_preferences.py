"""Per-user Appearance & Preferences: model, persistence, live updates, apply,
reset, landing redirect, dashboard widgets, pagination."""
import json
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from core.models import UserPreference


class PreferenceModelTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("pm", password="x")

    def test_get_for_creates_with_defaults(self):
        pref = UserPreference.get_for(self.u)
        self.assertEqual(pref.theme, "LIGHT")
        self.assertEqual(pref.accent, "forest")
        self.assertTrue(pref.dashboard_widgets)   # seeded
        self.assertEqual(pref.rows_per_page, 25)

    def test_accent_hex(self):
        pref = UserPreference.get_for(self.u)
        self.assertEqual(pref.accent_hex, "#1f5f4f")
        pref.accent = "plum"
        self.assertEqual(pref.accent_hex, "#6b3b6e")
        pref.accent = "custom"; pref.accent_custom = "#123456"
        self.assertEqual(pref.accent_hex, "#123456")

    def test_merged_widgets_reconciles(self):
        pref = UserPreference.get_for(self.u)
        # an obsolete key is dropped; a missing default is appended
        pref.dashboard_widgets = [{"key": "ghost", "visible": True},
                                  {"key": "kpis", "visible": False}]
        pref.save()
        keys = [w["key"] for w in pref.merged_widgets()]
        self.assertNotIn("ghost", keys)
        self.assertIn("kpis", keys)
        self.assertIn("trend", keys)
        vis = dict((w["key"], w["visible"]) for w in pref.merged_widgets())
        self.assertFalse(vis["kpis"])

    def test_reset_to_defaults(self):
        pref = UserPreference.get_for(self.u)
        pref.theme = "DARK"; pref.accent = "rust"; pref.high_contrast = True
        pref.rows_per_page = 100; pref.save()
        pref.reset_to_defaults()
        self.assertEqual(pref.theme, "LIGHT")
        self.assertEqual(pref.accent, "forest")
        self.assertFalse(pref.high_contrast)
        self.assertEqual(pref.rows_per_page, 25)


class PreferenceViewTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("pv", password="x", is_superuser=True)
        self.u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.c = Client(); self.c.force_login(self.u)

    def test_page_renders(self):
        b = self.c.get("/preferences/").content.decode()
        self.assertIn("Appearance &amp; Preferences", b)
        self.assertIn("preferences.js", b)
        self.assertIn("accent-picker", b)

    def test_live_update_persists_and_validates(self):
        r = self.c.post("/preferences/update/", {"key": "theme", "value": "DARK"})
        self.assertTrue(r.json()["ok"])
        self.assertEqual(UserPreference.get_for(self.u).theme, "DARK")
        # bool coercion
        self.c.post("/preferences/update/", {"key": "high_contrast", "value": "1"})
        self.assertTrue(UserPreference.get_for(self.u).high_contrast)
        # int clamping
        self.c.post("/preferences/update/", {"key": "rows_per_page", "value": "9999"})
        self.assertEqual(UserPreference.get_for(self.u).rows_per_page, 200)
        # unknown key rejected
        self.assertEqual(self.c.post("/preferences/update/",
                         {"key": "evil", "value": "x"}).status_code, 400)

    def test_negatives_toggle_saves(self):
        """The accounting-parentheses toggle 400'd with "unknown key": it was
        the one control on the page whose key was never added to
        PreferenceUpdateView.ALLOWED, so every click failed."""
        r = self.c.post("/preferences/update/",
                        {"key": "negatives", "value": "PARENS"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(UserPreference.get_for(self.u).negatives, "PARENS")
        self.c.post("/preferences/update/", {"key": "negatives", "value": "MINUS"})
        self.assertEqual(UserPreference.get_for(self.u).negatives, "MINUS")

    def test_every_control_on_the_page_is_saveable(self):
        """The general form of the bug above. The page and the endpoint keep
        two separate lists of preference keys, and nothing tied them together —
        adding a control while forgetting the whitelist yields a control that
        looks fine and silently 400s on click. Assert the endpoint accepts
        every key the template actually posts."""
        import re
        from pathlib import Path
        from django.conf import settings
        from core.views import PreferenceUpdateView

        tpl = Path(settings.BASE_DIR, "templates", "preferences.html").read_text()
        # `data-pref="..."` on segmented controls/selects, `key="..."` on the
        # pref_toggle include — the two ways this page declares a control.
        sent = set(re.findall(r'data-pref="([a-z_]+)"', tpl))
        sent |= set(re.findall(r'\bkey="([a-z_]+)"', tpl))
        sent.discard("dashboard_widgets")      # handled on its own branch
        self.assertTrue(sent, "found no preference controls — check the regexes")
        missing = sorted(sent - PreferenceUpdateView.ALLOWED)
        self.assertEqual(missing, [],
                         f"these controls post keys the endpoint rejects: {missing}")

    def test_widget_order_persists(self):
        data = [{"key": "funds", "visible": True}, {"key": "kpis", "visible": False}]
        r = self.c.post("/preferences/update/",
                        {"key": "dashboard_widgets", "value": json.dumps(data)})
        self.assertTrue(r.json()["ok"])
        pref = UserPreference.get_for(self.u)
        self.assertEqual(pref.dashboard_widgets[0]["key"], "funds")
        self.assertFalse(pref.dashboard_widgets[1]["visible"])

    def test_html_reflects_prefs(self):
        pref = UserPreference.get_for(self.u)
        pref.theme = "DARK"; pref.accent = "blue"; pref.high_contrast = True
        pref.layout_width = "FULL"; pref.save()
        b = self.c.get("/").content.decode()
        self.assertIn('data-theme="dark"', b)
        self.assertIn('data-accent="blue"', b)
        self.assertIn('data-contrast="high"', b)
        self.assertIn('data-width="full"', b)

    def test_reset_button(self):
        pref = UserPreference.get_for(self.u); pref.theme = "DARK"; pref.save()
        self.c.post("/preferences/", {"reset": "1"})
        self.assertEqual(UserPreference.get_for(self.u).theme, "LIGHT")

    def test_landing_redirect(self):
        pref = UserPreference.get_for(self.u)
        pref.landing_page = "expense_list"; pref.save()
        r = self.c.get("/after-login/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("expense", r.url)

    def test_dashboard_widget_hide_and_order(self):
        pref = UserPreference.get_for(self.u)
        # Put funds first (always rendered); hide kpis. Avoid "trend" — that
        # block is gated on has_trend and may be absent with empty books.
        pref.dashboard_widgets = [
            {"key": "funds", "visible": True}, {"key": "kpis", "visible": False},
            {"key": "attention", "visible": True}, {"key": "sabbath", "visible": True},
            {"key": "charts", "visible": True}, {"key": "trend", "visible": True}]
        pref.save()
        b = self.c.get("/").content.decode()
        self.assertNotIn('data-w="kpis"', b)               # hidden
        self.assertIn('data-w="funds" style="order:0"', b)  # reordered first

    def test_toasts_config_exposed(self):
        b = self.c.get("/").content.decode()
        self.assertIn("window.__prefs", b)
        self.assertIn("toast-host", b)


class PaginationPrefTests(TestCase):
    def test_rows_per_page_applied(self):
        from django.test import RequestFactory
        from giving.views import TransactionListView
        u = User.objects.create_user("pp", password="x", is_superuser=True)
        pref = UserPreference.get_for(u); pref.rows_per_page = 15; pref.save()
        req = RequestFactory().get("/transactions/"); req.user = u
        v = TransactionListView(); v.request = req
        self.assertEqual(v.get_paginate_by(None), 15)


class PersonalSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("appearance", is_superuser=True)
        self.user.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.client.force_login(self.user)
        self.pref = UserPreference.get_for(self.user)

    def update(self, key, value):
        response = self.client.post("/preferences/update/", {"key": key, "value": value})
        self.pref.refresh_from_db()
        return response

    def test_every_model_choice_saves_and_can_be_reloaded(self):
        from core.views import PreferenceUpdateView
        from core.forms import UserPreferenceForm
        form = UserPreferenceForm(instance=self.pref)
        self.assertSetEqual(set(form.fields), PreferenceUpdateView.ALLOWED)
        for key, field in form.fields.items():
            for value, _ in getattr(field, "choices", []):
                if value in ("", "custom"):
                    continue
                with self.subTest(key=key, value=value):
                    response = self.update(key, value)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["values"], {key: value})
                    self.assertEqual(getattr(self.pref, key), value)

    def test_rejects_unrecognised_or_malformed_choices(self):
        for key, raw in (("theme", "other"), ("accent", "pink"), ("accent", "custom"),
                         ("sidebar_style", "auto"), ("landing_page", "account_settings"),
                         ("high_contrast", "maybe"), ("rows_per_page", "1.2"),
                         ("look", "none"), ("toast_duration", "")):
            with self.subTest(key=key):
                self.assertEqual(self.update(key, raw).status_code, 400)
        self.assertEqual(self.pref.accent, "forest")
        self.assertEqual(self.pref.theme, "LIGHT")
        self.assertEqual(self.pref.landing_page, "dashboard")

    def test_custom_colour_is_saved_together_and_pale_fill_adjusted(self):
        response = self.update("accent_custom", "#ffffFE")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pref.accent, "custom")
        self.assertEqual(self.pref.accent_hex, "#ffffFE")
        self.assertNotEqual(self.pref.accent_fill, "#fffffe")
        self.assertContains(self.client.get("/"), f'--pref-accent:{self.pref.accent_fill}')
        self.assertEqual(response.json()["fill"], self.pref.accent_fill)
        for value in ("#bad", "ff00ff", "#1234567", "#abxxab", ""):
            self.assertEqual(self.update("accent_custom", value).status_code, 400)
            self.assertEqual(self.pref.accent_hex, "#ffffFE")

    def test_existing_invalid_colour_renders_safe_default(self):
        self.pref.accent, self.pref.accent_custom = "custom", "invalid"
        self.pref.save()
        self.assertEqual(self.pref.accent_hex, UserPreference.ACCENT_PRESETS["forest"])
        self.assertContains(self.client.get("/preferences/"), 'value="#1f5f4f"')

    def test_looks_only_update_six_fields_of_current_user(self):
        from core.appearance import LOOKS
        other = UserPreference.get_for(User.objects.create_user("another"))
        self.pref.high_contrast = True
        self.pref.negatives = "PARENS"
        self.pref.font_size = "LARGE"
        self.pref.save()
        for key, choices in LOOKS.items():
            values = self.update("look", key).json()["values"]
            self.assertEqual(values, choices)
            self.assertEqual(len(values), 6)
            self.assertTrue(all(getattr(self.pref, k) == v for k, v in choices.items()))
            self.assertTrue(self.pref.high_contrast)
            self.assertEqual(self.pref.negatives, "PARENS")
            self.assertEqual(self.pref.font_size, "LARGE")
        other.refresh_from_db()
        self.assertEqual(other.theme, "LIGHT")
        self.assertEqual(other.accent, "forest")

    def test_reset_covers_typography_tables_and_sidebar_but_keeps_favourites(self):
        self.pref.favourite_pages = [{"path": "/reports/", "title": "Reports"}]
        self.pref.table_state = {"accounts": {"sort": "desc"}}
        self.pref.save()
        for k, value in (("look", "mulberry"), ("heading_font", "SANS"),
                         ("negatives", "PARENS"), ("figure_font", "BODY"),
                         ("table_grid", "GRID"), ("table_stripes", "false"),
                         ("sticky_headers", "false")):
            self.assertEqual(self.update(k, value).status_code, 200)
        self.client.post("/preferences/", {"reset": "1"})
        self.pref.refresh_from_db()
        for name in ("sidebar_style", "font_family", "heading_font", "negatives",
                     "figure_font", "table_grid", "table_stripes", "sticky_headers", "table_state"):
            self.assertEqual(getattr(self.pref, name), self.pref._meta.get_field(name).get_default())
        self.assertEqual(self.pref.favourite_pages[0]["path"], "/reports/")

    def test_widget_rows_reject_duplicates_and_invalid_visibility(self):
        before = self.pref.dashboard_widgets
        for raw in ([], [{"key": "absent"}], [{"key": "kpis", "visible": "false"}],
                    [{"key": "funds"}, {"key": "funds"}], [{"key": []}]):
            self.assertEqual(self.update("dashboard_widgets", json.dumps(raw)).status_code, 400)
            self.assertEqual(self.pref.dashboard_widgets, before)

    def test_form_fallback_saves_and_explains_invalid_values(self):
        page = self.client.get("/preferences/")
        fields = page.context["form"].fields
        for key in fields:
            self.assertContains(page, f'name="{key}"')
        data = {k: getattr(self.pref, k) for k in fields}
        data.update(theme="DARK", accent="custom", accent_custom="#001172",
                    high_contrast=True, rows_per_page=5)
        response = self.client.post("/preferences/", data)
        self.assertRedirects(response, "/preferences/")
        self.pref.refresh_from_db()
        self.assertEqual(self.pref.theme, "DARK")
        self.assertEqual(self.pref.rows_per_page, 5)
        self.assertEqual(self.pref.accent_hex, "#001172")
        response = self.client.post("/preferences/", dict(data, accent_custom="bad", theme="LIGHT"))
        self.assertContains(response, "Use a six-digit hex colour")
        self.pref.refresh_from_db()
        self.assertEqual(self.pref.theme, "DARK")
