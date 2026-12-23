"""Settings -> Backups: where the nightly off-server copy goes, the recovery
key, the schedule, and what has been sent. See core/services/offsite.py."""
from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from core.fields import is_unreadable
from core.models import OffsiteBackup, OffsiteRun, SiteConfig
from core.permissions import TreasurerRequiredMixin
from core.services import jobs, offsite
from core.services.backup_crypto import BackupKeyError, new_recovery_key
from core.services.offsite_storage import (DESTINATIONS, GoogleDriveDestination, Kind,
                                           OffsiteError, destination, google_client)

GDRIVE = Kind.GDRIVE


@method_decorator(never_cache, name="dispatch")
class OffsiteBackupView(TreasurerRequiredMixin, View):
    template_name = "core/offsite_backups.html"
    permission_message = "Only a treasurer can set up backups."

    def get(self, request):
        return self._page(request, OffsiteBackup.get())

    def post(self, request):
        action = getattr(self, "do_" + (request.POST.get("action") or ""), None)
        if action is None:
            return redirect("offsite_backups")
        cfg = OffsiteBackup.get()
        cfg.updated_by = request.user
        return action(request, cfg) or redirect("offsite_backups")

    # -- the page ----------------------------------------------------------

    def _page(self, request, cfg, typed=None, kind=None, show_key=False):
        kind = kind or cfg.kind
        choices = []
        for key, cls in DESTINATIONS.items():
            saved = cfg.options(key)
            shown = typed if typed is not None and key == kind else saved
            fields = [] if key == GDRIVE and self._platform_google() else [
                {"f": f, "id": f"id_{key}_{f.name}", "name": f"{key}-{f.name}",
                 # a saved secret is never sent back to the browser
                 "value": "" if f.secret else shown.get(f.name, ""),
                 "saved": f.secret and bool(saved.get(f.name))}
                for f in cls.fields]
            choices.append({"key": key, "label": key.label, "blurb": cls.blurb,
                            "fields": fields, "checked": key == kind})
        google = cfg.options(GDRIVE)
        pending = google.get("pending") or {}
        if pending.get("expires", 0) < timezone.now().timestamp():
            pending = {}
        level, sentence = offsite.health(cfg)
        runs = list(OffsiteRun.objects.select_related("created_by")[:15])
        return render(request, self.template_name, {
            "cfg": cfg, "choices": choices, "level": level, "health": sentence,
            "runs": runs, "open_run": next((r for r in runs if r.is_open), None),
            "newest": next((r for r in runs if r.status == "DONE" and not r.removed_at), None),
            "google": {"email": google.get("email"), "connected": bool(google.get("refresh_token")),
                       "pending": pending, "ready": bool(google_client(google)[0]),
                       "platform": self._platform_google()},
            "host_key": bool(cfg.options(Kind.SFTP).get("host_key")),
            "is_copy": offsite.is_copy(cfg), "worker": jobs.worker_status(),
            "recovery_key": cfg.recovery_key if show_key else "",
            "hours": [(h, f"{h:02d}:00") for h in range(24)],
        })

    @staticmethod
    def _platform_google():
        from django.conf import settings
        return bool(getattr(settings, "GOOGLE_BACKUP_CLIENT_ID", ""))

    # -- step 1: the destination -------------------------------------------

    def do_save(self, request, cfg):
        kind = request.POST.get("kind")
        if kind not in DESTINATIONS:
            messages.error(request, "Choose where the backups should go.")
            return
        cls = DESTINATIONS[kind]
        saved = cfg.options(kind)
        values = {}
        for f in cls.fields:
            text = request.POST.get(f"{kind}-{f.name}", "")
            text = text.strip() if not f.multiline else text
            # blank means "keep the saved one"; the page never shows a secret
            values[f.name] = text or (saved.get(f.name, "") if f.secret else "")
        if kind == Kind.SFTP:
            # one way of signing in: a newly typed password replaces a saved
            # key and the other way round
            typed_pw = request.POST.get("SFTP-password")
            typed_key = (request.POST.get("SFTP-private_key") or "").strip()
            if typed_pw and not typed_key:
                values["private_key"] = ""
            elif typed_key and not typed_pw:
                values["password"] = ""
        try:
            values = cls.clean(values)
        except OffsiteError as exc:
            messages.error(request, str(exc))
            return self._page(request, cfg, typed=values, kind=kind)
        # keep what was learned while connecting, unless it was learned about
        # a different server or a different Google client
        same = {Kind.SFTP: ("host", "port"), GDRIVE: ("client_id",)}.get(kind, ())
        if all(saved.get(n, "") == values.get(n, "") for n in same):
            values = {**saved, **values}
        if is_unreadable(cfg.recovery_key):
            cfg.recovery_key, cfg.key_saved_at = new_recovery_key(), None
        cfg.kind = kind
        cfg.set_options(kind, values)
        cfg.tested_at = None
        cfg.save()
        if kind == GDRIVE and not values.get("refresh_token"):
            return self._connect(request, cfg)
        self._test(request, cfg)

    def do_test(self, request, cfg):
        self._test(request, cfg)

    def _test(self, request, cfg):
        try:
            dest = destination(cfg)
            said = dest.test()
        except OffsiteError as exc:
            OffsiteBackup.objects.filter(pk=1).update(tested_at=None)
            messages.error(request, str(exc))
            return
        offsite.remember(cfg, dest)
        OffsiteBackup.objects.filter(pk=1).update(tested_at=timezone.now())
        messages.success(request, f"{cfg.get_kind_display()} is connected. {said}")

    def do_forget_host(self, request, cfg):
        options = cfg.options(Kind.SFTP)
        options.pop("host_key", None)
        cfg.set_options(Kind.SFTP, options)
        cfg.tested_at = None
        cfg.save()
        messages.info(request, "The server's saved identity was cleared. Test the connection to "
                               "save the new one.")

    def do_connect(self, request, cfg):
        return self._connect(request, cfg)

    def _connect(self, request, cfg):
        options = cfg.options(GDRIVE)
        try:
            options["pending"] = GoogleDriveDestination(options).start_sign_in()
        except OffsiteError as exc:
            messages.error(request, str(exc))
            return
        cfg.set_options(GDRIVE, options)
        cfg.save(update_fields=["config", "updated_at", "updated_by"])

    def do_disconnect(self, request, cfg):
        options = cfg.options(GDRIVE)
        try:
            GoogleDriveDestination(options).disconnect()
        except OffsiteError:
            pass        # forgetting it here is what matters
        for name in ("refresh_token", "email", "folder_id", "pending"):
            options.pop(name, None)
        cfg.set_options(GDRIVE, options)
        if cfg.kind == GDRIVE:
            cfg.tested_at, cfg.enabled = None, False
        cfg.save()
        messages.success(request, "Google Drive was disconnected. Backups already there are untouched.")

    # -- step 2: the recovery key ------------------------------------------

    def do_show_key(self, request, cfg):
        return self._page(request, cfg, show_key=True)

    def do_download_key(self, request, cfg):
        church = SiteConfig.get().church_name
        resp = HttpResponse(
            f"{church}: Treasury backup recovery key\r\n\r\n    {cfg.recovery_key}\r\n\r\n"
            "Off-server backups can only be opened with this key. Keep it away from both the\r\n"
            "server and the backups: print it, or put it in a password manager. Anyone who has\r\n"
            "this key and a backup file can read all of the church's records.\r\n\r\n"
            "To restore: install Treasury, sign in, open Settings, About & updates, Restore from\r\n"
            "backup, choose the backup file and type this key.\r\n",
            content_type="text/plain; charset=utf-8")
        resp["Content-Disposition"] = 'attachment; filename="treasury-recovery-key.txt"'
        return resp

    def do_key_saved(self, request, cfg):
        cfg.key_saved_at = timezone.now()
        cfg.save(update_fields=["key_saved_at", "updated_at", "updated_by"])
        messages.success(request, "Noted. Keep the recovery key somewhere safe.")

    # -- step 3: the schedule ----------------------------------------------

    def do_schedule(self, request, cfg):
        want = bool(request.POST.get("enabled"))
        try:
            hour, keep = int(request.POST.get("hour")), int(request.POST.get("keep"))
        except (TypeError, ValueError):
            hour = keep = -1
        if not 0 <= hour <= 23 or not 3 <= keep <= 365:
            messages.error(request, "Choose an hour, and keep between 3 and 365 backups.")
            return
        starting = want and not cfg.enabled
        if starting and not cfg.tested_at:
            messages.error(request, "Connect a destination first, so there is somewhere to send to.")
            return
        if starting and not cfg.key_saved_at:
            messages.error(request, "Save the recovery key first. Without it the backups cannot be "
                                    "opened if this server is lost.")
            return
        cfg.hour, cfg.keep, cfg.enabled = hour, keep, want
        cfg.include_files = bool(request.POST.get("include_files"))
        if starting:
            cfg.enabled_at, cfg.installation = timezone.now(), offsite.installation_id()
        cfg.save()
        if starting:
            return self._send(request, cfg, "Nightly backups are on. ")
        messages.success(request, "Saved." if want else "Saved. Nightly backups are off.")

    def do_confirm_live(self, request, cfg):
        cfg.installation = offsite.installation_id()
        cfg.save(update_fields=["installation", "updated_at", "updated_by"])
        messages.success(request, "Confirmed as the live system. Nightly backups continue from here.")

    # -- by hand -----------------------------------------------------------

    def do_send(self, request, cfg):
        if not cfg.tested_at:
            messages.error(request, "Connect a destination first.")
            return
        return self._send(request, cfg)

    def _send(self, request, cfg, lead=""):
        run = offsite.queue(cfg, user=request.user)
        if jobs.worker_status()["ok"]:
            messages.info(request, lead + "A copy will start within a minute.")
            return
        # nothing else would pick it up, so make it here
        offsite.tick()
        run.refresh_from_db()
        if run.status == OffsiteRun.Status.DONE:
            messages.success(request, lead + f"A copy was sent to {run.place}.")
        elif run.is_open:
            messages.info(request, lead + "Another backup is being made on this server. This one "
                                          "will follow it.")
        else:
            messages.error(request, lead + f"The copy failed. {run.detail}")

    def do_check(self, request, cfg):
        run = get_object_or_404(OffsiteRun, pk=request.POST.get("run"),
                                status=OffsiteRun.Status.DONE, removed_at=None)
        try:
            if run.kind != cfg.kind:
                raise OffsiteError("That copy is at a destination that is no longer the chosen one.")
            offsite.check_copy(run, cfg, destination(cfg))
        except (OffsiteError, BackupKeyError) as exc:
            messages.error(request, f"The check failed. {exc}")
            return
        messages.success(request, f"{run.filename} was downloaded, opened with the recovery key and "
                                  f"read right through. It can be restored.")


