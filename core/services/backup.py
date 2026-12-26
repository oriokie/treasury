"""Backup and full-data export.

* full_backup_archive(): the full backup — one .zip with the database
  (.sqlite3 snapshot or .sql dump) and every uploaded file; restorable through
  database_restore(), which also still takes a bare .sqlite3 / .sql file.
* full_excel_export_response(): the report sheets plus a sheet for every table
  the app keeps, for analysis or off-system archival (not restorable).
Both are treasurer-only downloads; temporary files are removed once served.
"""
import datetime as _dt
import logging
from decimal import Decimal

from django.conf import settings
from django.http import FileResponse, HttpResponse
from tenants.router import PLATFORM_APPS

logger = logging.getLogger(__name__)


def _mysql_host(db):
    """The app (PyMySQL) connects over TCP even for 'localhost'; the command-line
    dump/restore tools treat 'localhost' as a Unix socket, which can match a
    different grant and be denied even though the app authenticates fine. Force
    the same TCP host the app uses so authentication is consistent."""
    host = db.get("HOST") or "127.0.0.1"
    return "127.0.0.1" if host == "localhost" else host


def _write_mysql_defaults_file(db):
    """Write a temporary my.cnf-style [client] file carrying the app's exact
    credentials over TCP. Passing them via --defaults-extra-file is the reliable,
    documented way to authenticate the dump tool and it overrides any stray
    ~/.my.cnf that could otherwise supply the wrong user/password. Caller deletes
    the file. Returns its path."""
    import os
    import tempfile
    pw = str(db.get("PASSWORD", "")).replace("\\", "\\\\").replace('"', '\\"')
    fd = tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False)
    fd.write("[client]\n")
    fd.write(f"host={_mysql_host(db)}\n")
    fd.write(f"port={db.get('PORT') or 3306}\n")
    fd.write(f"user={db['USER']}\n")
    fd.write(f'password="{pw}"\n')
    fd.write("protocol=TCP\n")
    fd.close()
    os.chmod(fd.name, 0o600)
    return fd.name


def _mysql_tool(*names):
    """Resolve a MySQL/MariaDB command-line tool, preferring the modern MariaDB
    name (so we don't trip the 'mysqldump: Deprecated program name' notice) and
    falling back to the classic name."""
    import shutil
    for n in names:
        found = shutil.which(n)
        if found:
            return found
    return names[-1]


def default_backup_root():
    """Keep sibling installations' local backups and rotation independent.

    The usual app folder is named treasury, so its legacy location remains
    treasury_backups. A test or second installation uses its own folder name.
    TREASURY_BACKUP_DIR in .env chooses another folder, for the commands and
    for everything that reads the backups (health, the restore test, the
    off-server copy). --out still wins for a single run.
    """
    from pathlib import Path
    if settings.TREASURY_BACKUP_DIR:
        return Path(settings.TREASURY_BACKUP_DIR).expanduser()
    app = Path(settings.BASE_DIR).resolve()
    return app.parent / (app.name + "_backups")


def prepare_backup_folder(folder):
    """Create the folder a backup is about to be written to. When the app's
    user may not, say what to run instead of failing with a bare
    "Permission denied" (a second copy's folder is new, and the folder above
    it often belongs to root)."""
    import os
    import shlex
    if not folder.is_absolute():
        folder = folder.absolute()
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.access(folder, os.W_OK | os.X_OK):
            return
        reason = "it is not writable"
    except OSError as exc:
        reason = exc.strerror or str(exc)
    # the topmost folder that is missing is the one to create by hand
    missing = folder
    while not os.path.lexists(missing.parent) and missing.parent != missing:
        missing = missing.parent
    try:
        import pwd
        user = pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError):
        user = "<the app's user>"
    if os.path.lexists(missing):
        # it may hold another copy's backups: don't suggest taking it over
        fix = (f"Let the user {user} write to {missing}, or set TREASURY_BACKUP_DIR "
               f"in .env to a folder of this copy's own.")
    else:
        fix = f"As root, run: install -d -o {user} -m 700 {shlex.quote(str(missing))}"
    raise RuntimeError(f"Treasury can't write to the backup folder {folder} ({reason}). {fix}")


def church_tagged(filename):
    """In multi-church mode a backup's name carries the church code
    (treasury-backup-kws-...), so churches' backups never collide in one
    folder or one off-site store. Unchanged in single-church mode."""
    from tenants.context import current_code
    code = current_code()
    if not code:
        return filename
    for prefix in ("treasury-full-backup-", "treasury-backup-"):
        if filename.startswith(prefix):
            return f"{prefix}{code}-{filename[len(prefix):]}"
    return filename


def connection_engine():
    from django.db import connection as _conn
    return _conn.settings_dict["ENGINE"]


def web_restore_allowed(user):
    """Only an installation operator may hand an SQL dump to a DB client.

    A church administrator on a shared server does not administer the host.
    Keep recovery of shared installations outside the tenant HTTP process.
    The view also enforces the normal treasurer permission.
    """
    from tenants.context import multi_church
    if multi_church():
        return False
    return connection_engine().endswith("sqlite3") or user.is_superuser


def database_backup_bytes():
    """Produce the raw backup as (filename, bytes), independent of any HTTP
    response. Reused by the download view and the automated backup command.
    Returns (filename, data) on success or raises RuntimeError with a message."""
    import os
    import subprocess
    # the database this thread is using: the church's own in multi-church
    # mode (settings.DATABASES holds only the deployment's home database)
    from django.db import connection as _conn
    db = _conn.settings_dict
    engine = db["ENGINE"]
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    if engine.endswith("sqlite3"):
        db_path = db["NAME"]
        if db_path is None or str(db_path).startswith("file:") \
                or not os.path.exists(db_path):
            raise RuntimeError("No on-disk database to back up.")
        return church_tagged(f"treasury-backup-{stamp}.sqlite3"), _sqlite_snapshot(db_path)

    defaults_file = None
    if engine.endswith("mysql"):
        defaults_file = _write_mysql_defaults_file(db)
        # --no-tablespaces avoids needing the PROCESS privilege (shared hosting
        # users rarely have it); we drop --routines for the same reason — a church
        # database has no stored procedures.
        cmd = [_mysql_tool("mariadb-dump", "mysqldump"),
               f"--defaults-extra-file={defaults_file}",
               "--single-transaction", "--no-tablespaces", db["NAME"]]
        env = dict(os.environ)
        ext = "sql"
    elif engine.endswith("postgresql"):
        cmd = ["pg_dump", "--clean", "--if-exists", "-h", db.get("HOST") or "localhost",
               "-p", str(db.get("PORT") or "5432"),
               "-U", db["USER"], db["NAME"]]
        env = dict(os.environ, PGPASSWORD=db.get("PASSWORD", ""))
        ext = "sql"
    else:
        raise RuntimeError("Backup isn't supported for this database engine.")

    try:
        proc = subprocess.run(cmd, capture_output=True, env=env, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"Could not run the database backup tool ({e}).")
    finally:
        if defaults_file:
            try:
                os.unlink(defaults_file)
            except OSError:
                pass
    if proc.returncode != 0:
        raise RuntimeError("The database backup tool reported an error: "
                           + (proc.stderr.decode("utf-8", "replace")[:300] or "unknown"))
    return church_tagged(f"treasury-backup-{stamp}.{ext}"), proc.stdout


def _copy_sqlite_snapshot(db_path, destination):
    """Copy directly to disk, including committed pages from the WAL."""
    import os
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    source = Path(os.fsdecode(db_path)).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True)) as src, \
            closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


