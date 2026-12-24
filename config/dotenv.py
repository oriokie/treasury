"""The .env reader, shared by the settings and gunicorn.conf.py.

gunicorn reads its own config file before Django is imported, so without
this, a GUNICORN_BIND (or other GUNICORN_*) line in .env was ignored when
gunicorn was started by hand, and it fell back to 0.0.0.0:8000. Under
systemd the service's EnvironmentFile already set them.
"""
import os


def load_dotenv(path):
    """Minimal, dependency-free .env reader.

    Loads KEY=VALUE lines from a .env file into os.environ if not already set,
    so the app works without exporting variables manually (and without the
    fragile `export $(... | xargs)` trick, which breaks on spaces or #). Lines
    starting with # are ignored; surrounding single/double quotes are stripped.
    Existing environment variables always win, so a real export still overrides.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if (len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'"):
                    val = val[1:-1]
                os.environ.setdefault(key, val)
    except OSError:
        pass
