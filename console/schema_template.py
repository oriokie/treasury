"""A ready-built empty church database, so a new church doesn't wait for
every migration to run from the start (about three minutes).

Right after a new church's tables are built, and before anything is added to
them, the database is saved as the template. The next new church starts
from a copy of it and runs only the migrations added since. Nothing from any
church is ever in it: it is taken before the starter data and the first user.
"""
import os
from pathlib import Path

from django.conf import settings
from django.db import connection

def folder():
    return Path(getattr(settings, "TREASURY_TEMPLATE_DIR", "")
                or Path(settings.BASE_DIR).parent / "treasury_templates")


def _path():
    FOLDER = folder()
    engine = connection.settings_dict["ENGINE"]
    if engine.endswith("sqlite3"):
        return FOLDER / "church-template.sqlite3"
    if engine.endswith("mysql"):
        return FOLDER / "church-template.sql"
    return None


def available():
    path = _path()
    return path is not None and path.is_file() and path.stat().st_size > 0


def load_into_current(log=lambda m: None):
    """Fill the current (new, empty) church database from the template.
    Returns False when there is no template to use."""
    if not available():
        return False
    from tenants.training import _load_into_current
    _load_into_current(_path().name, _path().read_bytes())
    log("Started from the ready-built empty database.")
    return True


def capture_current(log=lambda m: None):
    """Save the current church database, freshly migrated and still empty,
    as the template."""
    path = _path()
    if path is None:
        return False
    from core.services.backup import database_backup_bytes
    try:
        _name, data = database_backup_bytes()
    except Exception as exc:  # noqa: BLE001 - the church is fine without it
        log(f"Could not save the ready-built database ({exc}).")
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # a file of its own per capture, so two set-ups at once never trip
        # over each other; the last one to finish wins, and both are good
        import tempfile
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
    except OSError as exc:  # the church is fine without it
        log(f"Could not save the ready-built database ({exc}).")
        return False
    log("Saved the empty database to speed up the next new church.")
    return True
