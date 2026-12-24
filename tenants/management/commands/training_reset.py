"""Refill a training copy from its real church and scramble it.

    manage.py training_reset training-kws        # one copy
    manage.py training_reset --all               # every training copy (cron)
"""
from django.core.management.base import BaseCommand, CommandError

from tenants import context, lookup, training
from tenants.models import Church


class Command(BaseCommand):
    help = "Reset a training church from its real church."

    def add_arguments(self, parser):
        parser.add_argument("code", nargs="?")
        parser.add_argument("--all", action="store_true")

    def handle(self, code=None, **o):
        if not context.multi_church():
            raise CommandError("Multi-church mode is off.")
        if o["all"]:
            churches = list(Church.objects.using("control").filter(
                is_training=True).exclude(status=Church.ARCHIVED))
        else:
            if not code:
                raise CommandError("Name a training church, or pass --all.")
            church = lookup.church_by_code(code)
            if church is None or not church.is_training:
                raise CommandError(f"'{code}' is not a training church.")
            churches = [church]
        failed = False
        for church in churches:
            try:
                counts = training.reset(church)
                self.stdout.write(f"{church.code}: reset ({sum(counts.values())} rows changed)")
            except Exception as exc:  # noqa: BLE001
                failed = True
                self.stderr.write(f"{church.code}: {exc}")
        if failed:
            raise CommandError("One or more training resets failed.")
