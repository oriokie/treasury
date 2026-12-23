"""Check GitHub for a newer release than the running version.

Uses the public GitHub Releases API (no auth, cached) so a hosted instance can
tell the treasurer when an update is available. The repo is configured via the
GITHUB_REPO setting (e.g. "your-org/church-treasury"). Network failures are
swallowed — the checker never breaks a page.
"""
import json
import urllib.request

from django.conf import settings
from core.version import get_version


def _parse(v):
    parts = []
    for p in str(v).lstrip("v").split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts + [0, 0, 0])[:3]


_release_cache = {"at": 0.0, "value": None}
_RELEASE_TTL = 600  # seconds — re-check GitHub at most every 10 minutes


def token_diagnosis():
    """What the server is actually using as a token, without revealing it.

    "Bad credentials" tells a treasurer the token is wrong but not WHICH token
    is being used — and the hard part of this failure is exactly that: a new
    token written into .env while a stale one is still exported wins silently,
    because the .env reader defers to the real environment. So this reports the
    shape of the token in force, and says plainly when .env is being overridden.

    Never returns the token. Its kind and length are enough to tell one from
    another, and both are things GitHub itself shows.
    """
    import os
    from pathlib import Path
    from django.conf import settings

    token = getattr(settings, "GITHUB_TOKEN", "") or ""
    if not token:
        return {"set": False, "shape": "", "overridden": False,
                "note": "No token is set. A private repository cannot be "
                        "checked without one."}

    #: what GitHub issues, by prefix: (label, exact length)
    KINDS = {"ghp_": ("classic (ghp_)", 40),
             "github_pat_": ("fine-grained (github_pat_)", 93),
             "gho_": ("OAuth (gho_)", 40)}
    kind, expected = "unrecognised prefix", None
    for prefix, (label, length) in KINDS.items():
        if token.startswith(prefix):
            kind, expected = label, length
            break
    shape = f"{kind}, {len(token)} characters"
    # A token of the wrong LENGTH is not a token GitHub ever issued, and the
    # "Bad credentials" it comes back with looks identical to expiry — which is
    # how somebody ends up issuing a third good token to fix a stray character.
    # One too many usually means a quote, comma or zero-width space came along
    # with the paste; one too few means it was clipped.
    wrong_length = expected is not None and len(token) != expected
    if wrong_length:
        off = len(token) - expected
        shape += (f" — expected {expected}"
                  f" ({abs(off)} too {'many' if off > 0 else 'few'})")

    # Is a stale export beating the .env file? The loader uses setdefault, so
    # the environment wins — which is right, and invisible at the moment it
    # matters most.
    overridden = False
    try:
        env_path = Path(settings.BASE_DIR) / ".env"
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key.strip() != "GITHUB_TOKEN":
                continue
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1].strip()
            overridden = bool(val) and val != token
            break
    except OSError:
        pass

    note = ""
    if wrong_length:
        off = len(token) - expected
        note = (f"This token is {abs(off)} character"
                f"{'s' if abs(off) != 1 else ''} too "
                f"{'long' if off > 0 else 'short'} for its kind, so GitHub "
                f"cannot recognise it whatever its permissions are. "
                + ("Something almost certainly came along with the paste — a "
                   "quote, a comma, or an invisible character copied from a web "
                   "page. Re-copy it from GitHub and paste it into .env with no "
                   "quotes around it."
                   if off > 0 else
                   "It looks clipped — check the whole value made it into "
                   ".env on one line.")
                + " Issuing another token will not help until this is right.")
    elif overridden:
        note = ("The token in .env is NOT the one being used — a GITHUB_TOKEN "
                "in the server's environment is overriding it. Clear that "
                "export (or update it) and restart the app.")
    elif kind == "unrecognised prefix":
        note = ("This does not look like a GitHub token. Tokens begin ghp_, "
                "github_pat_ or gho_.")
    return {"set": True, "shape": shape, "overridden": overridden, "note": note}


