"""Create a church's training copy and fill it.

    manage.py training_add kws --db-name tutoress_kwstrain --db-user tutoress_kwstrain \
        --db-password ... --host training-kws.oriokie.com

The database must already exist and be empty or disposable (make it in
cPanel). The copy is migrated, filled from the real church and scrambled.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from tenants import context, lookup, training
from tenants.models import Church, ChurchDomain


class Command(BaseCommand):
    help = "Create and fill a training copy of a church."

    def add_arguments(self, parser):
        parser.add_argument("parent_code")
        parser.add_argument("--code", default="")
        parser.add_argument("--db-name", required=True)
        parser.add_argument("--db-user", default="")
        parser.add_argument("--db-password", default="")
        parser.add_argument("--db-host", default="")
        parser.add_argument("--db-port", default="")
        parser.add_argument("--host", action="append", default=[])
        parser.add_argument("--no-fill", action="store_true",
                            help="Register only; fill later with training_reset.")
        parser.add_argument("--not-in-licence", action="store_true",
                            help="Add a training copy the licence does not include.")

    def handle(self, parent_code, **o):
        if not context.multi_church():
            raise CommandError("Multi-church mode is off.")
        parent = lookup.church_by_code(parent_code)
        if parent is None:
            raise CommandError(f"No church with code '{parent_code}'.")
        if parent.is_training:
            raise CommandError("A training copy of a training copy is not allowed.")
        if not o["host"]:
            raise CommandError("Give at least one --host, e.g. training-kws.oriokie.com.")
        from tenants import licensing
        if not licensing.for_church(parent).includes_training and not o["not_in_licence"]:
            raise CommandError(f"{parent.code}'s licence does not include a training "
                               f"copy. Add it to the licence, or pass --not-in-licence.")
        code = o["code"] or f"training-{parent.code}"[:30]
        # suspended until it has been filled and scrambled
        church = Church(code=code, name=f"{parent.name} (training)", is_training=True,
                        status=Church.SUSPENDED,
                        parent=parent, db_name=o["db_name"], db_user=o["db_user"],
                        db_password=o["db_password"], db_host=o["db_host"],
                        db_port=o["db_port"])
        try:
            church.full_clean()
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        if training.shares_database(church, parent):
            raise CommandError("The training copy needs a database of its own.")
        with transaction.atomic(using="control"):
            church.save(using="control")
            for i, host in enumerate(o["host"]):
                ChurchDomain(church=church, host=host, is_primary=(i == 0)).save(using="control")
        lookup.clear()
        self.stdout.write(f"Registered {church}.")
        if o["no_fill"]:
            return
        with context.use(church):
            call_command("migrate", interactive=False, verbosity=0)
        counts = training.reset(church)
        self.stdout.write(f"Filled from {parent.code} and scrambled "
                          f"({sum(counts.values())} rows changed).")
