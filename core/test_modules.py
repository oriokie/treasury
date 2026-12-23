"""Settings -> Modules (SaaS plan, phase 1): switching a module off hides its
pages, menu entries, rights and reports, read-only refuses changes, and the
default (everything on) changes nothing for an existing install."""
from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core import modules, roles
from core.models import SiteConfig
from core.rights import has_right, user_rights


def _user(name, *groups, su=False):
    u = User.objects.create_user(name, password="x", is_superuser=su)
    for g in groups:
        u.groups.add(Group.objects.get_or_create(name=g)[0])
    c = Client()
    c.force_login(u)
    return u, c


def _set(**states):
    cfg = SiteConfig.get()
    cfg.module_states = states
    cfg.save()


# One page per optional module that a treasurer can open with no data.
SAMPLE_PAGE = {
    "budget": "budget",
    "leaders": "fund_leader_list",
    "pledges": "pledge_dashboard",
    "loans": "loan_dashboard",
    "payables": "vendor_list",
    "assets": "asset_list",
    "benevolent": "benevolent_dashboard",
    "designer": "designer_list",
    "assistant": "assistant",
}


class DefaultIsUnchangedTests(TestCase):
    def test_every_module_is_on_by_default(self):
        self.assertEqual(SiteConfig.get().module_states, {})
        self.assertTrue(all(s == modules.ON for s in modules.states().values()))

    def test_sample_pages_open_with_everything_on(self):
        _, c = _user("t0", roles.TREASURER, su=True)
        for key, name in SAMPLE_PAGE.items():
            with self.subTest(module=key):
                r = c.get(reverse(name))
                self.assertNotEqual(r.status_code, 404, name)
                self.assertNotIn(b'id="moduleOff"', r.content)

    def test_every_sample_page_is_in_its_module(self):
        for key, name in SAMPLE_PAGE.items():
            self.assertEqual(modules.module_for_url_name(name), key, name)

    def test_every_optional_module_has_a_sample_page(self):
        missing = {m.key for m in modules.OPTIONAL} - set(SAMPLE_PAGE) - {"portal"}
        self.assertEqual(missing, set())


class UrlMapSnapshotTests(TestCase):
    def test_every_named_url_has_a_recorded_module(self):
        """A new page, or one that moves module, must update core/module_urls.txt
        (python manage.py module_map --write), so its module is a decision."""
        from core.management.commands.module_map import SNAPSHOT, render
        self.assertEqual(
            SNAPSHOT.read_text(), render(),
            "core/module_urls.txt is out of date: run "
            "`python manage.py module_map --write` and check the diff.")

    def test_module_registry_is_consistent(self):
        keys = [m.key for m in modules.MODULES]
        self.assertEqual(len(keys), len(set(keys)))
        from core.rights import RIGHT_KEYS
        for m in modules.MODULES:
            for dep in m.depends:
                self.assertIn(dep, modules.BY_KEY)
            for r in m.rights:
                self.assertIn(r, RIGHT_KEYS, f"{m.key}: unknown right {r}")
        for cat in modules._CATEGORY_MODULE:
            from core.reporting import registry
            self.assertTrue(any(r.category == cat for r in registry.all()),
                            f"no report in category {cat}")


class ModuleOffTests(TestCase):
    def setUp(self):
        self.user, self.c = _user("t1", roles.TREASURER, su=True)

    def test_each_module_off_hides_its_page(self):
        for key, name in SAMPLE_PAGE.items():
            with self.subTest(module=key):
                _set(**{key: modules.OFF})
                r = self.c.get(reverse(name))
                self.assertEqual(r.status_code, 404)
                self.assertIn(b'id="moduleOff"', r.content)
                self.assertIn(modules.get(key).label.encode(), r.content)
                # other modules are untouched
                other = next(n for k, n in SAMPLE_PAGE.items()
                             if k != key and k not in modules.dependants(key))
                self.assertNotEqual(self.c.get(reverse(other)).status_code, 404)
        _set()

    def test_core_pages_stay_open_with_everything_off(self):
        _set(**{m.key: modules.OFF for m in modules.OPTIONAL})
        for name in ("dashboard", "expense_list", "transaction_list",
                     "envelope_list", "reconciliation_list", "trial_balance",
                     "module_settings", "settings", "report_index"):
            with self.subTest(page=name):
                self.assertEqual(self.c.get(reverse(name)).status_code, 200)

    def test_menu_drops_switched_off_modules(self):
        body = self.c.get(reverse("dashboard")).content.decode()
        for name in ("loan_dashboard", "asset_list", "budget", "vendor_list",
                     "pledge_dashboard", "fund_leader_list", "benevolent_dashboard"):
            self.assertIn(f'href="{reverse(name)}"', body, name)
        _set(loans=modules.OFF, assets=modules.OFF, budget=modules.OFF,
             payables=modules.OFF, pledges=modules.OFF, benevolent=modules.OFF)
        body = self.c.get(reverse("dashboard")).content.decode()
        for name in ("loan_dashboard", "asset_list", "budget", "vendor_list",
                     "pledge_dashboard", "fund_leader_list", "benevolent_dashboard"):
            self.assertNotIn(f'href="{reverse(name)}"', body, name)
        self.assertIn(f'href="{reverse("expense_list")}"', body)

    def test_rights_of_an_off_module_stop_working_and_come_back(self):
        u, _ = _user("a1", roles.TREASURER)
        self.assertIn("view_loans", user_rights(u))
        _set(loans=modules.OFF)
        self.assertNotIn("view_loans", user_rights(u))
        self.assertNotIn("manage_loans", user_rights(u))
        self.assertIn("record_expenses", user_rights(u))
        self.assertFalse(has_right(self.user, "view_loans"))   # superuser too
        _set()
        self.assertIn("view_loans", user_rights(u))
        self.assertTrue(has_right(self.user, "view_loans"))

    def test_reports_of_an_off_module_are_refused(self):
        from core.reporting import registry
        loan_report = registry.get("loans_outstanding_v2")
        self.assertTrue(loan_report.allows(self.user))
        _set(loans=modules.OFF)
        self.assertFalse(loan_report.allows(self.user))
        self.assertTrue(registry.get("trial_balance_v2").allows(self.user))
        r = self.c.get(reverse("engine_report", args=["loans_outstanding_v2"]))
        self.assertEqual(r.status_code, 404)
        # the report library no longer lists it
        from reports.catalogue import for_user
        engines = {i.engine for g in for_user(self.user) for i in g["items"]}
        self.assertNotIn("loans_outstanding_v2", engines)
        self.assertIn("income_statement_v2", engines)

    def test_budget_off_takes_leaders_with_it(self):
        _set(budget=modules.OFF)
        self.assertEqual(modules.state("leaders"), modules.OFF)
        self.assertEqual(self.c.get(reverse("fund_leader_list")).status_code, 404)

    def test_data_is_kept(self):
        from loans.models import Lender
        Lender.objects.create(name="Bank A")
        _set(loans=modules.OFF)
        self.assertEqual(Lender.objects.count(), 1)
        _set()
        self.assertEqual(self.c.get(reverse("lender_list")).status_code, 200)