def _fetch_json(url, token, timeout=4):
    """GET JSON from GitHub. On 401 with a token, retry without it.

    A mangled ``GITHUB_TOKEN`` (the reported case: classic token one character
    too long) makes GitHub reject the request even for a *public* repository —
    worse than sending no token at all. The update page then reports
    "Latest release seen (none)" while the release is sitting in plain sight.
    Falling back unauthenticated recovers the public case; a private repo still
    fails the second attempt and keeps the original 401 explanation.
    """
    import urllib.error

    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "treasury-updater"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code == 401 and token:
            # Drain the body so the connection can be reused, then try as a
            # public caller — the only path that still works for a public repo
            # when the configured token is garbage.
            try:
                exc.read()
            except Exception:  # noqa: BLE001
                pass
            return _fetch_json(url, token="", timeout=timeout)
        raise


def latest_release(force=False):
    """Return dict(tag, url, body) of the newest release/tag on GitHub, or None.

    Tries the published-Releases API first, then falls back to the **tags** API —
    this project tags every version (vX.Y.Z) but doesn't always publish a GitHub
    Release, and /releases/latest 404s when only tags exist (the cause of
    "Latest release seen (none)"). Result is cached for a few minutes.

    Authenticates with GITHUB_TOKEN if set, so private repositories work. The
    token is read from settings/env and never logged. A rejected token is
    retried without auth (see ``_fetch_json``) so a public repo is not blinded
    by a bad credential.
    """
    import time
    now = time.time()
    if not force and _release_cache["value"] is not None \
            and (now - _release_cache["at"]) < _RELEASE_TTL:
        return _release_cache["value"]

    repo = getattr(settings, "GITHUB_REPO", "") or ""
    if not repo:
        return None
    token = getattr(settings, "GITHUB_TOKEN", "") or ""

    result = None
    # Why the last attempt failed, kept so the update page can say something a
    # treasurer can act on. Both branches below used to swallow the exception
    # entirely, so a bad token, a renamed repo, a rate limit and a dead network
    # all produced the same sentence — one that guessed "set GITHUB_TOKEN" even
    # when a token was set and being rejected. The answer was always in the
    # response; nothing was looking at it.
    reason = ""
    # 1) a published GitHub Release, if any
    try:
        data = _fetch_json(f"https://api.github.com/repos/{repo}/releases/latest", token)
        if data.get("tag_name"):
            result = {"tag": data["tag_name"], "url": data.get("html_url", ""),
                      "body": (data.get("body") or "")[:2000]}
    except Exception as exc:  # noqa: BLE001
        result = None
        reason = _explain_failure(exc, repo, token)
    # 2) fall back to tags (newest by semver) — works for a tag-only workflow
    if result is None:
        try:
            tags = _fetch_json(f"https://api.github.com/repos/{repo}/tags?per_page=100", token)
            best = None
            for t in tags or []:
                name = t.get("name", "")
                if name and (best is None or _parse(name) > _parse(best)):
                    best = name
            if best:
                result = {"tag": best, "body": "",
                          "url": f"https://github.com/{repo}/releases/tag/{best}"}
                reason = ""          # tags answered; the release 404 was normal
            elif not reason:
                reason = ("Connected, but the repository has no tags or releases "
                          "yet — nothing has been published to update to.")
        except Exception as exc:  # noqa: BLE001
            result = None
            reason = _explain_failure(exc, repo, token)

    _release_cache["at"] = now
    _release_cache["value"] = result
    _release_cache["reason"] = reason
    return result


def last_failure_reason():
    """Why the most recent lookup found nothing, in words a treasurer can act
    on. Empty when the last lookup succeeded."""
    return _release_cache.get("reason", "")


