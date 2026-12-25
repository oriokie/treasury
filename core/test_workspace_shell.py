"""Regression guards for the shared church navigation and search surfaces."""
import re

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from benevolent.models_portal import MemberAccount
from core import roles
from members.models import Member


class WorkspaceShellTests(TestCase):
    def sign_in(self, role):
        user = User.objects.create_user(role.lower())
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        if role == roles.MEMBER:
            MemberAccount.objects.create(
                user=user, member=Member.objects.create(name="Test Member"),
                status=MemberAccount.Status.ACTIVE,
            )
        self.client.force_login(user)

    def page(self, view):
        response = self.client.get(reverse(view))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_similar_names_do_not_open_unrelated_modules(self):
        self.sign_in(roles.TREASURER)
        # Chart of accounts used to open Cash counts. Scheme members also
        # opened People, and new expense forms had no highlighted section.
        for view, parent in [
            ("chart_of_accounts", "chart_of_accounts"),
            ("portal_admin_accounts", "portal_admin_accounts"),
            ("benevolent_membership_list", "benevolent_membership_list"),
            ("expense_create", "expense_list"),
            ("envelope_ledger", "envelope_list"),
        ]:
            with self.subTest(view=view):
                nav = self.page(view).split('id="mainnav"', 1)[1].split("</nav>", 1)[0]
                active = re.findall(r'<a href="([^"]+)"[^>]*class="active"', nav)
                self.assertEqual(active, [reverse(parent)])

    def test_role_scoped_home_and_search(self):
        for role, view in [(roles.MEMBER, "portal_home"), (roles.LEADER, "leader_dashboard"),
                           (roles.ELDER, "elder_dashboard"), (roles.AUDITOR, "dashboard")]:
            with self.subTest(role=role):
                self.sign_in(role)
                body = self.page(view)
                crumb = body.split('aria-label="Breadcrumb"', 1)[1].split("</nav>", 1)[0]
                self.assertIn(f'href="{reverse(view)}"', crumb)
                self.assertNotIn('class="dd dd-new"', body)
                self.assertEqual(f'data-url="{reverse("global_search")}"' in body,
                                 role == roles.AUDITOR)

    def test_drawer_palette_and_account_controls(self):
        self.sign_in(roles.ASSISTANT)
        body = self.page("transaction_list")
        self.assertIn('aria-controls="navscrim" aria-haspopup="dialog"', body)
        self.assertIn('<dialog id="navscrim"', body)
        self.assertIn('aria-label="Close navigation menu"', body)
        self.assertIn('aria-label="Close search"', body)
        self.assertIn('aria-controls="paletteList"', body)
        self.assertIn('id="paletteList" role="listbox"', body)
        self.assertIn('class="dd dd-new"', body)
        self.assertIn(f'action="{reverse("logout")}"', body)
        self.assertIn(f'href="{reverse("preferences")}"', body)