class OffsiteStatusView(TreasurerRequiredMixin, View):
    """JSON: is a copy still being made?"""

    def get(self, request):
        run = OffsiteRun.objects.first()
        return JsonResponse({"open": bool(run and run.is_open),
                             "status": run.status if run else ""})


class GoogleSignInView(TreasurerRequiredMixin, View):
    """Polled while the person types the code at Google."""

    def post(self, request):
        cfg = OffsiteBackup.get()
        options = cfg.options(GDRIVE)
        pending = options.get("pending")
        if not pending:
            return JsonResponse({"state": "done"})
        # Google asks to be polled no faster than its interval, however many
        # tabs are open
        now = timezone.now().timestamp()
        if now - pending.get("polled", 0) < pending["interval"] - 1:
            return JsonResponse({"state": "waiting"})
        dest = GoogleDriveDestination(options)
        try:
            approved = dest.finish_sign_in(pending)
        except OffsiteError as exc:
            options.pop("pending", None)
            messages.error(request, str(exc))
        else:
            if approved:
                options.update(dest.learned)
                options.pop("pending", None)
            else:
                pending["polled"] = now
        cfg.set_options(GDRIVE, options)
        cfg.updated_by = request.user
        if options.get("pending"):
            cfg.save(update_fields=["config", "updated_at"])
            return JsonResponse({"state": "waiting"})
        if options.get("refresh_token"):
            cfg.kind = GDRIVE
        cfg.save()
        if options.get("refresh_token"):
            OffsiteBackupView()._test(request, cfg)
        return JsonResponse({"state": "done"})
