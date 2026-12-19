"""Favourite pages (B4 follow-up): any user pins the pages they use most to
the top of their sidebar."""
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core import roles
from core.services import favourites as fav


def _user(name, group):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=group)[0])
    return u


def _paths(user):
    return [p["path"] for p in fav.pages_for(user)]


class FavouritePageTests(TestCase):
    def setUp(self):
        self.tr = _user("fp_tr", roles.TREASURER)
        self.client.force_login(self.tr)

    def _star(self, path, title=""):
        return self.client.post(reverse("favourite_toggle"), {"path": path, "title": title})

    def test_every_page_has_the_star_and_pinning_puts_it_in_the_menu(self):
        page = reverse("expense_list")
        r = self.client.get(page)
        self.assertContains(r, 'id="favStar"')
        self.assertContains(r, 'aria-pressed="false"')
        self.assertRedirects(self._star(page, "My expenses"), page, fetch_redirect_response=False)
        r = self.client.get(reverse("dashboard"))
        menu = r.content.decode().split('id="navFavourites"')[1][:1500]
        self.assertIn(f'href="{page}"', menu)
        self.assertIn("My expenses", menu)
        self.assertContains(self.client.get(page), 'aria-pressed="true"')

    def test_star_again_unpins(self):
        page = reverse("expense_list")
        self._star(page)
        self._star(page)
        self.assertEqual(_paths(self.tr), [])
        self.assertContains(self.client.get(reverse("dashboard")), 'id="navFavouritesTip"')

    def test_json_toggle(self):
        r = self.client.post(reverse("favourite_toggle"), {"path": reverse("queue"), "title": "Q"},
                             HTTP_ACCEPT="application/json")
        self.assertEqual(r.json(), {"ok": True, "pinned": True})

    def test_only_local_pages_of_this_app(self):
        for bad in ("https://evil.example/", "//evil.example/x", "/no-such-page/xyz/",
                    reverse("logout"), reverse("favourites"), "javascript:alert(1)"):
            self._star(bad)
        self.assertEqual(_paths(self.tr), [])

    def test_query_string_is_kept(self):
        page = reverse("expense_list") + "?status=PENDING"
        self._star(page, "Pending expenses")
        self.assertEqual(_paths(self.tr), [page])

    def test_each_user_has_their_own(self):
        self._star(reverse("queue"), "Queue")
        other = _user("fp_other", roles.TREASURER)
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse("dashboard")), "data-fav-page")
        # and removing "their first" touches only their own list
        self.client.post(reverse("favourites"), {"action": "remove", "id": 1})
        self.assertEqual(len(_paths(self.tr)), 1)

    def test_limit(self):
        names = ["expense_list", "queue", "transaction_list", "envelope_list", "count_list",
                 "statement_list", "reconciliation_list", "report_index", "report_monthly",
                 "general_ledger", "trial_balance", "claimant_list", "fund_request_list",
                 "budget_proposal_list", "dashboard", "settings"]
        for n in names:
            self._star(reverse(n))
        self.assertEqual(len(_paths(self.tr)), fav.MAX_PAGES)

    def test_rename_reorder_remove(self):
        a, b = reverse("queue"), reverse("expense_list")
        self._star(a, "A")
        self._star(b, "B")
        self.client.post(reverse("favourites"), {"action": "down", "id": 1})
        self.assertEqual([p["title"] for p in fav.pages_for(self.tr)], ["B", "A"])
        self.client.post(reverse("favourites"), {"action": "rename", "id": 2, "title": "  Queue  "})
        self.assertEqual([p["title"] for p in fav.pages_for(self.tr)], ["B", "Queue"])
        self.client.post(reverse("favourites"), {"action": "remove", "id": 1})
        self.assertEqual(_paths(self.tr), [a])
        r = self.client.get(reverse("favourites"))
        self.assertContains(r, 'id="favList"')

    def test_leader_gets_favourites_too(self):
        lead = _user("fp_ld", roles.LEADER)
        self.client.force_login(lead)
        self.client.post(reverse("favourite_toggle"),
                         {"path": reverse("leader_requests"), "title": "My requests"})
        r = self.client.get(reverse("leader_dashboard"))
        self.assertContains(r, 'data-fav-page')
        self.assertContains(r, "My requests")

    def test_starred_reports_still_listed(self):
        from core.reporting import registry
        from reports.models import ReportFavourite
        key = registry.visible_to(self.tr)[0].key
        ReportFavourite.objects.create(user=self.tr, report_key=key)
        r = self.client.get(reverse("dashboard"))
        self.assertContains(r, reverse("engine_report", args=[key]))

    def test_menu_adds_no_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.get(reverse("dashboard"))
        with CaptureQueriesContext(connection) as before:
            self.client.get(reverse("dashboard"))
        self._star(reverse("queue"))
        self._star(reverse("expense_list"))
        self.client.get(reverse("dashboard"))
        with CaptureQueriesContext(connection) as after:
            self.client.get(reverse("dashboard"))
        self.assertEqual(len(after.captured_queries), len(before.captured_queries))

    def test_saving_appearance_keeps_favourites(self):
        from core.models import UserPreference
        self._star(reverse("queue"), "Q")
        pref = UserPreference.get_for(self.tr)
        from core.forms import UserPreferenceForm as F
        self.assertNotIn("favourite_pages", F(instance=pref).fields)
