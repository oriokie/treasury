"""The reports menu (reports/catalogue.py): every entry opens, the /reports/
page and the sidebar are built from it, and rights decide what shows."""
import re

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core import roles
from core.models import SiteConfig
from core.reporting.engine import registry
from reports import catalogue


def _client(name, *groups, su=False):
    u = User.objects.create_user(name, password="x", is_superuser=su)
    for g in groups:
        u.groups.add(Group.objects.get_or_create(name=g)[0])
    c = Client()
    c.force_login(u)
    return u, c


def _sidebar_reports(body):
    part = body.split('data-grp="reports"')[1].split("</details>")[0]
    return re.findall(r'href="([^"]+)"[^>]*>([^<]+)</a>', part)


class CatalogueTests(TestCase):
    def test_every_entry_resolves(self):
        for item in catalogue.all_items():
            self.assertTrue(item.href, item.label)
            if item.engine:
                self.assertIsNotNone(registry.get(item.engine), item.engine)

    def test_no_entry_points_at_a_retired_page(self):
        # retired legacy reports are redirects now; the menu links straight
        # to the registry report instead of bouncing through them
        from reports.legacy_redirects import RetiredReport
        from django.urls import resolve
        for item in catalogue.all_items():
            if item.url:
                view = resolve(item.href).func
                cls = getattr(view, "view_class", None)
                self.assertFalse(cls and issubclass(cls, RetiredReport), item.label)

    def test_labels_are_unique_and_sidebar_entries_exist(self):
        labels = [i.label for i in catalogue.all_items()]
        self.assertEqual(len(labels), len(set(labels)))
        for label in catalogue.SIDEBAR:
            self.assertIn(label, labels)

    def test_every_registered_v2_report_is_on_the_menu(self):
        listed = {i.engine for i in catalogue.all_items() if i.engine}
        missing = [r.key for r in registry.all()
                   if r.key.endswith("_v2") and r.key not in listed
                   and r.key not in catalogue.NOT_LISTED]
        self.assertEqual(missing, [])


class IndexPageTests(TestCase):
    def test_treasurer_sees_every_group_with_anchors(self):
        _, c = _client("t", roles.TREASURER, su=True)
        cfg = SiteConfig.get()
        cfg.enable_dev_groups = True
        cfg.save()
        body = c.get(reverse("report_index")).content.decode()
        for g in catalogue.GROUPS:
            self.assertIn(f'id="{g.key}"', body)
        # the old /reports/loans/ catalogue redirects to this anchor
        self.assertIn('id="loans"', body)
        self.assertIn(reverse("engine_report", args=["income_statement_v2"]), body)
        self.assertIn('id="rxSearch"', body)

    def test_index_never_links_a_retired_page(self):
        _, c = _client("t", roles.TREASURER, su=True)
        body = c.get(reverse("report_index")).content.decode()
        for old in ("/reports/monthly/", "/reports/trust/", "/reports/loans/",
                    "/reports/income-statement/", "/reports/audit/"):
            self.assertNotIn(f'href="{old}"', body)

    def test_rights_gate_loans_and_benevolent(self):
        u, c = _client("aud", roles.AUDITOR)
        from core.rights import user_rights
        body = c.get(reverse("report_index")).content.decode()
        granted = user_rights(u)
        self.assertEqual('id="loans"' in body, "view_loans" in granted)
        self.assertEqual('id="benevolent"' in body, "view_benevolent" in granted)

    def test_menu_follows_each_reports_own_permission(self):
        # a profile that can read reports but not the audit log or member
        # statements: neither is listed, because each report would refuse it
        from accounts.models import Profile
        u, c = _client("prof_reader", roles.AUDITOR)
        Profile.objects.create(name="Reader only",
                               rights=["view_reports"]).users.add(u)
        labels = {i.label for g in catalogue.for_user(u) for i in g["items"]}
        self.assertNotIn("Audit log", labels)
        self.assertNotIn("Member giving statement", labels)
        self.assertIn("Fund movement summary", labels)
        for g in catalogue.for_user(u):
            for i in g["items"]:
                if i.engine:
                    self.assertTrue(registry.get(i.engine).permission(u), i.label)

    def test_treasurer_only_items_hidden_from_auditor(self):
        _, c = _client("aud2", roles.AUDITOR)
        body = c.get(reverse("report_index")).content.decode()
        self.assertNotIn(reverse("historical_manage"), body)
        self.assertNotIn(reverse("board_settings"), body)

    def test_dev_groups_follow_the_setting(self):
        _, c = _client("t", roles.TREASURER, su=True)
        cfg = SiteConfig.get()
        cfg.enable_dev_groups = False
        cfg.save()
        body = c.get(reverse("report_index")).content.decode()
        self.assertNotIn(reverse("engine_report", args=["dev_groups_v2"]), body)


class SidebarTests(TestCase):
    def test_sidebar_reports_come_from_the_catalogue(self):
        _, c = _client("t", roles.TREASURER, su=True)
        links = _sidebar_reports(c.get(reverse("dashboard")).content.decode())
        labels = [label for _, label in links]
        self.assertEqual(labels[0], "All reports")
        self.assertEqual(labels[-1], "Report library")
        self.assertIn("Treasurer&#x27;s Report", labels)
        self.assertIn("Income &amp; expenditure statement", labels)
        hrefs = [h for h, _ in links]
        self.assertIn(reverse("engine_report", args=["audit_log_v2"]), hrefs)

    def test_sidebar_marks_the_open_report(self):
        _, c = _client("t", roles.TREASURER, su=True)
        url = reverse("engine_report", args=["weekly_v2"])
        part = c.get(url).content.decode().split('data-grp="reports"')[1].split("</details>")[0]
        self.assertRegex(part, rf'href="{re.escape(url)}" class="active"')
