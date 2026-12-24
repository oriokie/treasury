"""The monthly test restore: proof that a church's backups can be read back.

One church is picked (at random, unless named), its newest server backup is
opened and loaded into a scratch database, and the copy is checked against
the live books:

- the backup is recent and opens with this server's key;
- it loads into the scratch database and has the app's tables;
- the trial balance on the copy balances (unless the live one doesn't);
- the trial balance, fund balances and last reconciliation as at the end of
  last month match the live church (a difference is reported as a warning:
  an entry backdated into last month after the backup was taken also
  explains one);
- no table that has rows in the live church is empty in the copy (a
  warning too, as a table may have had its first rows since the backup).

The scratch database is emptied again afterwards, so no copy of a church's
books is left lying around. With MySQL it is one you create once (in cPanel)
and name in RESTORE_TEST_DB_NAME; it must be empty the first time, and a
database that has tables but was not used for this before is refused, so a
real database named there by mistake is never emptied. With SQLite a
temporary file is used.

    manage.py platform restore-test [--church kws] [--alert]
"""
import datetime as dt
import logging
import os
import random
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

#: a table created in the scratch database to mark it as ours
MARKER_TABLE = "treasury_restore_test_scratch"
#: a backup older than this fails the test: the nightly backups have stopped
BACKUP_MAX_AGE_DAYS = 3
#: the console reports a test older than this as overdue
STALE_DAYS = 35


class RestoreTestError(RuntimeError):
    """The test could not be carried out: the message says why."""


@dataclass
class Result:
    church_code: str
    backup: str = ""
    ok: bool = False
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def summary(self):
        if not self.ok:
            head = "FAILED: " + "; ".join(self.problems)
        elif self.warnings:
            head = "Restored, with warnings: " + "; ".join(self.warnings)
        else:
            head = "Restored and checked: " + "; ".join(self.notes)
        return f"{self.church_code} from {self.backup or 'no backup'}. {head}"


# ------------------------------------------------------------ choosing

def eligible_churches():
    """Live churches with books of their own: not training copies, not archived."""
    from tenants.models import Church
    return list(Church.objects.using("control")
                .exclude(status=Church.ARCHIVED).filter(is_training=False)
                .order_by("code"))


def pick_church(code=None):
    churches = eligible_churches()
    if code:
        for church in churches:
            if church.code == code:
                return church
        raise RestoreTestError(f"No live church with the code {code!r}.")
    if not churches:
        raise RestoreTestError("There is no live church to test.")
    return random.choice(churches)


def newest_backup(church, root=None):
    """The newest backup file backup_db wrote for this church, or None."""
    from console.ops import BACKUP_ROOT
    folder = (root or BACKUP_ROOT) / church.code
    if not folder.is_dir():
        return None
    files = [p for p in folder.iterdir() if p.is_file() and p.name.startswith(
        ("treasury-backup-", "treasury-full-backup-"))]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


# ------------------------------------------------------------ scratch database

def scratch_church(church, sqlite_path=None):
    """An unsaved Church pointing at the scratch database. It counts as a
    training copy, so nothing run against it can send a message."""
    from tenants.models import Church
    if sqlite_path is not None:
        name, user, password, host = sqlite_path, "", "", ""
    else:
        name = getattr(settings, "RESTORE_TEST_DB_NAME", "")
        if not name:
            raise RestoreTestError(
                "No scratch database is set. Create an empty database (in cPanel), "
                "give the app's database user all privileges on it, and set "
                "RESTORE_TEST_DB_NAME in .env (and RESTORE_TEST_DB_USER and "
                "RESTORE_TEST_DB_PASSWORD if it has its own user).")
        user = getattr(settings, "RESTORE_TEST_DB_USER", "") or church.db_user
        password = getattr(settings, "RESTORE_TEST_DB_PASSWORD", "") or church.db_password
        host = church.db_host
    scratch = Church(code=f"{church.code}-restore-test", name=f"{church.name} (test restore)",
                     db_name=name, db_user=user, db_password=password, db_host=host,
                     db_port=church.db_port, is_training=True)
    _refuse_real_database(scratch)
    return scratch


def _refuse_real_database(scratch):
    """Never point the scratch database at a database that holds real data."""
    from django.db import connections
    from tenants.models import Church
    target = scratch.database_settings()
    if target["ENGINE"].endswith("sqlite3"):
        return
    taken = {str(connections.settings["default"].get("NAME") or "")}
    if "control" in connections.settings:
        taken.add(str(connections.settings["control"].get("NAME") or ""))
    taken |= set(Church.objects.using("control").values_list("db_name", flat=True))
    if str(target["NAME"]) in taken:
        raise RestoreTestError(
            f"RESTORE_TEST_DB_NAME is {target['NAME']}, which is a database in use. "
            "Give an empty database of its own.")


