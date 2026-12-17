"""Favourite pages (B4 follow-up): any user pins the pages they use most to
the top of their sidebar."""
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core import roles
from core.models import FavouritePage
from core.services import favourites as fav


def _user(name, group):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=group)[0])
    return u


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
        self.assertFalse(FavouritePage.objects.exists())
        self.assertContains(self.client.get(reverse("dashboard")), 'id="navFavouritesTip"')

    def test_json_toggle(self):
        r = self.client.post(reverse("favourite_toggle"), {"path": reverse("queue"), "title": "Q"},
                             HTTP_ACCEPT="application/json")
        self.assertEqual(r.json(), {"ok": True, "pinned": True})

    def test_only_local_pages_of_this_app(self):
        for bad in ("https://evil.example/", "//evil.example/x", "/no-such-page/xyz/",
                    reverse("logout"), reverse("favourites"), "javascript:alert(1)"):
            self._star(bad)
        self.assertFalse(FavouritePage.objects.exists())

    def test_query_string_is_kept(self):
        page = reverse("expense_list") + "?status=PENDING"
        self._star(page, "Pending expenses")
        self.assertEqual(FavouritePage.objects.get().path, page)

    def test_each_user_has_their_own(self):
        self._star(reverse("queue"), "Queue")
        other = _user("fp_other", roles.TREASURER)
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse("dashboard")), "data-fav-page")
        # and can't edit someone else's
        mine = FavouritePage.objects.get()
        self.client.post(reverse("favourites"), {"action": "remove", "id": mine.pk})
        self.assertTrue(FavouritePage.objects.filter(pk=mine.pk).exists())

    def test_limit(self):
        names = ["expense_list", "queue", "transaction_list", "envelope_list", "count_list",
                 "statement_list", "reconciliation_list", "report_index", "report_board",
                 "general_ledger", "trial_balance", "claimant_list", "fund_request_list",
                 "budget_proposal_list", "dashboard", "settings"]
        for n in names:
            self._star(reverse(n))
        self.assertEqual(FavouritePage.objects.count(), fav.MAX_PAGES)

    def test_rename_reorder_remove(self):
        a, b = reverse("queue"), reverse("expense_list")
        self._star(a, "A")
        self._star(b, "B")
        fa, fb = FavouritePage.objects.get(path=a), FavouritePage.objects.get(path=b)
        self.client.post(reverse("favourites"), {"action": "down", "id": fa.pk})
        self.assertEqual([p["title"] for p in fav.pages_for(self.tr)], ["B", "A"])
        self.client.post(reverse("favourites"), {"action": "rename", "id": fa.pk, "title": "  Queue  "})
        fa.refresh_from_db()
        self.assertEqual(fa.title, "Queue")
        self.client.post(reverse("favourites"), {"action": "remove", "id": fb.pk})
        self.assertEqual(FavouritePage.objects.count(), 1)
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

    def test_one_query_for_the_menu(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self._star(reverse("queue"))
        self.client.get(reverse("dashboard"))
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(reverse("dashboard"))
        reads = [q for q in ctx.captured_queries if '"core_favouritepage"' in q["sql"]]
        self.assertEqual(len(reads), 1)
