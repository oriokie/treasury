"""A permission profile's "Report access" (reports/report_access.py): a
profile with View reports can be limited to some groups of the reports menu,
and the limit holds on the report page, its exports, the hand-built report
pages, the library, the menu and the sidebar. Profiles that never chose keep
working exactly as before."""
from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Profile
from core import roles
from core.reporting.engine import registry
from core.rights import GROUP_RIGHTS
from reports import catalogue
from reports import report_access as RA


def _user(name, *groups, su=False):
    u = User.objects.create_user(name, password="x", is_superuser=su)
    for g in groups:
        u.groups.add(Group.objects.get_or_create(name=g)[0])
    c = Client()
    c.force_login(u)
    return u, c


def _report(key):
    return reverse("engine_report", args=[key])


class ScopeTests(TestCase):
    def setUp(self):
        self.u, self.c = _user("asst", roles.ASSISTANT)
        self.p = Profile.objects.create(
            name="Elders' reports",
            rights=sorted(GROUP_RIGHTS[roles.ASSISTANT]),
            report_groups=["cycle"])
        self.p.users.add(self.u)

    def test_report_inside_the_groups_opens(self):
        self.assertEqual(self.c.get(_report("daily_v2")).status_code, 200)

    def test_report_outside_the_groups_is_refused_with_its_exports(self):
        self.assertEqual(self.c.get(_report("income_statement_v2")).status_code, 403)
        r = self.c.get(_report("income_statement_v2") + "?export=csv")
        self.assertEqual(r.status_code, 403)

    def test_hand_built_report_page_follows_the_choice(self):
        self.assertEqual(self.c.get(reverse("trial_balance")).status_code, 403)
        self.p.report_groups = ["cycle", "ledger"]
        self.p.save()
        self.assertEqual(self.c.get(reverse("trial_balance")).status_code, 200)

    def test_menu_library_and_sidebar_list_only_the_groups(self):
        body = self.c.get(reverse("report_index")).content.decode()
        self.assertIn(_report("daily_v2"), body)
        self.assertNotIn(_report("income_statement_v2"), body)
        # workflows keep following their own rights
        self.assertIn(reverse("remittance_dashboard"), body)
        lib = self.c.get(reverse("report_library")).content.decode()
        self.assertIn("daily_v2", lib)
        self.assertNotIn("income_statement_v2", lib)
        keys = {i.engine for i in catalogue.sidebar_items(self.u) if i.engine}
        self.assertIn("weekly_v2", keys)
        self.assertNotIn("budget_vs_actual_v2", keys)

    def test_every_group_leaves_access_as_it_was(self):
        self.p.report_groups = None
        self.p.save()
        self.assertEqual(self.c.get(_report("income_statement_v2")).status_code, 200)
        self.assertEqual(self.c.get(reverse("trial_balance")).status_code, 200)

    def test_a_profile_without_view_reports_does_not_narrow(self):
        # the choice only applies to a profile that grants View reports; an
        # assistant's role opens general reports regardless, as before
        self.p.rights = [r for r in self.p.rights if r != "view_reports"]
        self.p.report_groups = []
        self.p.save()
        self.assertIsNone(RA.user_scope(User.objects.get(pk=self.u.pk)))
        self.assertEqual(self.c.get(_report("income_statement_v2")).status_code, 200)

    def test_two_profiles_open_both_choices_and_every_group_wins(self):
        other = Profile.objects.create(name="Budget", rights=["view_reports"],
                                       report_groups=["budget"])
        other.users.add(self.u)
        u = User.objects.get(pk=self.u.pk)
        self.assertEqual(RA.user_scope(u), frozenset({"cycle", "budget"}))
        other.report_groups = None
        other.save()
        self.assertIsNone(RA.user_scope(User.objects.get(pk=self.u.pk)))

    def test_superuser_is_never_narrowed(self):
        su, c = _user("root", su=True)
        self.p.users.add(su)
        self.assertEqual(c.get(_report("income_statement_v2")).status_code, 200)

    def test_non_staff_holder_sees_only_the_groups(self):
        elder, c = _user("elder", roles.ELDER)
        Profile.objects.create(name="Board", rights=["view_reports"],
                               report_groups=["statements"]).users.add(elder)
        self.assertEqual(c.get(_report("income_statement_v2")).status_code, 200)
        self.assertEqual(c.get(_report("daily_v2")).status_code, 403)


