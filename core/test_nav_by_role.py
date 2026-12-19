"""The sidebar's top section (B4): shortcuts by role, favourite reports, and
setup pages moved into Settings without leaving anything unreachable."""
from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core import roles


def _user(name, *groups, su=False):
    u = User.objects.create_user(name, password="x", is_superuser=su)
    for g in groups:
        u.groups.add(Group.objects.get_or_create(name=g)[0])
    c = Client()
    c.force_login(u)
    return u, c


def _section(body, sid):
    return body.split(f'id="{sid}"')[1].split("</div>\n")[0] if f'id="{sid}"' in body else ""


class NavByRoleTests(TestCase):
    def test_treasurer_shortcuts(self):
        _, c = _user("t1", roles.TREASURER, su=True)
        body = c.get(reverse("dashboard")).content.decode()
        most = body.split('id="navMostUsed"')[1].split('</div>\n      {%')[0] if False else body.split('id="navMostUsed"')[1][:2500]
        self.assertIn('data-role="treasurer"', body)
        self.assertIn(reverse("reconciliation_list"), most)
        self.assertIn(reverse("engine_report", args=["treasurer_report"]), most)

    def test_data_entry_shortcuts(self):
        _, c = _user("a1", roles.ASSISTANT)
        body = c.get(reverse("dashboard")).content.decode()
        self.assertIn('data-role="entry"', body)
        most = body.split('id="navMostUsed"')[1][:2000]
        self.assertIn(reverse("envelope_list"), most)
        self.assertIn(reverse("count_list"), most)

    def test_auditor_shortcuts(self):
        _, c = _user("au1", roles.AUDITOR)
        body = c.get(reverse("dashboard")).content.decode()
        self.assertIn('data-role="auditor"', body)
        most = body.split('id="navMostUsed"')[1][:2000]
        self.assertIn(reverse("general_ledger"), most)

    def test_favourite_reports_are_pinned_at_the_top(self):
        from core.reporting import registry
        from reports.models import ReportFavourite
        u, c = _user("t2", roles.TREASURER, su=True)
        body = c.get(reverse("dashboard")).content.decode()
        self.assertIn('id="navFavouritesTip"', body)
        report = registry.visible_to(u)[0]
        # Starring goes through the toggle view, which refreshes the sidebar.
        c.post(reverse("toggle_favourite", args=[report.key]))
        self.assertTrue(ReportFavourite.objects.filter(user=u, report_key=report.key).exists())
        body = c.get(reverse("dashboard")).content.decode()
        self.assertIn('id="navFavourites"', body)
        self.assertIn(reverse("engine_report", args=[report.key]), body)
        # and un-starring takes it off again
        c.post(reverse("toggle_favourite", args=[report.key]))
        body = c.get(reverse("dashboard")).content.decode()
        self.assertIn('id="navFavouritesTip"', body)

    def test_starred_designed_report_shows_after_a_restart(self):
        # Designed reports register lazily per worker; a fresh worker (here:
        # the report taken out of the registry) must still list the star.
        from core.reporting import registry
        from reports.models import ReportDefinition, ReportFavourite
        u, c = _user("t5", roles.TREASURER, su=True)
        d = ReportDefinition.objects.create(
            key="nav_custom", title="Nav Custom Report", category="Custom",
            sections=[{"component": "kpi_cards", "layout": {"width": 12, "order": 10}}])
        ReportFavourite.objects.create(user=u, report_key=d.engine_key)
        registry._reports.pop(d.engine_key, None)
        try:
            body = c.get(reverse("dashboard")).content.decode()
            fav = body.split('id="navFavourites"')[1][:2000]
            self.assertIn("Nav Custom Report", fav)
            self.assertIn(reverse("engine_report", args=[d.engine_key]), fav)
        finally:
            registry._reports.pop(d.engine_key, None)

    def test_preferences_are_read_once_per_page(self):
        """The favourites add one small query to the sidebar; reading the
        user's display preferences once per request instead of three times
        more than pays for it."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        _, c = _user("t4", roles.TREASURER, su=True)
        c.get(reverse("dashboard"))
        with CaptureQueriesContext(connection) as ctx:
            c.get(reverse("dashboard"))
        reads = [q for q in ctx.captured_queries
                 if q["sql"].startswith("SELECT") and '"core_userpreference"' in q["sql"].split("FROM", 1)[1][:40]]
        self.assertEqual(len(reads), 1)

    def test_setup_pages_moved_into_settings(self):
        _, c = _user("t3", roles.TREASURER, su=True)
        body = c.get(reverse("dashboard")).content.decode()
        ben = body.split('data-grp="benevolent"')[1].split("</details>")[0]
        for name in ["benevolent_notification_templates", "benevolent_wizard_start"]:
            self.assertNotIn(reverse(name) + '"', ben)
        self.assertIn('id="navSchemeSetup"', ben)
        admin = body.split('data-grp="admin"')[1].split("</details>")[0]
        self.assertNotIn(reverse("envelope_columns"), admin)
        self.assertIn("Settings &amp; setup", admin)
        setup = c.get(reverse("settings") + "?tab=setup").content.decode()
        for name in ["allocation_priority", "envelope_columns", "benevolent_settings",
                     "benevolent_notification_templates", "benevolent_profile_list",
                     "benevolent_wizard_start"]:
            self.assertIn(reverse(name), setup, name)

    def test_leaders_and_members_get_no_shortcut_section(self):
        _, c = _user("l1", roles.LEADER)
        r = c.get(reverse("dashboard"), follow=True)
        self.assertNotIn('id="navMostUsed"', r.content.decode())
