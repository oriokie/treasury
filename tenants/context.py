"""Which church this thread is serving, and the database switch.

Every query in the app goes to ``DATABASES["default"]`` and uses
``transaction.atomic()`` without naming a database. Rather than thread a
database name through all of that, a request for a church swaps the *settings*
of this thread's own ``default`` connection to that church's database, and
swaps them back when the request ends. Each worker thread has its own
connection object, so one thread's church never leaks into another's.

In single-church mode (the default) none of this runs and nothing changes.
"""
import functools
import threading
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.db import connections

_state = threading.local()


class NoChurchSelected(RuntimeError):
    """A query reached the church database with no church selected, in
    multi-church mode. Refusing it is what stops a job, a command or a stray
    thread from reading whichever church the connection last pointed at."""


def multi_church():
    """True once the deployment serves several churches."""
    return bool(getattr(settings, "TREASURY_MULTI_CHURCH", False)) \
        and "control" in settings.DATABASES


def current():
    """The church this thread is serving, or None."""
    return getattr(_state, "church", None)


def is_training():
    """True while serving a training copy: nothing may leave it (SMS, email,
    Telegram, WhatsApp), and its data is scrambled."""
    church = current()
    return bool(church is not None and church.is_training)


def current_code():
    church = current()
    return church.code if church is not None else ""


def database_missing(church):
    """A lookup must never create an empty SQLite file."""
    db = church.database_settings()
    name = str(db["NAME"])
    return (db["ENGINE"].endswith("sqlite3") and name != ":memory:"
            and not name.startswith("file:") and not Path(name).is_file())


def _same_database(a, b):
    keys = ("NAME", "USER", "HOST", "PORT")
    return all(str(a.get(k) or "") == str(b.get(k) or "") for k in keys)


def _home_settings():
    """The deployment's own default settings, as configured."""
    return connections.settings["default"]


def _in_memory(conn):
    return conn.vendor == "sqlite" and conn.is_in_memory_db()


def _point_default_at(target):
    conn = connections["default"]
    install_guard(None, conn)
    if _same_database(conn.settings_dict, target):
        conn.settings_dict = target
        return
    if conn.in_atomic_block:
        raise RuntimeError("Cannot change church inside a transaction.")
    parked = conn.__dict__.setdefault("_tenants_parked", {})
    if _in_memory(conn):
        # An in-memory SQLite database (the test runner's) vanishes when its
        # last connection closes, and Django never closes it: park the live
        # connection instead and hand it back on the way home.
        if conn.connection is not None:
            parked[str(conn.settings_dict["NAME"])] = conn.connection
        conn.connection = None
    else:
        conn.close()
    conn.settings_dict = target
    back = parked.pop(str(target.get("NAME")), None)
    if back is not None:
        conn.connection = back


def activate(church):
    """Point this thread's default connection at ``church``'s database."""
    _point_default_at(church.database_settings())
    _state.church = church


def deactivate():
    """Forget the church and point the connection home again, so a thread never
    keeps a church's connection open beyond the work it was doing."""
    had = current() is not None
    _state.church = None
    if had:
        _point_default_at(dict(_home_settings()))


@contextmanager
def use(church):
    """Run a block against one church's database, restoring what was active."""
    previous = current()
    activate(church)
    try:
        yield church
    finally:
        if previous is not None:
            activate(previous)
        else:
            deactivate()


def carry(fn):
    """``fn`` wrapped to run in the church that is active now, whichever
    thread later calls it. For work a request hands to a background thread
    (sending receipts, emailing group reports): a new thread starts with no
    church, and would otherwise be refused, or worse, use the wrong one.
    With no church active (single-church mode) ``fn`` is returned as is."""
    church = current()
    if church is None:
        return fn

    @functools.wraps(fn)
    def in_church(*args, **kwargs):
        with use(church):
            return fn(*args, **kwargs)
    return in_church


@contextmanager
def home_database():
    """Let a block use the home database in multi-church mode with no church
    selected: migrations of the deployment's own database and the test
    runner's own setup. Nothing in a request should need it."""
    before = getattr(_state, "allow_home", False)
    _state.allow_home = True
    try:
        yield
    finally:
        _state.allow_home = before


def _guard(execute, sql, params, many, context):
    if multi_church() and current() is None \
            and not getattr(_state, "allow_home", False):
        raise NoChurchSelected(
            "Multi-church mode is on and no church is selected for this "
            "query. Run it inside tenants.context.use(church), or through "
            "'manage.py church <code> <command>'.")
    return execute(sql, params, many, context)


class ChurchKeyedCache(dict):
    """A dict whose keys also carry the active church's code, so a process-wide
    memo keyed by database alias (every church is "default") never hands one
    church's rows to another. With no church active the keys are unchanged."""

    @staticmethod
    def _k(key):
        code = current_code()
        return (key, "church", code) if code else key

    def __getitem__(self, key):
        return super().__getitem__(self._k(key))

    def __setitem__(self, key, value):
        super().__setitem__(self._k(key), value)

    def __contains__(self, key):
        return super().__contains__(self._k(key))

    def get(self, key, default=None):
        return super().get(self._k(key), default)

    def setdefault(self, key, default=None):
        return super().setdefault(self._k(key), default)

    def pop(self, key, *default):
        return super().pop(self._k(key), *default)


def install_guard(sender, connection, **kwargs):
    """Refuse church-database queries without a church (multi-church mode)."""
    if connection.alias != "default":
        return
    if not getattr(connection, "_tenants_guarded", False):
        connection.execute_wrappers.append(_guard)
        connection._tenants_guarded = True