class ReadOnlyTests(TestCase):
    def setUp(self):
        self.user, self.c = _user("t2", roles.TREASURER, su=True)

    def test_read_only_opens_pages_but_refuses_changes(self):
        from loans.models import Lender
        _set(loans=modules.READONLY)
        self.assertEqual(self.c.get(reverse("lender_list")).status_code, 200)
        r = self.c.post(reverse("lender_new"), {"name": "Bank B"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Lender.objects.filter(name="Bank B").exists())
        msgs = [str(m) for m in r.wsgi_request._messages]
        self.assertTrue(any("read-only" in m for m in msgs))

    def test_read_only_json_callers_get_403(self):
        _set(loans=modules.READONLY)
        r = self.c.post(reverse("lender_new"), {"name": "x"},
                        HTTP_ACCEPT="application/json")
        self.assertEqual(r.status_code, 403)

    def test_read_only_keeps_rights_visible(self):
        _set(loans=modules.READONLY)
        self.assertTrue(has_right(self.user, "view_loans"))


class ModuleSettingsPageTests(TestCase):
    def test_treasurer_switches_a_module_off_and_back_on(self):
        _, c = _user("t3", roles.TREASURER)
        r = c.get(reverse("module_settings"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'name="state_loans"')
        post = {f"state_{m.key}": modules.ON for m in modules.OPTIONAL}
        post["state_loans"] = modules.OFF
        post["state_assets"] = modules.READONLY
        r = c.post(reverse("module_settings"), post)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(SiteConfig.get().module_states,
                         {"loans": modules.OFF, "assets": modules.READONLY})
        post["state_loans"] = modules.ON
        post["state_assets"] = modules.ON
        c.post(reverse("module_settings"), post)
        self.assertEqual(SiteConfig.get().module_states, {})

    def test_change_is_on_the_audit_history(self):
        _, c = _user("t4", roles.TREASURER)
        post = {f"state_{m.key}": modules.ON for m in modules.OPTIONAL}
        post["state_pledges"] = modules.OFF
        c.post(reverse("module_settings"), post)
        last = SiteConfig.history.order_by("-history_date").first()
        self.assertEqual(last.module_states, {"pledges": modules.OFF})

    def test_bad_values_are_treated_as_on(self):
        _, c = _user("t5", roles.TREASURER)
        c.post(reverse("module_settings"), {"state_loans": "delete-everything"})
        self.assertEqual(SiteConfig.get().module_states, {})

    def test_only_a_treasurer_can_change_modules(self):
        _, c = _user("a2", roles.ASSISTANT)
        r = c.post(reverse("module_settings"), {"state_loans": modules.OFF})
        self.assertNotEqual(r.status_code, 200)
        self.assertEqual(SiteConfig.get().module_states, {})

    def test_core_cannot_be_switched_off(self):
        _, c = _user("t6", roles.TREASURER)
        c.post(reverse("module_settings"), {"state_core": modules.OFF})
        self.assertEqual(modules.state("core"), modules.ON)


class BackgroundCommandTests(TestCase):
    def test_commands_skip_a_switched_off_module(self):
        from io import StringIO
        from django.core.management import call_command
        _set(assets=modules.OFF, pledges=modules.OFF, benevolent=modules.OFF)
        for cmd, args in (("run_depreciation", ["--year", "2026", "--month", "1"]),
                          ("pledge_auto_match", []),
                          ("benevolent_automation", [])):
            with self.subTest(cmd=cmd):
                out = StringIO()
                call_command(cmd, *args, stdout=out)
                self.assertIn("not switched on", out.getvalue())