def _tables(connection):
    with connection.cursor() as cur:
        return set(connection.introspection.table_names(cur))


def _empty_scratch(connection, first=False):
    """Drop every table but the marker. On first use the database must be
    empty or already marked as ours."""
    tables = _tables(connection)
    if first and tables and MARKER_TABLE not in tables:
        raise RestoreTestError(
            f"The scratch database {connection.settings_dict['NAME']} has tables and "
            "was not used for test restores before, so it was left alone. "
            "Give an empty database.")
    qn = connection.ops.quote_name
    with connection.cursor() as cur:
        if connection.vendor == "mysql":
            cur.execute("SET FOREIGN_KEY_CHECKS=0")
        for table in sorted(tables - {MARKER_TABLE}):
            cur.execute(f"DROP TABLE IF EXISTS {qn(table)}")
        if connection.vendor == "mysql":
            cur.execute("SET FOREIGN_KEY_CHECKS=1")
        if MARKER_TABLE not in tables:
            cur.execute(f"CREATE TABLE {qn(MARKER_TABLE)} (id INTEGER PRIMARY KEY)")


def _load_sql(dump_path, db):
    from core.services.backup import (_looks_like_sql_dump, _mysql_tool,
                                      _write_mysql_defaults_file)
    ok, why = _looks_like_sql_dump(dump_path)
    if not ok:
        raise RestoreTestError(why)
    if not db["ENGINE"].endswith("mysql"):
        raise RestoreTestError("Test restores of SQL dumps need MySQL.")
    defaults = _write_mysql_defaults_file(db)
    try:
        with open(dump_path, "rb") as src:
            proc = subprocess.run([_mysql_tool("mariadb", "mysql"),
                                   f"--defaults-extra-file={defaults}", db["NAME"]],
                                  stdin=src, capture_output=True, timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RestoreTestError(f"Could not load the backup ({exc}).") from exc
    finally:
        try:
            os.unlink(defaults)
        except OSError:
            pass
    if proc.returncode != 0:
        raise RestoreTestError("Loading the backup failed: "
                               + proc.stderr.decode("utf-8", "replace")[:300])


# ------------------------------------------------------------ opening the backup

def _plain_database_file(church, path, workdir):
    """Decrypt the backup and take the database file out of a full backup.
    Returns the path of a .sqlite3 file or .sql dump inside workdir."""
    from core.services.backup import _open_full_backup, open_encrypted
    from core.services.backup_crypto import BackupKeyError
    from tenants import context
    copy = os.path.join(workdir, "backup")
    shutil.copyfile(path, copy)
    try:
        with context.use(church):   # an off-server copy's key is in its settings
            plain = open_encrypted(copy)
    except BackupKeyError as exc:
        raise RestoreTestError(f"The backup could not be opened: {exc}") from exc
    source = plain or copy
    archive = _open_full_backup(source)
    if isinstance(archive, str):
        raise RestoreTestError(archive)
    if archive is None:
        return source
    try:
        bad = archive["zip"].testzip()
        if bad:
            raise RestoreTestError(f"The backup archive is damaged ({bad} does not read back).")
        out = os.path.join(workdir, "database")
        with archive["zip"].open(archive["database"]) as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return out
    finally:
        archive["zip"].close()


# ------------------------------------------------------------ checking

def _row_counts(connection, tables):
    qn = connection.ops.quote_name
    counts = {}
    with connection.cursor() as cur:
        for table in sorted(tables):
            cur.execute(f"SELECT COUNT(*) FROM {qn(table)}")
            counts[table] = cur.fetchone()[0]
    return counts


def _figures(as_of):
    from django.db import connections
    from tenants.management.commands.books_check import snapshot
    tables = _tables(connections["default"])
    applied = set()
    if "django_migrations" in tables:
        with connections["default"].cursor() as cur:
            cur.execute("SELECT app, name FROM django_migrations")
            applied = set(cur.fetchall())
    return {"tables": tables, "applied": applied, "books": snapshot(as_of)}


def check(church, scratch, result, as_of=None):
    """Compare the restored copy with the live church."""
    from django.db import connections
    from tenants import context
    from tenants.management.commands.books_check import _last_month_end, differences
    as_of = as_of or _last_month_end()
    with context.use(church):
        live = _figures(as_of)
        live_tables = live["tables"] - {MARKER_TABLE}
        live_counts = _row_counts(connections["default"], live_tables)
    with context.use(scratch):
        copy_tables = _tables(connections["default"]) - {MARKER_TABLE}
        if "django_migrations" not in copy_tables or "core_siteconfig" not in copy_tables:
            result.problems.append("the restored copy has none of the app's tables")
            return
        copy = _figures(as_of)
        copy_counts = _row_counts(connections["default"], copy_tables & live_tables)
    newer = live["applied"] - copy["applied"]
    if newer:
        result.notes.append(f"the backup predates {len(newer)} update step(s)")
    tb_live, tb_copy = live["books"]["trial_balance"], copy["books"]["trial_balance"]
    if tb_copy["debit"] != tb_copy["credit"] and tb_live["debit"] == tb_live["credit"]:
        result.problems.append(
            f"the restored trial balance does not balance ({tb_copy['debit']} debit, "
            f"{tb_copy['credit']} credit)")
    diffs = differences(live["books"], copy["books"])
    if diffs:
        first = diffs[0][0].strip("/")
        result.warnings.append(
            f"{len(diffs)} figure(s) as at {as_of:%-d %b %Y} differ from the live books "
            f"(first: {first}); an entry backdated after the backup also explains this")
    else:
        result.notes.append(
            f"the books as at {as_of:%-d %b %Y} match: trial balance, "
            f"{len(live['books']['funds'])} fund balances and the last reconciliation")
    missing = sorted(t for t in live_tables - copy_tables
                     if live_counts.get(t) and not any(t.startswith(a + "_") for a, _ in newer))
    if missing:
        result.problems.append(f"{len(missing)} table(s) missing from the copy: "
                               + ", ".join(missing[:5]))
    emptied = sorted(t for t, n in live_counts.items()
                     if n and t in copy_counts and copy_counts[t] == 0)
    if emptied:
        result.warnings.append(f"{len(emptied)} table(s) empty in the copy but not live: "
                               + ", ".join(emptied[:5]))
    rows = sum(copy_counts.values())
    result.notes.append(f"{len(copy_tables)} tables, {rows:,} rows")


# ------------------------------------------------------------ the whole test

def run(church=None, root=None, as_of=None):
    """Test-restore one church's newest backup. Returns a Result; never raises
    for a failed test (the Result says what failed)."""
    from django.db import connections
    from tenants import context
    church = church or pick_church()
    result = Result(church_code=church.code)
    backup = newest_backup(church, root)
    if backup is None:
        result.problems.append("no backup found on the server")
        return result
    result.backup = backup.name
    age = timezone.now() - dt.datetime.fromtimestamp(backup.stat().st_mtime,
                                                     tz=dt.timezone.utc)
    if age > dt.timedelta(days=BACKUP_MAX_AGE_DAYS):
        result.problems.append(f"the newest backup is {age.days} days old")
    workdir = tempfile.mkdtemp(prefix="treasury-restore-test-")
    scratch = None
    #: set once the scratch database has passed the checks and is ours to
    #: empty; a database that was refused, or never checked, is not touched
    ours = False
    try:
        sqlite = church.database_settings()["ENGINE"].endswith("sqlite3")
        scratch = scratch_church(
            church, sqlite_path=os.path.join(workdir, "scratch.sqlite3") if sqlite else None)
        source = _plain_database_file(church, str(backup), workdir)
        if sqlite:
            from core.services.backup import _looks_like_sqlite
            ok, why = _looks_like_sqlite(source)
            if not ok:
                raise RestoreTestError(why)
            shutil.copyfile(source, scratch.db_name)
        else:
            with context.use(scratch):
                _empty_scratch(connections["default"], first=True)
            ours = True
            _load_sql(source, scratch.database_settings())
        check(church, scratch, result, as_of=as_of)
    except RestoreTestError as exc:
        result.problems.append(str(exc))
    except Exception as exc:  # noqa: BLE001 - reported, never a crash in cron
        logger.exception("Test restore of %s failed", church.code)
        result.problems.append(f"unexpected error: {exc}")
    finally:
        if ours:
            try:
                with context.use(scratch):
                    _empty_scratch(connections["default"])
            except Exception:  # noqa: BLE001
                logger.exception("Could not empty the scratch database")
                result.warnings.append("the scratch database could not be emptied")
        shutil.rmtree(workdir, ignore_errors=True)
    result.ok = not result.problems
    return result


def record(result):
    """Keep the outcome on the platform settings, for the Health page."""
    from console.models import PlatformSettings
    ps = PlatformSettings.get()
    PlatformSettings.objects.using("control").filter(pk=ps.pk).update(
        last_restore_test=timezone.now(), last_restore_test_ok=result.ok,
        last_restore_test_detail=result.summary()[:2000])