def _sqlite_snapshot(db_path):
    """A consistent copy of a live SQLite database, as bytes.

    Reading the file straight off disk can catch it half-way through a write,
    and misses anything still sitting in a -wal journal. SQLite's own backup
    API copies a single consistent state, page by page, while the app keeps
    running.
    """
    import os
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    try:
        _copy_sqlite_snapshot(db_path, tmp)
        with open(tmp, "rb") as fh:
            return fh.read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


FULL_BACKUP_FORMAT = "treasury-full-backup"
FULL_BACKUP_VERSION = 1


def _media_files():
    """(absolute path, path inside media/) for every uploaded file on disk:
    expense receipts, payment slips, statements, asset and loan documents,
    vendor documents, benevolent case papers, avatars."""
    import os
    from tenants.storage import church_media_root
    # this church's own folder (MEDIA_ROOT itself in single-church mode)
    root = church_media_root() if getattr(settings, "MEDIA_ROOT", None) else None
    if not root:
        return []
    root = os.fspath(root)

    def unreadable(exc):
        raise RuntimeError("Full backup could not list the uploaded files. "
                           "Check the media directory and its permissions.") from exc

    # A new church may not have uploaded anything yet. A permission or
    # traversal error, even in one subdirectory, must abort the whole copy.
    try:
        os.stat(root)
    except FileNotFoundError:
        return []
    except OSError as exc:
        unreadable(exc)
    at_media_root = os.path.realpath(root) == os.path.realpath(settings.MEDIA_ROOT)
    out = []
    for folder, _dirs, files in os.walk(root, onerror=unreadable):
        if at_media_root and folder == root and "churches" in _dirs:
            # other churches' folders are never part of this church's backup
            _dirs.remove("churches")
        for name in files:
            full = os.path.join(folder, name)
            if os.path.islink(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            out.append((full, rel))
    out.sort(key=lambda x: x[1])
    return out


def _table_counts():
    from django.apps import apps
    counts = {}
    for model in apps.get_models():
        if model.__name__.startswith("Historical") or model._meta.proxy:
            continue
        if model._meta.app_label in PLATFORM_APPS:   # platform tables, not the church's
            continue
        try:
            counts[model._meta.label] = model._base_manager.count()
        except Exception:  # noqa: BLE001
            pass
    return counts


def _secret_fields():
    """Every (model, field name) whose value is encrypted with this server's
    key. TwoFactor encrypts two ordinary fields itself."""
    from django.apps import apps
    from core.fields import EncryptedCharField, EncryptedTextField
    out = []
    for model in apps.get_models():
        meta = model._meta
        if meta.proxy or meta.app_label in PLATFORM_APPS or model.__name__.startswith("Historical"):
            continue
        out += [(model, f.name) for f in meta.concrete_fields
                if isinstance(f, (EncryptedCharField, EncryptedTextField))]
    two_factor = apps.get_model("accounts", "TwoFactor")
    out.extend((two_factor, name) for name in ("secret_enc", "recovery_codes"))
    return out


def _credentials():
    """The passwords, API keys and two-factor secrets, readable.

    In the database they are locked with this server's own key, which is lost
    with the server. An off-server copy carries them under the recovery key
    instead, so a restore on a new server leaves nobody locked out."""
    from core.fields import decrypt, is_unreadable
    out = []
    for model, name in _secret_fields():
        for pk, value in model._base_manager.values_list("pk", name):
            value = decrypt(value)
            if value and not is_unreadable(value):
                out.append([model._meta.label, pk, name, value])
    return out


def _restore_credentials(zf):
    """Lock the archive's credentials with this server's key wherever the
    restored ones cannot be read here. Returns how many were put back."""
    import json
    from core.fields import EncryptedCharField, EncryptedTextField, decrypt, encrypt, is_unreadable
    if "credentials.json" not in zf.namelist():
        return 0
    allowed = {(m._meta.label, name): m for m, name in _secret_fields()}
    done = 0
    for label, pk, name, value in json.loads(zf.read("credentials.json")):
        model = allowed.get((label, name))
        if model is None:
            continue
        try:
            rows = model._base_manager.filter(pk=pk)
            now = rows.values_list(name, flat=True).first()
            if not is_unreadable(decrypt(now)):
                continue
            own = isinstance(model._meta.get_field(name), (EncryptedCharField, EncryptedTextField))
            done += rows.update(**{name: value if own else encrypt(value)})
        except Exception:  # noqa: BLE001 - an older backup may lack the column
            logger.exception("Restore: could not put back %s.%s", label, name)
    return done


def _forget_own_run():
    """An off-server copy holds its own row, still marked as running. In the
    restored system nothing is running."""
    from core.models import OffsiteRun
    try:
        OffsiteRun.objects.filter(status__in=OffsiteRun.OPEN).delete()
    except Exception:  # noqa: BLE001 - a backup from before that table existed
        logger.info("Restore: no off-server backup history in this backup")


def full_backup_archive(include_files=True, credentials=False, folder=None):
    """The full backup: one .zip holding everything needed to bring the system
    back — the database and every uploaded file.

    The download used to be the database alone. That restores every figure,
    but not the documents behind them: the scanned receipts on expenses, the
    payment slips, imported statements, asset, loan and vendor papers, the
    benevolent case attachments. The database only remembers their names, so
    a server lost and rebuilt from that backup came back with every
    attachment link broken.

    Layout:
        manifest.json         what this is, when, which app version, row
                              counts per table, how many files
        database/<file>       the .sqlite3 snapshot or .sql dump
        media/<path>          uploaded files, at their original paths
        README.txt            how to restore it

    ``credentials`` adds credentials.json (see _credentials). Only for an
    archive that is encrypted before it goes anywhere: the plain download must
    never hold readable passwords. ``folder`` is where the file is made.

    Returns (filename, path to a temporary file); the caller deletes it.
    Raises RuntimeError like database_backup_bytes().
    """
    import json
    import os
    import tempfile
    import zipfile
    from core.version import get_version

    db_name, db_data = database_backup_bytes()
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    files = _media_files() if include_files else []

    fd, tmp = tempfile.mkstemp(suffix=".zip", dir=folder)
    os.close(fd)
    total_bytes = 0
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            zf.writestr(f"database/{db_name}", db_data)
            written = 0
            for full, rel in files:
                try:
                    zf.write(full, f"media/{rel}")
                    total_bytes += os.path.getsize(full)
                    written += 1
                except OSError:
                    # A file-bearing backup is only successful if it carries
                    # every listed file. Otherwise offsite verification and
                    # rotation could report a good copy while losing evidence.
                    raise RuntimeError(f"Full backup could not read media/{rel}.") from None
            manifest = {
                "format": FULL_BACKUP_FORMAT,
                "format_version": FULL_BACKUP_VERSION,
                "created_at": _dt.datetime.now().isoformat(timespec="seconds"),
                "app_version": get_version(),
                "database": {
                    "engine": connection_engine().rsplit(".", 1)[-1],
                    "file": f"database/{db_name}",
                    "bytes": len(db_data),
                },
                "files": {"included": include_files, "count": written,
                          "bytes": total_bytes},
                "tables": _table_counts(),
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            if credentials:
                zf.writestr("credentials.json", json.dumps(_credentials()))
            zf.writestr("README.txt", _FULL_BACKUP_README.format(
                created=manifest["created_at"], version=manifest["app_version"],
                db=db_name, count=written))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return church_tagged(f"treasury-full-backup-{stamp}.zip"), tmp


_FULL_BACKUP_README = """Treasury full backup
====================

Taken {created} on app version {version}.

  database/{db}   the complete database
  media/          {count} uploaded file(s): receipts, payment slips,
                  statements, asset/loan/vendor documents, case papers

To restore: Settings -> Setup -> Restore from backup, choose this .zip file
and type RESTORE. The app keeps a safety copy of the current database first.
The database and the files are restored together.

Keep this file somewhere safe: it holds all of the church's financial records.
"""


def full_backup_bytes(include_files=True):
    """(filename, bytes) of the full backup archive, for callers that need the
    whole thing in hand (encryption for the nightly copy and off-site upload)."""
    import os
    filename, path = full_backup_archive(include_files=include_files)
    try:
        with open(path, "rb") as fh:
            return filename, fh.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def database_backup_response():
    """Download the full backup: a .zip of the database (a .sqlite3 snapshot,
    or a .sql dump from mysqldump / pg_dump) together with every uploaded file.
    See full_backup_archive().

    For MySQL/Postgres the dump tool must be installed and on PATH (it is on a
    standard cPanel/WHM server). The Excel data export is always available as a
    fallback regardless of engine.
    """
    import os
    try:
        filename, path = full_backup_archive()
    except RuntimeError as e:
        return HttpResponse(f"{e} The Excel data export is available as an "
                            f"alternative.", content_type="text/plain")
    fh = open(path, "rb")
    # The temp file is unlinked straight away; the open handle keeps its data
    # readable until the response has finished streaming it (POSIX). On a
    # platform that refuses, it is left for the OS temp cleaner.
    try:
        os.unlink(path)
    except OSError:
        pass
    return FileResponse(fh, as_attachment=True, filename=filename,
                        content_type="application/zip")


def full_excel_export_response(year=None):
    """A complete, meaningful financial workbook as at the download date.

    Sheets:
      • Summary       — period, opening cash position, grand totals
      • Fund Balances — every fund: opening (B/F), receipts, operating expenses,
                        remittances, transfers, closing balance + grand totals
      • Trust Funds   — per trust fund: collected, remitted, still to remit
      • Income by Channel — bank / cash / envelope with counts
      • Cash Book     — every receipt and payment in date order with running balance
      • Members, Transactions, Expenses, Departments, Reconciliations — raw tables
    Figures cover the current year to the download date unless `year` is given.
    """
    import re
    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from giving.models import Transaction
    from cashbook.models import Expense
    from members.models import Member
    from departments.models import Department
    from reports.services import balances
    from core.models import SiteConfig

    today = _dt.date.today()
    y = year or today.year
    start = _dt.date(y, 1, 1)
    end = today if today.year == y else _dt.date(y, 12, 31)
    cfg = SiteConfig.get()

    # Write-only: rows stream to disk instead of living in memory as cell
    # objects. The workbook now carries every table the app keeps, and on a
    # church with years of M-Pesa receipts that is millions of cells — more
    # than a shared-hosting worker can hold the ordinary way.
    wb = openpyxl.Workbook(write_only=True)

    HEAD_FILL = PatternFill("solid", fgColor="1F5F4F")
    HEAD_FONT = Font(bold=True, color="FFFFFF")
    TITLE_FONT = Font(bold=True, size=14, color="1F5F4F")
    TOTAL_FONT = Font(bold=True)
    NOTE_FONT = Font(italic=True, size=9, color="666666")
    LINK_FONT = Font(color="0563C1", underline="single")
    MONEY = "#,##0.00"

    # The first sheet, filled in last: a list of every sheet with what it
    # holds and how many rows, linked, so a 150-sheet workbook can be found
    # around in.
    contents_ws = wb.create_sheet("Contents")
    contents = []   # (sheet name, section, description, rows)
    used_names = {"contents"}
    section = ["Reports"]

    def _name(name):
        base = re.sub(r"[\\/*?:\[\]]", "-", name)[:31]
        cand, n = base, 2
        while cand.lower() in used_names:
            suffix = f" ({n})"
            cand = base[:31 - len(suffix)] + suffix
            n += 1
        used_names.add(cand.lower())
        return cand

    def _cell(ws, value, font=None, fill=None, fmt=None):
        c = WriteOnlyCell(ws, value=value)
        if font:
            c.font = font
        if fill:
            c.fill = fill
        if fmt:
            c.number_format = fmt
        return c

    def _text(ws, value):
        """Text that starts with "=" kept as text. openpyxl would otherwise
        write it as a formula, so a member's portal message or a statement
        narration could be evaluated (or pull in an external link) when the
        workbook is opened."""
        c = WriteOnlyCell(ws, value=value)
        c.data_type = "s"
        return c

    def _creators(model):
        """Audit-only map pk -> username of whoever first created the row, read
        from simple-history's create record. Deliberately NOT shown in the UI or
        any on-screen report — it exists only in this backup workbook so an
        auditor can see who entered each record. One query per table."""
        try:
            return {h["id"]: (h["history_user__username"] or "")
                    for h in model.history.filter(history_type="+")
                    .values("id", "history_user__username")}
        except Exception:
            return {}

    def _sheet(name, header, rows, title=None, money_cols=(), total_row=None,
               description=None, sample=None):
        """One sheet. `rows` may be a list or a generator; widths are judged
        from `sample` (or the first rows of a list) because a write-only sheet
        must have its columns set before the first row goes in."""
        ws = wb.create_sheet(_name(name))
        if sample is None:
            sample = rows[:60] if isinstance(rows, list) else []
        for ci, h in enumerate(header, 1):
            width = max([len(str(h)) + 2, 10]
                        + [len(str(r[ci - 1] if ci - 1 < len(r) else "")) + 2
                           for r in sample])
            ws.column_dimensions[get_column_letter(ci)].width = min(width, 48)
        hr = 4 if title else 1
        ws.freeze_panes = f"A{hr + 1}"
        if title:
            ws.append([_cell(ws, title, TITLE_FONT)])
            ws.append([_cell(ws, f"{cfg.church_name} · as at {today:%d %b %Y}",
                             NOTE_FONT)])
            ws.append([])
        ws.append([_cell(ws, h, HEAD_FONT, HEAD_FILL) for h in header])
        money = set(money_cols)
        count = 0
        for row in rows:
            ws.append([_cell(ws, v, fmt=MONEY)
                       if ci in money and isinstance(v, (int, float))
                       and not isinstance(v, bool)
                       else _text(ws, v) if isinstance(v, str) and v[:1] == "="
                       else v
                       for ci, v in enumerate(row, 1)])
            count += 1
        if total_row:
            ws.append([_cell(ws, v, TOTAL_FONT,
                             fmt=MONEY if ci in money and isinstance(v, (int, float))
                             else None)
                       for ci, v in enumerate(total_row, 1)])
        contents.append((ws.title, section[0], description or title or name, count))
        return ws

    def _optional(label, build):
        """Run one sheet builder. A sheet that cannot be built is logged and
        named on the Contents sheet, never silently dropped: a backup that
        leaves something out without saying so is how the Pledges sheet went
        missing from every export for months."""
        try:
            build()
        except Exception:  # noqa: BLE001
            logger.exception("Data export: could not build the %s sheet", label)
            contents.append(("", section[0],
                             f"{label} — could not be exported (see the server "
                             f"log); the same records are in the data tables "
                             f"below and in the full backup.", None))

    # ---- Fund Balances (the master accounting picture) --------------------
    rows = balances.department_summary(start, end)
    t = balances.totals(rows)
    fb = []
    for row in rows:
        d = row["department"]
        fb.append([
            d.name, "Trust" if row["is_trust"] else "Local",
            float(row["opening"]), float(row["receipts"]),
            float(row.get("expenses_operating", row["expenses"])),
            float(row.get("remittances", 0)),
            float(row.get("net_transfer", 0)), float(row["closing"]),
        ])
    fb.sort(key=lambda x: (x[1], x[0]))
    _sheet("Fund Balances",
           ["Fund", "Type", "Opening (B/F)", "Receipts", "Operating expenses",
            "Remittances", "Net transfers", "Closing balance"],
           fb,
           title=f"Fund balances — {start:%d %b %Y} to {end:%d %b %Y}",
           money_cols=(3, 4, 5, 6, 7, 8),
           total_row=["TOTAL", "", float(t["opening"]), float(t["receipts"]),
                      float(t["expenses_operating"]), float(t["remittances"]),
                      0.0, float(t["closing"])])

    # ---- Summary ----------------------------------------------------------
    trust_rows = balances.trust_summary(start, end)
    to_remit = sum((tr["to_remit"] for tr in trust_rows), Decimal(0))
    trust_unreceipted = sum((tr["unreceipted"] for tr in trust_rows), Decimal(0))
    _sheet("Summary",
           ["Item", "Amount"],
           [["Reporting period", f"{start:%d %b %Y} – {end:%d %b %Y}"],
            ["Original bank balance at setup", float(cfg.opening_bank_balance)],
            ["Original cash on hand at setup", float(cfg.opening_cash_on_hand)],
            ["Original unremitted trust at setup", float(cfg.opening_unremitted_trust)],
            ["Opening fund balances (sum)", float(t["opening"])],
            ["Total receipts (period)", float(t["receipts"])],
            ["Total operating expenses (period)", float(t["expenses_operating"])],
            ["Total trust remittances (period)", float(t["remittances"])],
            ["Trust outstanding to remit (receipted)", float(to_remit)],
            ["Trust unreceipted (pending receipting)", float(trust_unreceipted)],
            ["Closing fund balances (sum)", float(t["closing"])]],
           title="Financial summary", money_cols=(2,))

    # ---- Trust Funds ------------------------------------------------------
    _sheet("Trust Funds",
           ["Trust fund", "Collected", "Remitted", "Outstanding to remit (receipted)",
            "Unreceipted (pending)", "Total liability"],
           [[tr["department"].name, float(tr["collected"]),
             float(tr["remitted"]), float(tr["to_remit"]),
             float(tr["unreceipted"]), float(tr["total_liability"])]
            for tr in trust_rows],
           title="Trust fund remittance schedule",
           money_cols=(2, 3, 4, 5, 6),
           total_row=["TOTAL",
                      float(sum((tr["collected"] for tr in trust_rows), Decimal(0))),
                      float(sum((tr["remitted"] for tr in trust_rows), Decimal(0))),
                      float(to_remit), float(trust_unreceipted),
                      float(sum((tr["total_liability"] for tr in trust_rows), Decimal(0)))])

    # ---- Income by Channel ------------------------------------------------
    chan = balances.income_by_channel(start, end)
    _sheet("Income by Channel",
           ["Channel", "Amount", "Count"],
           [[c["channel"], float(c["total"] or 0), c["count"]] for c in chan],
           title="Income by channel", money_cols=(2,))

    # ---- Cash Book (receipts & payments with running balance) -------------
    # Share the dated opening, movement eligibility and Decimal running
    # balance with the cash book on screen. Convert only at the Excel edge.
    from reports.services.cash_reports import cash_book
    book = cash_book(start, end, member_names=True)
    cashbook = [[r["date"].isoformat(), r["desc"], r["fund"],
                 float(r["credit"] or 0), float(r["debit"] or 0), float(r["balance"])]
                for r in book["entries"]]
    _sheet("Cash Book",
           ["Date", "Description", "Fund", "Receipt", "Payment", "Balance"],
           cashbook, title="Cash book", money_cols=(4, 5, 6))

    # ---- Raw tables -------------------------------------------------------
    _dcre = _creators(Department)
    _sheet("Departments",
           ["ID", "Name", "Type", "Category", "Trust", "Opening balance", "Created by"],
           [[d.id, d.name, d.fund_type, d.category, "Y" if d.is_trust else "",
             float(d.opening_balance or 0), _dcre.get(d.id, "")]
            for d in Department.objects.all().order_by("name")],
           money_cols=(6,))

    _mcre = _creators(Member)
    _sheet("Members",
           ["ID", "Name", "Primary phone", "All phones", "Group", "Source", "Active",
            "Created by"],
           [[m.id, m.name, m.receipt_phone or "",
             ", ".join(m.phones.values_list("number", flat=True)) or (m.phone or ""),
             m.group or "", m.get_source_display(), "Y" if m.active else "",
             _mcre.get(m.id, "")]
            for m in Member.objects.all().order_by("name")])

    _tcre = _creators(Transaction)
    _sheet("Transactions",
           ["ID", "Date", "Channel", "Direction", "Amount", "Fund", "Dev group",
            "Member / payer", "Reference", "M-Pesa ref", "Status", "Confirmed",
            "Excluded from income", "Created by"],
           [[t2.id, t2.date.isoformat(), t2.channel, t2.direction, float(t2.amount),
             t2.department.name if t2.department_id else "",
             t2.dev_group.number if t2.dev_group_id else "",
             t2.member.name if t2.member_id else (t2.payer_name or ""),
             t2.reference or "", t2.mpesa_ref or "", t2.allocation_status,
             "Y" if t2.confirmed else "", "Y" if t2.excluded_from_income else "",
             _tcre.get(t2.id, "")]
            for t2 in Transaction.objects.select_related(
                "department", "dev_group", "member").order_by("date")],
           money_cols=(5,))

    _xcre = _creators(Expense)
    _sheet("Expenses",
           ["ID", "Date", "Fund", "Description", "Amount", "Category", "Method",
            "Status", "Claimant", "Voucher", "Recorded by", "Created by"],
           [[x.id, x.date.isoformat(), x.department.name if x.department_id else "",
             x.description, float(x.amount), x.get_category_display(),
             x.method, x.get_status_display(), x.claimant or "",
             x.voucher_no or "", x.recorded_by.username if x.recorded_by_id else "",
             _xcre.get(x.id, "")]
            for x in Expense.objects.select_related(
                "department", "recorded_by").order_by("date")],
           money_cols=(5,))

    def _build():
        from statements.models import BankReconciliation
        _rcre = _creators(BankReconciliation)
        _sheet("Reconciliations",
               ["ID", "Statement date", "Bank balance", "Book balance", "Difference",
                "Reconciled", "Created by"],
               [[r.id, r.statement_date.isoformat(), float(r.bank_balance),
                 float(r.book_balance or 0), float(r.difference or 0),
                 "Y" if r.is_reconciled else "", _rcre.get(r.id, "")]
                for r in BankReconciliation.objects.order_by("statement_date")],
               money_cols=(3, 4, 5))
    _optional("Reconciliations", _build)

    # ---- Payment instruments (cheques / EFT / RTGS / M-Pesa) --------------
    def _build():
        from cashbook.models import PaymentInstrument
        _sheet("Payments",
               ["ID", "Method", "Number / ref", "Payee", "Amount", "Bank account",
                "Date issued", "Date cleared", "Status", "Settles", "Source ID"],
               [[p.id, p.get_method_display(), p.instrument_number or "",
                 p.payee or "", float(p.amount),
                 str(p.bank_account) if p.bank_account_id else "",
                 p.date_issued.isoformat() if p.date_issued else "",
                 p.date_cleared.isoformat() if p.date_cleared else "",
                 p.get_status_display(), p.get_source_kind_display(),
                 p.expense_id or p.remittance_batch_id or p.refund_id
                 or p.transfer_id or ""]
                for p in PaymentInstrument.objects.select_related(
                    "bank_account").order_by("date_issued", "id")],
               title="Payment register", money_cols=(5,))
    _optional("Payments", _build)

    # ---- Staff advances ---------------------------------------------------
    def _build():
        from cashbook.models import StaffAdvance
        _sheet("Staff Advances",
               ["ID", "Staff", "Fund", "Amount", "Date issued", "Method",
                "From petty cash", "Purpose", "Status", "Reference", "Issued by"],
               [[a.id, a.staff_name,
                 a.department.name if a.department_id else "",
                 float(a.amount), a.date_issued.isoformat(), a.method,
                 "Y" if a.from_petty_cash else "", a.purpose or "",
                 a.get_status_display(), a.reference or "",
                 a.issued_by.username if a.issued_by_id else ""]
                for a in StaffAdvance.objects.select_related(
                    "department", "issued_by").order_by("date_issued", "id")],
               title="Staff advances", money_cols=(4,))
    _optional("Staff Advances", _build)

    # ---- Remittance batches ----------------------------------------------
    def _build():
        from cashbook.models import RemittanceBatch
        _sheet("Remittances",
               ["Batch", "Date", "Period start", "Period end", "Amount",
                "Status", "Settlement", "Created by"],
               [[b.batch_number, b.date.isoformat() if b.date else "",
                 b.period_start.isoformat() if b.period_start else "",
                 b.period_end.isoformat() if b.period_end else "",
                 float(b.total_amount), b.get_status_display(),
                 b.settlement_label or "",
                 b.created_by.username if b.created_by_id else ""]
                for b in RemittanceBatch.objects.select_related(
                    "created_by", "payment").order_by("-created_at")],
               title="Conference remittance batches", money_cols=(5,))
    _optional("Remittances", _build)

    # ---- Fund transfers ---------------------------------------------------
    def _build():
        from cashbook.models import FundTransfer
        _sheet("Fund Transfers",
               ["ID", "Date", "From fund", "To fund", "Amount", "Reason",
                "Reversed", "Recorded by"],
               [[t3.id, t3.date.isoformat(),
                 t3.source.name if t3.source_id else "",
                 t3.destination.name if t3.destination_id else "",
                 float(t3.amount), t3.reason or "",
                 "Y" if t3.is_reversed else "",
                 t3.recorded_by.username if t3.recorded_by_id else ""]
                for t3 in FundTransfer.objects.select_related(
                    "source", "destination", "recorded_by").order_by("date")],
               title="Inter-fund transfers", money_cols=(5,))
    _optional("Fund Transfers", _build)

    # ---- Payables & accruals ---------------------------------------------
    def _build():
        from cashbook.models import Payable, Accrual
        _sheet("Payables",
               ["ID", "Vendor", "Fund", "Description", "Amount", "Due date",
                "Settled"],
               [[p.id, getattr(p, "vendor", "") or "",
                 p.department.name if p.department_id else "", p.description or "",
                 float(p.amount), p.due_date.isoformat() if p.due_date else "",
                 "Y" if p.settled else ""]
                for p in Payable.objects.select_related("department").order_by("due_date")],
               title="Payables (money owed)", money_cols=(5,))
        _sheet("Accruals",
               ["ID", "Fund", "Description", "Amount", "Date", "Settled"],
               [[a.id, a.department.name if a.department_id else "",
                 a.description or "", float(a.amount),
                 a.date.isoformat() if a.date else "",
                 "Y" if a.settled else ""]
                for a in Accrual.objects.select_related("department").order_by("id")],
               title="Accruals", money_cols=(4,))
    _optional("Payables", _build)

    # ---- Pledges ----------------------------------------------------------
    def _build():
        from pledges.models import Pledge
        # This sheet read `pl.pledger_name`, which Pledge has never had, so it
        # raised on the first row and the old blanket `except: pass` dropped
        # it from every export without a word.
        _sheet("Pledges",
               ["ID", "Member", "Campaign", "Amount pledged", "Paid",
                "Outstanding", "Status", "Frequency", "Start", "End", "Note"],
               [[pl.id, pl.member.name if pl.member_id else "",
                 pl.campaign.name if pl.campaign_id else "",
                 float(pl.amount), float(pl.paid or 0), float(pl.outstanding or 0),
                 pl.get_status_display(), pl.get_frequency_display(),
                 pl.start_date.isoformat() if pl.start_date else "",
                 pl.end_date.isoformat() if pl.end_date else "", pl.note or ""]
                for pl in Pledge.objects.select_related("member", "campaign")
                .order_by("id")],
               title="Pledges", money_cols=(4, 5, 6))
    _optional("Pledges", _build)

    # ---- Fixed assets -----------------------------------------------------
    def _build():
        from assets.models import FixedAsset
        _sheet("Fixed Assets",
               ["ID", "Name", "Category", "Acquired", "Cost",
                "Net book value", "Disposed"],
               [[a.id, a.name, getattr(a, "category", "") or "",
                 a.acquired_on.isoformat() if a.acquired_on else "",
                 float(getattr(a, "cost", 0) or 0),
                 float(a.net_book_value(today)), "Y" if a.disposed else ""]
                for a in FixedAsset.objects.order_by("name")],
               title="Fixed assets register", money_cols=(5, 6))
    _optional("Fixed Assets", _build)

    # ---- Petty cash top-ups ----------------------------------------------
    def _build():
        from cashbook.models import PettyCashTopUp
        _sheet("Petty Cash Top-ups",
               ["ID", "Date", "Amount", "Note", "Recorded by"],
               [[t4.id, t4.date.isoformat(), float(t4.amount),
                 getattr(t4, "note", "") or "",
                 t4.recorded_by.username if t4.recorded_by_id else ""]
                for t4 in PettyCashTopUp.objects.select_related(
                    "recorded_by").order_by("date")],
               title="Petty cash top-ups", money_cols=(3,))
    _optional("Petty Cash Top-ups", _build)

    # ---- Petty cash deposited to bank (float → bank) ---------------------
    def _build():
        from cashbook.models import PettyCashBankDeposit
        _sheet("Petty Cash Bank Deposits",
               ["ID", "Date", "Amount", "Note", "Bank txn", "Recorded by"],
               [[d.id, d.date.isoformat(), float(d.amount),
                 getattr(d, "note", "") or "",
                 d.bank_transaction_id or "",
                 d.recorded_by.username if d.recorded_by_id else ""]
                for d in PettyCashBankDeposit.objects.select_related(
                    "recorded_by").order_by("date")],
               title="Petty cash deposited to bank", money_cols=(3,))
    _optional("Petty Cash Bank Deposits", _build)

    # ---- Benevolent scheme -------------------------------------------------
    # The benevolent module holds the church's welfare obligations — who is
    # covered, who their household is, what has been paid in and what has been
    # paid out. A data export that omits it is not a copy of the church's
    # records, and it is the part least reconstructible from the bank statement:
    # a levy is just an amount until you know which case it settled.
    def _build():
        from benevolent.models import (BenevolentCase, BenevolentContribution,
                                       BenevolentScheme, SchemeDependant,
                                       SchemeMembership)
        _sheet("Benevolent Schemes",
               ["ID", "Code", "Name", "Status", "Fund"],
               [[sc.id, sc.code, sc.name, sc.get_status_display(),
                 sc.fund.name if sc.fund_id else ""]
                for sc in BenevolentScheme.objects.select_related("fund")
                .order_by("code")],
               title="Benevolent schemes")

        _sheet("Benevolent Members",
               ["ID", "Number", "Scheme", "Member", "Phone", "Joined", "Status",
                "Standing", "Type", "Household", "Registration fee paid",
                "Died on", "Left on"],
               [[m.id, m.number, m.scheme.code, m.member.name,
                 m.member.phone or "", m.joined_on.isoformat() if m.joined_on else "",
                 m.get_status_display(), m.get_standing_display(),
                 m.get_registration_type_display(), m.household_name or "",
                 "Yes" if m.registration_fee_paid else "No",
                 m.died_on.isoformat() if m.died_on else "",
                 m.left_on.isoformat() if m.left_on else ""]
                for m in SchemeMembership.objects
                .select_related("scheme", "member")
                .order_by("scheme__code", "member__name")],
               title="Benevolent memberships")

        # Living dependants and departed ones both, with the date: who was
        # covered when is the question a past claim is judged on.
        _sheet("Benevolent Dependants",
               ["Membership", "Member", "Dependant", "Relationship", "Phone",
                "Date of birth", "Registered", "Active", "Died on"],
               [[d.membership.number, d.membership.member.name, d.display_name,
                 d.get_relationship_display(), d.phone or "",
                 d.date_of_birth.isoformat() if d.date_of_birth else "",
                 d.registered_on.isoformat() if d.registered_on else "",
                 "Yes" if d.active else "No",
                 d.died_on.isoformat() if d.died_on else ""]
                for d in SchemeDependant.objects
                .select_related("membership__member", "member")
                .order_by("membership__number", "relationship")],
               title="Benevolent dependants")

        _sheet("Benevolent Cases",
               ["ID", "Number", "Scheme", "Member", "Event", "Event date",
                "Status", "Beneficiary"],
               [[c5.id, c5.number, c5.scheme.code,
                 c5.membership.member.name if c5.membership_id else "",
                 c5.event_type.name if c5.event_type_id else "",
                 c5.event_date.isoformat() if c5.event_date else "",
                 c5.get_status_display(), c5.beneficiary_display]
                for c5 in BenevolentCase.objects
                .select_related("scheme", "membership__member", "event_type")
                .order_by("-event_date")],
               title="Benevolent cases")

        _sheet("Benevolent Contributions",
               ["Date", "Scheme", "Member", "Kind", "Period", "Case", "Amount",
                "Automatic", "Reversed", "Note"],
               [[cb.date.isoformat() if cb.date else "", cb.scheme.code,
                 cb.membership.member.name if cb.membership_id else cb.payer_name,
                 cb.get_kind_display(), cb.period_label or "",
                 cb.case.number if cb.case_id else "", float(cb.amount or 0),
                 "Yes" if cb.allocated_automatically else "No",
                 cb.reversed_at.date().isoformat() if cb.reversed_at else "",
                 cb.note or ""]
                for cb in BenevolentContribution.objects
                .select_related("scheme", "membership__member", "case",
                                "transaction")
                .order_by("-id")[:20000]],
               title="Benevolent contributions", money_cols=(7,))
    _optional("Benevolent scheme", _build)

    # ---- Envelopes, one sheet per month, as the counting schedule ----------
    # Laid out the way the envelope sheet is worked on and downloaded: a row per
    # contributor, a column per fund, a total down each. A flat list of lines
    # would hold the same numbers but could not be checked against the paper it
    # came from, which is the only reason anybody opens this.
    def _build():
        from envelopes.models import Envelope
        from collections import OrderedDict
        envs = list(Envelope.objects
                    .select_related("member")
                    .prefetch_related("lines__department")
                    .order_by("date", "receipt_no"))
        months = OrderedDict()
        for e in envs:
            months.setdefault(e.date.strftime("%Y-%m"), []).append(e)
        for month, rows_for_month in months.items():
            funds = []
            for e in rows_for_month:
                for ln in e.lines.all():
                    label = ln.department.name if ln.department_id else "Unallocated"
                    if label not in funds:
                        funds.append(label)
                        
            funds.sort()
            header = ["No", "Date", "Contributor Name", "Phone", "Receipt No",
                      "Channel"] + funds + ["Total"]
            body, totals = [], {f: 0.0 for f in funds}
            for n, e in enumerate(rows_for_month, start=1):
                by_fund = {f: 0.0 for f in funds}
                for ln in e.lines.all():
                    label = ln.department.name if ln.department_id else "Unallocated"
                    by_fund[label] = by_fund.get(label, 0.0) + float(ln.amount or 0)
                for f in funds:
                    totals[f] += by_fund[f]
                body.append([n, e.date.isoformat(),
                             (e.member.name if e.member_id else e.contributor_name) or "",
                             (e.member.phone if e.member_id else "") or "",
                             e.receipt_no or "", e.get_channel_display()]
                            + [by_fund[f] for f in funds]
                            + [float(e.total or 0)])
            grand = sum(totals.values())
            _sheet(f"Envelopes {month}", header, body,
                   title=f"Envelope schedule · {month}",
                   money_cols=tuple(range(7, 7 + len(funds) + 1)),
                   total_row=["", "", "Total", "", "", ""]
                             + [totals[f] for f in funds] + [grand])
    _optional("Envelopes", _build)

    # ---- Every table, as stored ------------------------------------------
    # The sheets above are the treasurer's views of the books. These are the
    # books themselves: one sheet per table the app keeps, every row, every
    # field (secrets excepted), so nothing the app records is missing from
    # this file — including features added after this was written.
    from core.services import excel_tables
    section[0] = "Data tables"
    labels = excel_tables._Labels()
    for model in excel_tables.exported_models():
        app_name, plural = excel_tables.describe(model)

        def _build(model=model, app_name=app_name, plural=plural):
            header, money, rows = excel_tables.table_rows(model, labels)
            _sheet(f"Data · {plural}", header, rows, money_cols=money,
                   description=f"{app_name} · {plural}",
                   sample=[])
        _optional(f"{app_name} · {plural}", _build)

    # ---- Contents (first sheet) --------------------------------------------
    from core.version import get_version
    ws = contents_ws
    for col, width in (("A", 34), ("B", 14), ("C", 70), ("D", 10)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A6"
    ws.append([_cell(ws, "Treasury data export", TITLE_FONT)])
    ws.append([_cell(ws, f"{cfg.church_name} · generated {today:%d %b %Y} · "
                         f"app version {get_version()} · report figures cover "
                         f"{start:%d %b %Y} to {end:%d %b %Y}", NOTE_FONT)])
    ws.append([_cell(ws, "Report sheets come first, then a sheet for every table "
                         "the app keeps (named “Data · …”). Passwords, API keys and "
                         "other secrets are left out. This file is for reading "
                         "and archiving; to restore the system use the full "
                         "backup.", NOTE_FONT)])
    ws.append([])
    ws.append([_cell(ws, h, HEAD_FONT, HEAD_FILL)
               for h in ("Sheet", "Section", "What it holds", "Rows")])
    for name, sec, desc, count in contents:
        first = _cell(ws, name or "—")
        if name:
            first.hyperlink = f"#'{name}'!A1"
            first.font = LINK_FONT
        ws.append([first, sec, desc, count])

    import io
    buf = io.BytesIO()
    wb.save(buf)
    stamp = today.strftime("%Y%m%d")
    resp = HttpResponse(
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="treasury-data-{stamp}.xlsx"'
    return resp


SQLITE_MAGIC = b"SQLite format 3\x00"


def _looks_like_sqlite(path):
    """Is this actually a SQLite database? Returns (ok, why_not).

    Restore copies the uploaded file straight over the live database. Without
    this, uploading the wrong file — a spreadsheet, a PDF, a SQL dump meant for
    a different engine — would destroy the church's data and only announce
    itself the next time somebody opened a page. The safety copy taken a moment
    later is no help if nobody realises anything happened.
    """
    import os
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False, "The uploaded file could not be read."
    if head != SQLITE_MAGIC:
        return False, (
            "That file is not a SQLite database, so it has not been restored "
            "and your data is untouched. A full backup of this system "
            "downloads as a .zip file (older backups as .sqlite3) — check you "
            "are uploading that rather than a spreadsheet export or a dump "
            "from a different kind of database.")
    if os.path.getsize(path) < 4096:
        return False, ("That file is a SQLite database but far too small to be "
                       "this system's — nothing has been restored.")
    # The magic number alone is not proof of a readable database; a
    # corrupted or unrelated SQLite file must not replace the live books.
    import sqlite3
    from pathlib import Path
    try:
        src = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            intact = src.execute("PRAGMA quick_check").fetchall() == [("ok",)]
            tables = {r[0] for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            src.close()
    except sqlite3.Error:
        return False, "That SQLite backup is damaged. Your data is untouched."
    if not intact:
        return False, "That SQLite backup is damaged. Your data is untouched."
    if not {"django_migrations", "core_siteconfig", "giving_transaction"} <= tables:
        return False, ("That SQLite file is not a Treasury database. "
                       "Your data is untouched.")
    return True, ""


def _looks_like_sql_dump(path):
    """Is this a text SQL dump rather than a binary file? Returns (ok, why_not)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False, "The uploaded file could not be read."
    if head.startswith(SQLITE_MAGIC):
        return False, (
            "That is a SQLite backup, but this system runs on a different "
            "database, so it cannot be loaded directly. Nothing has been "
            "changed. Restore a dump taken from this system instead.")
    if b"\x00" in head:
        return False, ("That file is not a readable SQL dump, so nothing has "
                       "been restored and your data is untouched.")
    return True, ""


def open_encrypted(path, recovery_key=""):
    """If ``path`` is an encrypted backup, decrypt it and return the path of
    the plain file (the caller deletes it); None if it is not encrypted.
    Raises BackupKeyError with a message for the user.

    Two kinds exist: off-server copies, opened with the church's recovery key,
    and the nightly files backup_db writes on the server, opened with the
    server's own key."""
    import base64
    import os
    from core.fields import decrypt, is_unreadable
    from core.models import OffsiteBackup
    from core.services.backup_crypto import (BackupKeyError, decrypt_file,
                                             is_encrypted_backup, open_private)
    out = path + ".plain"
    try:
        if is_encrypted_backup(path):
            typed = (recovery_key or "").strip()
            if not typed:
                cfg = OffsiteBackup.objects.filter(pk=1).first()
                typed = cfg.recovery_key if cfg and not is_unreadable(cfg.recovery_key) else ""
            if not typed:
                raise BackupKeyError("Enter the recovery key that belongs to this backup.")
            decrypt_file(path, out, typed)
            return out
        with open(path, "rb") as fh:
            if fh.read(5) != b"enc1:":
                return None
            fh.seek(0)
            text = decrypt(fh.read().decode("ascii", "replace").strip())
        if is_unreadable(text):
            raise BackupKeyError(
                "That backup was encrypted with another server's key, so it can only be "
                "opened there. Nothing has been changed.")
        with open_private(out) as fh:
            fh.write(base64.b64decode(text))
        return out
    except Exception:
        try:
            os.unlink(out)
        except OSError:
            pass
        raise


def database_restore(uploaded_file, recovery_key=""):
    """Restore the database from an uploaded backup. Returns (ok, message).

    Accepts the full backup .zip (database + uploaded files) as well as a bare
    .sqlite3 snapshot or .sql dump from before the full backup existed, each
    also in its encrypted (.enc) form.

    SAFETY: takes a fresh backup of the CURRENT database first (so a bad restore
    is itself reversible), then loads the uploaded file. SQLite restores by
    replacing the file; MySQL/Postgres restore by piping the SQL dump through the
    client. This is a destructive, treasurer-only operation guarded by an
    explicit confirmation in the view.
    """
    import os
    import shutil
    import subprocess
    import tempfile
    import datetime as _dt
    from django.conf import settings
    from django.db import connection

    # the database this thread is using: the church's own in multi-church
    # mode (settings.DATABASES holds only the deployment's home database)
    from django.db import connection as _conn
    db = _conn.settings_dict
    engine = db["ENGINE"]
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    # read upload to a temp file
    suffix = ".sqlite3" if engine.endswith("sqlite3") else ".sql"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    archive = None
    source, plain = tmp.name, None
    from core.services.backup_crypto import BackupKeyError, open_private
    try:
        for chunk in uploaded_file.chunks():
            tmp.write(chunk)
        tmp.close()
        plain = open_encrypted(tmp.name, recovery_key)
        source = plain or tmp.name

        # A full backup (.zip): take the database out of it and restore that
        # through the same checks as a bare file; its uploaded files follow
        # once the database is safely in.
        archive = _open_full_backup(source)
        if isinstance(archive, str):
            return False, archive
        if archive is not None:
            # Read every member through its checksum before anything live is
            # touched: a damaged archive must be refused whole, not discovered
            # half-way through, after the database has already been replaced.
            bad = archive["zip"].testzip()
            if bad:
                return False, (f"That backup archive is damaged ({bad} does not "
                               f"read back correctly), so nothing has been "
                               f"restored and your data is untouched.")
            db_member = archive["database"]
            with archive["zip"].open(db_member) as src, open_private(tmp.name + ".db") as out:
                shutil.copyfileobj(src, out)
            archive["db_path"] = tmp.name + ".db"
            ok, message = _restore_database_file(archive["db_path"], engine, db,
                                                 stamp, connection)
            if not ok:
                return False, message
            restored, skipped = _restore_media(archive["zip"])
            detail = f" {restored} uploaded file(s) restored."
            if skipped:
                detail += (f" {skipped} file(s) could not be written — see the "
                           f"server log.")
            back = _restore_credentials(archive["zip"])
            _forget_own_run()
            if back:
                detail += f" {back} saved password(s) and key(s) set up for this server."
            return True, message + detail

        return _restore_database_file(source, engine, db, stamp, connection)
    except BackupKeyError as e:
        return False, str(e)
    except subprocess.TimeoutExpired:
        return False, "Restore timed out."
    except Exception as e:  # noqa: BLE001
        return False, f"Restore failed: {e}"
    finally:
        if isinstance(archive, dict):
            archive["zip"].close()
            if archive.get("db_path"):
                try:
                    os.unlink(archive["db_path"])
                except OSError:
                    pass
        for leftover in (tmp.name, plain):
            try:
                if leftover:
                    os.unlink(leftover)
            except OSError:
                pass


def _open_full_backup(path):
    """If `path` is a full-backup .zip, return {"zip", "database", "manifest"};
    a message string if it is one but is unusable; None if it is not a zip of
    ours at all (so the ordinary file checks give their usual answer)."""
    import json
    import zipfile
    try:
        with open(path, "rb") as fh:
            if fh.read(4) != b"PK\x03\x04":
                return None
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return None
    try:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    except (KeyError, ValueError):
        zf.close()
        return None
    if manifest.get("format") != FULL_BACKUP_FORMAT:
        zf.close()
        return None
    if int(manifest.get("format_version") or 0) > FULL_BACKUP_VERSION:
        zf.close()
        return ("That backup was made by a newer version of the app than this "
                "one. Update the app first, then restore it. Nothing has been "
                "changed.")
    member = (manifest.get("database") or {}).get("file") or ""
    if not member.startswith("database/") or member not in zf.namelist():
        zf.close()
        return ("That backup archive has no database in it, so nothing has "
                "been restored and your data is untouched.")
    return {"zip": zf, "database": member, "manifest": manifest}


def _restore_media(zf):
    """Put the archive's uploaded files back under MEDIA_ROOT. Only entries
    under media/ are considered, and none may land outside MEDIA_ROOT — a
    crafted archive with ../ paths must not be able to write anywhere else
    on the server. Existing files of the same name are replaced; files not in
    the backup are left alone. Returns (restored, skipped)."""
    import os
    import shutil
    from tenants.storage import church_media_root
    root = church_media_root() if getattr(settings, "MEDIA_ROOT", None) else None
    if not root:
        return 0, 0
    os.makedirs(root, exist_ok=True)
    root = os.path.realpath(os.fspath(root))
    restored = skipped = 0
    for info in zf.infolist():
        name = info.filename
        if info.is_dir() or not name.startswith("media/"):
            continue
        rel = name[len("media/"):]
        dest = os.path.realpath(os.path.join(root, rel))
        # judged on where the file would really land, so "./churches/..." or
        # "x/../churches/..." cannot reach another church's folder either
        landed = os.path.relpath(dest, root).replace(os.sep, "/")
        other_church = (landed.split("/", 1)[0] == "churches"
                        and root == os.path.realpath(os.fspath(settings.MEDIA_ROOT)))
        if not rel or os.path.isabs(rel) or not dest.startswith(root + os.sep) \
                or other_church:
            logger.warning("Restore: refused archive path %r", name)
            skipped += 1
            continue
        # Written beside the destination and swapped in, so a failure part-way
        # leaves the existing file as it was rather than truncated.
        part = dest + ".restore-part"
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(info) as src, open(part, "wb") as out:
                shutil.copyfileobj(src, out)
            os.replace(part, dest)
            restored += 1
        except Exception:  # noqa: BLE001 — OSError, or a bad member
            logger.exception("Restore: could not write %s", dest)
            skipped += 1
            try:
                os.unlink(part)
            except OSError:
                pass
    return restored, skipped


def _safety_snapshot(stamp, *, sqlite_path=None, dump_command=None, env=None):
    """Reserve a unique private rollback file even for concurrent restores."""
    import os
    import subprocess
    import tempfile

    if sqlite_path is not None:
        folder = os.path.dirname(os.path.abspath(sqlite_path))
        prefix = f"{os.path.basename(sqlite_path)}.pre-restore-{stamp}-"
    else:
        folder = None
        prefix = f"treasury-pre-restore-{stamp}-"
    out = tempfile.NamedTemporaryFile(dir=folder, prefix=prefix, delete=False,
                                      suffix=".sqlite3" if sqlite_path else ".sql")
    try:
        with out:
            if sqlite_path is not None:
                _copy_sqlite_snapshot(sqlite_path, out.name)
            else:
                subprocess.run(dump_command, stdout=out, env=env, timeout=300, check=True)
            out.flush()
            if not os.fstat(out.fileno()).st_size:
                raise RuntimeError("The safety backup was empty. Restore stopped.")
            os.fsync(out.fileno())
    except Exception:
        os.unlink(out.name)
        raise
    return out.name


def _restore_database_file(path, engine, db, stamp, connection):
    """Load one database file (.sqlite3 snapshot or .sql dump) over the live
    database, after a safety copy. Returns (ok, message)."""
    import os
    import subprocess
    tmp_name = path
    safety = None
    try:

        if engine.endswith("sqlite3"):
            # `NAME` is whatever settings.py put there. Django's own template
            # writes `BASE_DIR / "db.sqlite3"`, which is a PosixPath — and this
            # asked `isinstance(path, (str, bytes))`, which a Path fails. So a
            # perfectly ordinary installation was told there was no database to
            # restore into while the file sat right there. Coerced instead of
            # type-checked, which is what the backup side has always done.
            # What was uploaded is checked before where it would go. Somebody
            # who has just picked the wrong file needs to be told that, and it
            # is true regardless of how this installation stores its data.
            ok, why = _looks_like_sqlite(tmp_name)
            if not ok:
                return False, why
            path = os.fspath(db["NAME"]) if db["NAME"] is not None else ""
            if not path or path.startswith("file:") or not os.path.exists(path):
                return False, (
                    "This installation has no on-disk SQLite database to restore "
                    "into — it is running in memory or from a URI. Restore needs "
                    "a database file.")
            import shutil
            safety = _safety_snapshot(stamp, sqlite_path=path)
            connection.close()
            shutil.copy2(tmp_name, path)
            return True, (f"Database restored from backup. The previous database "
                          f"was saved as {os.path.basename(safety)}.")

        if engine.endswith("mysql"):
            ok, why = _looks_like_sql_dump(tmp_name)
            if not ok:
                return False, why
            # safety dump of current state
            defaults_file = _write_mysql_defaults_file(db)
            env = dict(os.environ)
            try:
                safety = _safety_snapshot(stamp, env=env, dump_command=[
                    _mysql_tool("mariadb-dump", "mysqldump"),
                    f"--defaults-extra-file={defaults_file}",
                    "--single-transaction", "--no-tablespaces", db["NAME"]])
                # load the uploaded dump
                with open(tmp_name, "rb") as src:
                    proc = subprocess.run([_mysql_tool("mariadb", "mysql"),
                                           f"--defaults-extra-file={defaults_file}",
                                           db["NAME"]],
                                          stdin=src, env=env, timeout=600,
                                          capture_output=True)
            finally:
                try:
                    os.unlink(defaults_file)
                except OSError:
                    pass
            if proc.returncode != 0:
                return False, ("Restore failed while loading the backup. Some tables "
                               "may already have changed. A copy of the previous "
                               f"database is at {safety}. Detail: "
                               f"{proc.stderr.decode(errors='replace')[:300]}")
            return True, (f"Database restored from backup. A safety copy of the "
                          f"previous data was saved to {safety} on the server.")

        if engine.endswith("postgresql"):
            ok, why = _looks_like_sql_dump(tmp_name)
            if not ok:
                return False, why
            env = dict(os.environ, PGPASSWORD=db.get("PASSWORD", ""))
            host = db.get("HOST") or "localhost"
            port = str(db.get("PORT") or "5432")
            safety = _safety_snapshot(stamp, env=env, dump_command=[
                "pg_dump", "--clean", "--if-exists", "-h", host,
                "-p", port, "-U", db["USER"], db["NAME"]])
            with open(tmp_name, "rb") as src:
                # psql normally continues after SQL errors and may exit 0.
                # Stop immediately and roll back the whole restore on failure.
                proc = subprocess.run(["psql", "-X", "--single-transaction",
                                       "--set=ON_ERROR_STOP=1", "-h", host,
                                       "-p", port, "-U", db["USER"],
                                       "-f", "-", db["NAME"]], stdin=src, env=env, timeout=600,
                                      capture_output=True)
            if proc.returncode != 0:
                return False, ("Restore failed while loading the backup. A safety "
                               f"copy was saved to {safety}.")
            return True, (f"Database restored. Safety copy saved to {safety}.")

        return False, "Restore isn't supported for this database engine."
    except subprocess.TimeoutExpired:
        if safety is None:
            return False, "The safety backup timed out. Restore did not start."
        warning = " Some tables may already have changed." if engine.endswith("mysql") else ""
        return False, f"Restore timed out.{warning} The safety backup is at {safety}."
