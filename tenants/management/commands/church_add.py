"""Register a church in the control database.

    manage.py church_add kws "Kilimani SDA Church" --db-name treasury_kws \
        --host kws.example.org --host kws.oriokie.com --media-dir .

The church's database must already exist (creating databases is part of the
platform console, phase 6). Add --migrate to build the schema in it.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from tenants import context, lookup
from tenants.models import Church, ChurchDomain


class Command(BaseCommand):
    help = "Register a church and the addresses it answers on."

    def add_arguments(self, parser):
        parser.add_argument("code")
        parser.add_argument("name")
        parser.add_argument("--db-name", required=True)
        parser.add_argument("--db-user", default="")
        parser.add_argument("--db-password", default="")
        parser.add_argument("--db-host", default="")
        parser.add_argument("--db-port", default="")
        parser.add_argument("--host", action="append", default=[],
                            help="An address the church answers on (repeat for aliases).")
        parser.add_argument("--media-dir", default="")
        parser.add_argument("--migrate", action="store_true")

    def handle(self, code, name, **o):
        if not o["host"]:
            raise CommandError("Give at least one --host.")
        church = Church(code=code, name=name, db_name=o["db_name"],
                        db_user=o["db_user"], db_password=o["db_password"],
                        db_host=o["db_host"], db_port=o["db_port"],
                        media_dir=o["media_dir"])
        try:
            church.full_clean()
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        with transaction.atomic(using="control"):
            church.save(using="control")
            for i, host in enumerate(o["host"]):
                ChurchDomain(church=church, host=host,
                             is_primary=(i == 0)).save(using="control")
        lookup.clear()
        self.stdout.write(f"Registered {church}.")
        if o["migrate"]:
            with context.use(church):
                call_command("migrate", interactive=False)