def _explain_failure(exc, repo, token):
    """Turn an API failure into the one sentence that says what to do next.

    GitHub answers 404 rather than 403 for a private repository the caller
    cannot see, so "not found" and "not allowed" are the same status and have
    to be told apart by whether a token was sent. That distinction is the whole
    difference between "check the name" and "check the token".
    """
    import urllib.error

    status = getattr(exc, "code", None)
    detail = ""
    try:
        if isinstance(exc, urllib.error.HTTPError):
            detail = (json.loads(exc.read().decode() or "{}").get("message") or "")
    except Exception:  # noqa: BLE001
        detail = ""

    if status == 401:
        base = (f"GitHub rejected the access token"
                f"{': ' + detail if detail else ''}. ")
        if token.startswith("github_pat_"):
            # Fine-grained tokens ALWAYS carry an expiry — 30 days by default,
            # a year at most — so on one of these, "expired" is not one
            # possibility among three, it is the likely one. Saying so saves a
            # treasurer checking scopes and repository access that were never
            # the problem.
            return (base + "This is a fine-grained token, and those always "
                    "expire — 30 days by default. Check its expiry date on "
                    "GitHub first; if it has lapsed, issue a new one and set "
                    "GITHUB_TOKEN in the server's .env. Scopes and repository "
                    "access are not the cause — a token GitHub does not "
                    "recognise never gets as far as being checked against them.")
        return (base + "It is invalid, expired, or was revoked — issue a new "
                "one and set GITHUB_TOKEN in the server's .env.")
    if status == 404:
        if not token:
            return (f"GitHub says '{repo}' does not exist. If it is PRIVATE, that "
                    f"is also what it says to a caller with no token — set "
                    f"GITHUB_TOKEN in the server's .env. Otherwise check the "
                    f"repository name (owner/name).")
        return (f"The token cannot see '{repo}'. GitHub answers 'not found' for a "
                f"private repository the token has no access to, so either the "
                f"name is wrong or the token lacks repository read access — a "
                f"classic token needs the 'repo' scope, a fine-grained one needs "
                f"Contents: Read on this repository.")
    if status == 403:
        return (f"GitHub refused the request{': ' + detail if detail else ''}. "
                f"This is usually the hourly rate limit — an authenticated token "
                f"raises it considerably — or a token blocked by an organisation "
                f"policy.")
    if status:
        return (f"GitHub returned HTTP {status}"
                f"{': ' + detail if detail else ''}. This is not a setting on "
                f"this server — try the check again shortly, and if it persists "
                f"see GitHub's status page.")
    return (f"Could not reach GitHub ({type(exc).__name__}). The server may have "
            f"no outbound internet access, or DNS is failing.")


def platform_managed():
    """True once a second church shares this code: one copy of the code serves
    every church, so updates are released by the platform for all of them at
    once (console, Releases), never by one church's treasurer."""
    import time as _time
    try:
        from tenants import context
        if not context.multi_church():
            return False
        hit = _managed_cache.get("v")
        if hit and hit[0] > _time.monotonic():
            return hit[1]
        from tenants.models import Church
        value = Church.objects.using("control").filter(
            is_training=False).exclude(status=Church.ARCHIVED).count() > 1
        _managed_cache["v"] = (_time.monotonic() + 300, value)
        return value
    except Exception:  # noqa: BLE001 - when in doubt, the platform decides
        return True


_managed_cache = {}


def update_available(force=False):
    """(bool, latest_tag, current) — whether a newer release exists on GitHub.
    Pass force=True (the "check now" button) to bypass the time cache."""
    rel = latest_release(force=force)
    cur = get_version()
    if not rel or not rel["tag"]:
        return False, None, cur
    return _parse(rel["tag"]) > _parse(cur), rel["tag"], cur


# --- button-triggered, in-app update runner --------------------------------
import os
import signal
import subprocess
import threading
import datetime as _dt
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_update_state = {
    "running": False,
    "finished": False,
    "ok": None,
    #: Which restart this run actually achieved: "gunicorn", "runserver", or
    #: None for none at all. ok=True only ever meant "the new code reached the
    #: disk", but the progress page had nothing else to read, so it printed
    #: "Update complete. The app is reloading" over every successful run —
    #: including the ones whose log said "STILL SERVING THE OLD VERSION" three
    #: lines above the banner. A treasurer reads that banner to decide whether
    #: the fix they just installed is live, and on a host where nothing could be
    #: signalled the banner told them it was while the old workers went on
    #: serving. The page branches on this key, so the two can no longer disagree.
    "reload": None,
    "log": [],
    "started_at": None,
    "finished_at": None,
}
_update_lock = threading.Lock()

