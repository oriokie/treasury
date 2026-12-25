"""Nothing in the server process may grow with the number of requests.

The app runs as one long-lived process, so a cache, list or dict that gains an
entry on every request is a slow memory leak: invisible on any one page and
only cured by a restart. The one we had was an ``lru_cache`` with no limit,
keyed on an object Django makes afresh for each request.

This opens every page that needs no arguments, several times over, with a
different query string each time (a cache keyed on a date or a search box only
grows when they change) and checks two things once the pages are warm:

* no module-level container or unlimited ``functools`` cache in our own code
  got bigger;
* the process as a whole did not keep an object per request.

If it fails, the first check names the culprit. Key the cache on something
bounded, give it a ``maxsize``, or hold it on the request
(``core.perfcache.request_scope``) so it goes when the request does.
"""
import functools
import gc
import io
import logging
import sys
import weakref
from collections import deque

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.handlers.wsgi import WSGIHandler
from django.test import Client, TestCase

from core import roles
from core.models import SiteConfig
from core.modules import iter_url_patterns

#: never opened: they sign out, or build a whole backup
SKIP = ("logout", "backup", "export", "restore", "update")
WARM_UP = 2
_LRU = type(functools.lru_cache(lambda: None))


def _pages():
    """The path of every named page of ours that takes no arguments."""
    return sorted({"/" + route for route, name, _view in iter_url_patterns()
                   if name and "<" not in route and "(" not in route
                   and not route.startswith("admin/")
                   and not any(word in route for word in SKIP)})


def _container_sizes():
    """{"module.name": entries} for the module-level containers and caches of
    our own (non-test) modules."""
    ours = {c.name.split(".")[0] for c in apps.get_app_configs()
            if str(settings.BASE_DIR) == str(c.path).rpartition("/")[0]}
    sizes = {}
    for mod_name, module in list(sys.modules.items()):
        parts = mod_name.split(".")
        if parts[0] not in ours or any(p.startswith("test") for p in parts[1:]):
            continue
        for name, value in list(vars(module).items()):
            if name.startswith("__"):
                continue
            if isinstance(value, _LRU):
                info = value.cache_info()
                if info.maxsize is None:    # one with a limit may fill up to it
                    sizes[f"{mod_name}.{name}"] = info.currsize
            elif isinstance(value, (dict, list, set, deque)):
                sizes[f"{mod_name}.{name}"] = len(value)
    return sizes


class MemoryGrowthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cfg = SiteConfig.get()
        cfg.require_2fa_for_treasurers = False
        cfg.save()
        cls.user = User.objects.create_user(
            "memory", password="x", is_superuser=True, is_staff=True)
        cls.user.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])

    def setUp(self):
        # a page that errors on an empty database is another test's job
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        client = Client()
        client.force_login(self.user)
        self.cookie = "; ".join(f"{k}={m.value}" for k, m in client.cookies.items())
        # The WSGI application itself, not the test client: the client
        # reconnects a signal around every request, which keeps a dozen
        # objects each time and would hide a real leak.
        self.app = WSGIHandler()
        self.serial = 0

    def _get(self, path):
        self.serial += 1
        n = self.serial
        month, year = n % 12 + 1, 2000 + n % 40
        query = (f"q=find{n}&page={n}&year={year}&month={year}-{month:02}"
                 f"&date={year}-{month:02}-01&start={year}-{month:02}-01"
                 f"&end={year}-{month:02}-28&as_at={year}-{month:02}-28")
        status = []
        response = self.app({
            "REQUEST_METHOD": "GET", "PATH_INFO": path, "QUERY_STRING": query,
            "SERVER_NAME": "testserver", "SERVER_PORT": "80",
            "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "127.0.0.1",
            "HTTP_COOKIE": self.cookie, "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(), "wsgi.errors": sys.stderr,
            "wsgi.multithread": False, "wsgi.multiprocess": False,
        }, lambda line, headers, exc_info=None: status.append(line[:3]))
        try:
            for _chunk in response:
                pass
        finally:
            response.close()
        return status[0]

    def _measure(self):
        gc.collect()
        # A weak reference whose object is gone is not counted: SQLite keeps
        # one per cursor and clears the dead ones only every 200 cursors, so
        # how many are waiting depends on how many queries ran before, not on
        # anything kept. It made this count move by up to 200 when a change
        # added or removed a query anywhere in the run.
        live = sum(1 for o in gc.get_objects()
                   if not (type(o) is weakref.ref and o() is None))
        return _container_sizes(), live

    def test_nothing_grows_with_the_number_of_requests(self):
        pages = _pages()
        for _ in range(WARM_UP):
            opened = [self._get(path) for path in pages]
        self.assertGreater(opened.count("200"), 100,
                           "Too few pages opened for this test to mean anything.")
        sizes, objects = self._measure()
        for path in pages:
            self._get(path)
        sizes_after, objects_after = self._measure()

        grown = {name: (sizes.get(name, 0), size)
                 for name, size in sizes_after.items() if size > sizes.get(name, 0)}
        self.assertFalse(grown, "Grew while the same pages were opened again "
                                f"(entries before, after): {grown}")
        kept = objects_after - objects
        self.assertLess(
            kept, len(pages) // 2,
            f"{kept} objects were kept after {len(pages)} requests.")