class PlacementTests(TestCase):
    def test_every_registry_report_belongs_to_a_group(self):
        # a new report must land in a group, or a limited profile could
        # never open it; add its category to CATEGORY_GROUP if this fails
        missing = [r.key for r in registry.all()
                   if not r.key.startswith("def__")
                   and RA.group_of_report(r) not in RA.CHOOSABLE_KEYS]
        self.assertEqual(missing, [])

    def test_clean_groups_drops_unknown_keys_and_keeps_menu_order(self):
        self.assertEqual(RA.clean_groups(["loans", "nope", "cycle", "tools"]),
                         ["cycle", "loans"])


class ProfilePagesTests(TestCase):
    def setUp(self):
        self.t, self.c = _user("treas", roles.TREASURER, su=True)

    def test_editor_saves_some_groups_and_every_group(self):
        r = self.c.post(reverse("profile_create"), {
            "name": "Committee", "right_view_reports": "on",
            "report_access": "some", "report_group_trust": "on",
            "report_group_loans": "on", "report_group_bogus": "on"})
        self.assertEqual(r.status_code, 302)
        p = Profile.objects.get(name="Committee")
        self.assertEqual(p.report_groups, ["trust", "loans"])
        self.c.post(reverse("profile_edit", args=[p.pk]), {
            "name": "Committee", "right_view_reports": "on",
            "report_access": "all", "report_group_trust": "on"})
        p.refresh_from_db()
        self.assertIsNone(p.report_groups)

    def test_editor_shows_report_groups_and_what_opens(self):
        p = Profile.objects.create(name="Trust only", rights=["view_reports"],
                                   report_groups=["trust"])
        body = self.c.get(reverse("profile_edit", args=[p.pk])).content.decode()
        self.assertIn("Report access", body)
        self.assertIn('name="report_group_trust" checked', body)
        self.assertNotIn('name="report_group_cycle" checked', body)
        self.assertIn("Needs “View loans &amp; lenders”", body)
        n = RA.report_totals()["trust"]
        self.assertIn(f">{n}/{n}<", body)

    def test_clone_keeps_the_report_choice(self):
        p = Profile.objects.create(name="Trust only", rights=["view_reports"],
                                   report_groups=["trust"])
        self.c.post(reverse("profile_clone", args=[p.pk]))
        self.assertEqual(Profile.objects.get(name="Trust only (copy)").report_groups,
                         ["trust"])

    def test_list_has_a_reports_column_and_matrix(self):
        Profile.objects.create(name="Trust only", rights=["view_reports"],
                               report_groups=["trust"])
        Profile.objects.create(name="Data entry", rights=["record_giving"])
        body = self.c.get(reverse("profile_list")).content.decode()
        self.assertIn('id="reports"', body)
        self.assertIn("Reports matrix", body)
        self.assertIn("1 report group", body)
        self.assertIn("No reports (no “View reports”)", body)
        n = RA.report_totals()["trust"]
        self.assertIn(f"{n} / {sum(RA.report_totals().values())}", body)

    def test_preview_uses_the_real_checks(self):
        # loans need View loans as well as View reports
        rows = {r["key"]: r for r in RA.profile_preview(["view_reports"], None)}
        self.assertEqual(rows["loans"]["n"], 0)
        self.assertEqual(rows["trust"]["n"], rows["trust"]["of"])
        rows = {r["key"]: r for r in RA.profile_preview(
            ["view_reports", "view_loans"], ["loans"])}
        self.assertEqual(rows["loans"]["n"], rows["loans"]["of"])
        self.assertEqual(rows["trust"]["n"], 0)