#: Where a finished run leaves its outcome for the process that replaces it.
#: logs/ is gitignored and the app already creates it, so nothing new has to be
#: kept out of version control. Writing it is best-effort throughout: if the
#: directory is not writable the page simply behaves as it did before.
_STATE_FILE = _PROJECT_ROOT / "logs" / "last-update.json"
#: How long a state file stays interesting, in seconds. Long enough to cover a
#: worker restart and a treasurer reaching for the refresh button; short enough
#: that the update page does not become a permanent monument to last month's
#: upgrade instead of offering the "Update now" button.
_STATE_FILE_TTL = 600


def _persist_state(snapshot):
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps(snapshot), encoding="utf-8")
    except (OSError, TypeError, ValueError):
        pass


def _recovered_state():
    """What a previous process left behind, if it is still recent. Else None."""
    try:
        data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        finished_at = _dt.datetime.fromisoformat(data["finished_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if (_dt.datetime.now() - finished_at).total_seconds() > _STATE_FILE_TTL:
        return None
    return data


def update_status():
    """Snapshot of the current/last update run, for the progress page.

    When this process has never run an update, fall back to the outcome a
    previous one recorded. That is not a nicety. A successful update ends by
    restarting the workers, so by the time the progress page polls again the
    process that did the work is gone and its log with it — the treasurer would
    watch the log they were reading empty itself, the spinner stop, and nothing
    say whether their finance system had just been upgraded or broken. The
    handoff file carries the last few minutes across the restart we ourselves
    caused; anything older is ignored so the page goes back to normal.
    """
    with _update_lock:
        if _update_state["started_at"] is not None:
            return dict(_update_state, log=list(_update_state["log"]))
        blank = dict(_update_state, log=[])
    return _recovered_state() or blank


def _log(msg):
    _update_state["log"].append(f"{_dt.datetime.now():%H:%M:%S}  {msg}")


def _run_step(label, args):
    _log(f"→ {label}")
    try:
        proc = subprocess.run(args, cwd=_PROJECT_ROOT, capture_output=True,
                              text=True, timeout=300)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if out:
            for line in out.splitlines()[-8:]:
                _log("   " + line)
        if proc.returncode != 0:
            if err:
                for line in err.splitlines()[-8:]:
                    _log("   ! " + line)
            raise RuntimeError(f"{label} failed (exit {proc.returncode})")
        _log(f"✓ {label}")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label} timed out")


def _backup_db():
    from django.conf import settings
    # the database this thread is using: the church's own in multi-church
    # mode (settings.DATABASES holds only the deployment's home database)
    from django.db import connection as _conn
    db = _conn.settings_dict
    if db["ENGINE"].endswith("sqlite3"):
        path = db["NAME"]
        if isinstance(path, (str, bytes)) and os.path.exists(path):
            import shutil
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            dest = f"{path}.backup-{stamp}"
            shutil.copy2(path, dest)
            _log(f"✓ Database backed up to {os.path.basename(dest)}")
    else:
        # for MySQL/Postgres, code updates don't touch data; remind the user to
        # take a dump from Settings → Backup before major upgrades
        _log("• Using a managed database (MySQL/Postgres) — code update won't "
             "alter your data. For a data snapshot, use Settings → Download backup.")


def _pip_executable():
    venv = _PROJECT_ROOT / ".venv"
    pip = venv / "bin" / "pip"
    return str(pip) if pip.exists() else "pip"


def _python_executable():
    import sys
    venv = _PROJECT_ROOT / ".venv"
    py = venv / "bin" / "python"
    return str(py) if py.exists() else sys.executable


#: What a manual restart looks like, said once so the log, the "we could not do
#: it" branch and the failed-signal branch cannot drift apart.
_MANUAL_RESTART_HINT = (
    "Restart the app to finish: 'sudo systemctl restart treasury' on a "
    "systemd host, or 'touch tmp/restart.txt' under cPanel/Passenger.")


def _reload_target():
    """How — and whether — this process can get the server onto the new code.

    Returns ("gunicorn", master_pid), ("runserver", None) or ("manual", None).
    Pure inspection: it decides, it does not act.

    For four releases the answer was assumed rather than worked out. The
    updater touched config/wsgi.py and announced "Signalled the app to
    restart", because gunicorn.conf.py listed that file in `reload_extra_files`
    — a setting that does nothing unless `reload` is also on, and `reload` is a
    development feature that was never enabled here. So the touch changed an
    mtime nobody was watching, the workers went on serving the old code until
    somebody happened to restart the service, and the one place that would have
    told them said the opposite.

    SIGHUP to the gunicorn master is the mechanism that actually exists in
    production: the arbiter re-reads its config, forks fresh workers (which
    import the application themselves, so they get the new code — this project
    does not preload) and retires the old ones as they finish their requests.
    No file watcher in every worker, no development setting in production.

    The care taken identifying the master is the point of the rest of this
    function. getppid() on a process whose parent has died is 1, and the only
    thing worse than an update that fails to reload is one that sends SIGHUP to
    init.
    """
    # Django's own dev server. The autoreloader runs the app in a child with
    # RUN_MAIN set and watches every imported source file; settings.
    # WSGI_APPLICATION makes config/wsgi.py one of them, so touching it there
    # genuinely does restart the process.
    if os.environ.get("RUN_MAIN") == "true":
        return "runserver", None

    # gunicorn's Arbiter.__init__ sets SERVER_SOFTWARE in os.environ before it
    # forks, so every worker inherits it and nothing else in this project sets
    # it. Workers are forked directly by the arbiter, so the master is our
    # parent.
    if not os.environ.get("SERVER_SOFTWARE", "").startswith("gunicorn"):
        return "manual", None
    ppid = os.getppid()
    if ppid <= 1:
        return "manual", None
    # Where /proc is readable — every Linux host this is deployed on — confirm
    # the parent really is gunicorn rather than trusting an inherited variable.
    # Elsewhere (macOS in development) there is nothing to read and the check
    # is skipped rather than failed.
    try:
        cmdline = Path(f"/proc/{ppid}/cmdline").read_bytes()
    except OSError:
        cmdline = None
    if cmdline is not None and b"gunicorn" not in cmdline:
        return "manual", None
    return "gunicorn", ppid


def _reload_notes(kind, pid):
    """Everything the treasurer is told once the code is installed.

    Phrased as intent, not achievement, because the restart can cut this thread
    off between sending the signal and writing the next line — and because the
    old wording ("Signalled the app to restart", "The app will reload
    momentarily") was read live by someone deciding whether their books were
    now on the new version, while nothing of the sort had happened.
    """
    if kind == "gunicorn":
        return [f"→ Asking the web server to reload onto the new code "
                f"(SIGHUP to the gunicorn master, process {pid}).",
                "Update complete. The app restarts over the next few seconds — "
                "the version at the foot of the sidebar changes once it has. "
                "If it has not changed after a minute, the reload did not take: "
                + _MANUAL_RESTART_HINT]
    if kind == "runserver":
        return ["→ Touching config/wsgi.py so the development server restarts "
                "itself.",
                "Update complete. The development server reloads in a moment."]
    return ["! The new code is installed, but this process cannot restart the "
            "web server, so it is STILL SERVING THE OLD VERSION.",
            "Update complete on disk. " + _MANUAL_RESTART_HINT]


def _apply_reload(kind, pid):
    """Do the thing _reload_target decided on. May end this process."""
    if kind == "gunicorn":
        try:
            os.kill(pid, signal.SIGHUP)
        except OSError as exc:
            # Still alive, so the log can be corrected — and must be, because
            # the line above it says we were about to reload.
            _log(f"✗ Could not signal the web server ({exc}). It is still "
                 f"running the old version. {_MANUAL_RESTART_HINT}")
            # And take the prediction back in the state as well as in the log.
            # _do_update closed this run off as reload="gunicorn" a moment ago
            # because after a SIGHUP that lands this thread may never run again;
            # the signal was refused, so the machine-readable half has to be
            # corrected too. The banner reads the state, not the log, and a
            # correction only the log carries is one nobody making the decision
            # will see.
            _finish(ok=True, reload_kind=None)
    elif kind == "runserver":
        wsgi = _PROJECT_ROOT / "config" / "wsgi.py"
        if wsgi.exists():
            wsgi.touch()


def _finish(ok, reload_kind=None):
    """Close the run off and leave the outcome where the next process can read
    it — see update_status().

    reload_kind is the restart that was actually achieved, never the one that
    was hoped for; None says the code is installed and the old version is still
    being served. It is written under the lock alongside ok because those two
    facts are read together by the progress page and by the process that
    replaces us, and a snapshot that carried "ok" without saying whether ok
    included getting onto the new code is exactly the half-truth this whole
    handoff exists to stop.
    """
    with _update_lock:
        _update_state["ok"] = ok
        _update_state["reload"] = reload_kind
        _update_state["running"] = False
        _update_state["finished"] = True
        _update_state["finished_at"] = _dt.datetime.now().isoformat()
        snapshot = dict(_update_state, log=list(_update_state["log"]))
    _persist_state(snapshot)


def _do_update():
    target = None
    try:
        _log("Starting update")
        _backup_db()
        _run_step("Fetching latest code", ["git", "fetch", "--all", "--tags"])
        _run_step("Applying latest code", ["git", "pull", "--ff-only"])
        _run_step("Installing dependencies",
                  [_pip_executable(), "install", "-r", "requirements.txt", "--quiet"])
        py = _python_executable()
        _run_step("Applying database changes",
                  [py, "manage.py", "migrate", "--noinput"])
        _run_step("Refreshing static files",
                  [py, "manage.py", "collectstatic", "--noinput"])
        target = _reload_target()
        for line in _reload_notes(*target):
            _log(line)
        # Record the reload we are about to perform, not the one we would like
        # to. "manual" is not a reload this process does — it is the branch that
        # tells a human to do it — so it is stored as no reload at all, which is
        # what makes the page warn instead of congratulate. The outcome has to
        # be written before the signal goes out (see below), so "gunicorn" here
        # is still a prediction; _apply_reload takes it back if the kill fails.
        _finish(ok=True,
                reload_kind=None if target[0] == "manual" else target[0])
    except Exception as e:  # noqa: BLE001
        target = None          # a run that failed must not restart anything
        _log(f"✗ Update failed: {e}")
        _log("No partial changes were applied to your data; "
             "your database backup is safe. You can retry or update from the "
             "server with ./update.sh")
        _finish(ok=False)
    finally:
        # Safety net for anything that is not an Exception (a SystemExit out of
        # a subprocess call, say): a run left flagged as running blocks every
        # later update, and the button gives no way back from that.
        with _update_lock:
            still_running = _update_state["running"]
        if still_running:
            _finish(ok=False)
    # Only now, with the outcome written down where the process that replaces
    # us can find it, hand over — this is the step that stops this worker.
    if target is not None:
        _apply_reload(*target)


def start_update():
    """Kick off the update in a background thread. Returns False if one is
    already running or if this isn't a git checkout."""
    if platform_managed():
        return None
    with _update_lock:
        if _update_state["running"]:
            return False
        if not (_PROJECT_ROOT / ".git").exists():
            return None  # not a git checkout — can't self-update
        from tenants.context import multi_church
        if multi_church():
            # one checkout serves every church: updates come from the deploy
            # pipeline, never from one church's settings page
            return None
        # reload=None as well: a second update in the same worker must not
        # inherit the last run's restart, or a run that ends up unable to
        # signal anything would be reported live on the strength of the one
        # before it.
        _update_state.update(running=True, finished=False, ok=None, log=[],
                             reload=None,
                             started_at=_dt.datetime.now().isoformat(),
                             finished_at=None)
    threading.Thread(target=_do_update, name="app-update", daemon=True).start()
    return True
