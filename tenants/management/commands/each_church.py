"""Run a management command once for every active church, one after another.

    manage.py each_church migrate
    manage.py each_church run_scheduled_reports

For backup_db --pre-release, include every church that platform migrate-all
will update, including suspended churches. Ordinary scheduled jobs keep using
active churches only.

A church that fails is reported and the rest still run; the command exits
with an error at the end if any church failed.

A church whose licence has gone read-only or further is skipped, because the
scheduled commands change its books (depreciation, benevolent automation,
pledge matching). Backups, migrations and checks still run for it. The
same goes for a church held read-only after a failed update (its schema is
part-way), until a retried migration succeeds.
"""
import sys

import argparse

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from tenants import context, licensing, lookup

#: commands that run for every church whatever its licence state
ALWAYS = {"backup_db", "migrate", "check", "showmigrations", "books_check",
          "createcachetable", "clearsessions", "collectstatic"}


class Command(BaseCommand):
    help = "Run a management command for every active church: each_church <command> [args]"

    def add_arguments(self, parser):
        parser.add_argument("command_name")
        parser.add_argument("args", nargs=argparse.REMAINDER)

    def run_from_argv(self, argv):
        if len(argv) < 3:
            raise CommandError("Usage: manage.py each_church <command> [args]")
        self._run(argv[2], argv[3:])

    def handle(self, *args, **options):
        self._run(options["command_name"], list(args or options.get("args") or ()))

    def _run(self, command_name, args):
        if not context.multi_church():
            raise CommandError("Multi-church mode is off: run the command directly.")
        failed = []
        if command_name == "backup_db" and "--pre-release" in args:
            from console.ops import churches
            targets = churches()
        else:
            targets = lookup.active_churches()
        for church in targets:
            if command_name not in ALWAYS and church.update_held:
                self.stdout.write(f"== {church.code}: skipped, held read-only after a "
                                  f"failed update")
                continue
            if command_name not in ALWAYS \
                    and licensing.for_church(church).state() in licensing.LOCKED:
                self.stdout.write(f"== {church.code}: skipped, its licence is "
                                  f"{licensing.for_church(church).state()}")
                continue
            self.stdout.write(f"== {church.code}")
            try:
                with context.use(church):
                    call_command(command_name, *args)
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - one church must not stop the rest
                failed.append(church.code)
                self.stderr.write(f"{church.code}: {exc}")
        if failed:
            self.stderr.write("Failed: " + ", ".join(failed))
            sys.exit(1)
