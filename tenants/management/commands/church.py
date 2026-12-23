"""Run any management command against one church's database.

    manage.py church kws migrate
    manage.py church kws run_jobs --once
"""
import argparse

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from tenants import context, lookup


class Command(BaseCommand):
    help = "Run a management command for one church: church <code> <command> [args]"

    def add_arguments(self, parser):
        parser.add_argument("code")
        parser.add_argument("command_name")
        parser.add_argument("args", nargs=argparse.REMAINDER)

    def run_from_argv(self, argv):
        # everything after the command name belongs to that command, flags too
        if len(argv) < 4:
            raise CommandError("Usage: manage.py church <code> <command> [args]")
        self._run(argv[2], argv[3], argv[4:])

    def handle(self, *args, **options):
        self._run(options["code"], options["command_name"],
                  list(args or options.get("args") or ()))

    def _run(self, code, command_name, args):
        if not context.multi_church():
            raise CommandError("Multi-church mode is off: run the command directly.")
        church = lookup.church_by_code(code)
        if church is None:
            raise CommandError(f"No church with code '{code}'.")
        with context.use(church):
            call_command(command_name, *args)
