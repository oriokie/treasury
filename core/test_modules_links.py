"""Settings -> Modules, phase 1b: with a module switched off, no page that is
still open offers a link, button, form or HTMX call into it.

The crawl starts at the dashboard as a treasurer (superuser) on the demo data,
follows every link into pages that are still open (one page per URL pattern)
and records each link that would land on a switched-off module. Both lists are
expected to stay empty: a new button into a module must be wrapped in
``{% if mod.<key> %}`` (or ``mod_writable`` for an action), or come from a
right the module owns.

``MODULE_CRAWL=1`` adds a slower sweep that switches each module off on its
own, which also catches a link between two modules that are both optional
(``MODULE_CRAWL=loans,portal`` for some of them; one process per module keeps
memory down).
"""
import io
import os
import re
import unittest
from collections import defaultdict, deque

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import Resolver404, resolve

from core import modules, roles
from core.models import SiteConfig

_LINK = re.compile(
    r'''(?:href|action|formaction|hx-get|hx-post|hx-put|hx-delete|data-href|data-url)'''
    r'''\s*=\s*["'](/[^"'#]*)["']''')

#: never fetched while crawling: they change data, sign out or take long
_SKIP = ("logout", "backup", "restore", "/update", "delete", "void", "reverse",
         "/run", "switch", "impersonat", "reset", "close", "reopen", "export",
         "download", ".csv", ".xlsx", ".pdf", ".png", "/print")


def _match(path):
    try:
        return resolve(path)
    except Resolver404:
        return None


def crawl(client, limit=1500):
    """``{(module, link): {page, ...}}`` for every link into a switched-off
    module found on the pages reachable from ``/``."""
    found = defaultdict(set)
    seen, per_pattern = set(), defaultdict(int)
    queue = deque(["/"])
    fetched = 0
    while queue and fetched < limit:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        path = url.split("?", 1)[0]
        match = _match(path)
        if match is None or any(s in path for s in _SKIP):
            continue
        key = (match.route, match.url_name)
        if per_pattern[key]:
            continue
        per_pattern[key] += 1
        try:
            response = client.get(url)
        except Exception:  # noqa: BLE001 — a crashing page is another test's job
            continue
        fetched += 1
        if (response.status_code != 200
                or "html" not in response.get("Content-Type", "")):
            continue
        for link in set(_LINK.findall(response.content.decode(errors="ignore"))):
            link = link.replace("&amp;", "&")
            if link.startswith(("//", "/static/", "/media/")):
                continue
            target = link.split("?", 1)[0]
            module, state = modules.gate(_match(target), target)
            if state == modules.OFF:
                found[(module, target)].add(path)
            elif link not in seen:
                queue.append(link)
    return found


def _report(found):
    return "\n".join(f"  {module:<10} {link}  (on {', '.join(sorted(pages)[:4])})"
                     for (module, link), pages in sorted(found.items()))


class _CrawlBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", stdout=io.StringIO())
        cfg = SiteConfig.get()
        cfg.require_2fa_for_treasurers = False
        cfg.save()
        cls.treasurer = User.objects.create_user(
            "crawler", password="x", is_superuser=True, is_staff=True)
        cls.treasurer.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])

    def _off(self, *keys):
        cfg = SiteConfig.get()
        cfg.module_states = {k: modules.OFF for k in keys}
        cfg.save()

    def _crawl(self):
        c = Client()
        c.force_login(self.treasurer)
        return crawl(c)


class NoLinkIntoAnOffModuleTests(_CrawlBase):
    def test_everything_off_leaves_no_link_into_a_module(self):
        self._off(*(m.key for m in modules.OPTIONAL))
        found = self._crawl()
        self.assertFalse(found, "Links into switched-off modules:\n" + _report(found))


@unittest.skipUnless(os.environ.get("MODULE_CRAWL"), "slow: set MODULE_CRAWL=1")
class EachModuleOffAloneTests(_CrawlBase):
    def test_each_module_off_on_its_own(self):
        problems = {}
        wanted = os.environ["MODULE_CRAWL"]
        keys = ([m.key for m in modules.OPTIONAL] if wanted == "1"
                else wanted.split(","))      # MODULE_CRAWL=loans,portal
        for key in keys:
            self._off(key)
            found = self._crawl()
            if found:
                problems[key] = _report(found)
        self.assertFalse(problems, "\n".join(
            f"{k} off:\n{v}" for k, v in problems.items()))
