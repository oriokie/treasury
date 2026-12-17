"""Run queued background jobs (B6): statement imports and campaign SMS sends.

Meant for cron, every minute:

    * * * * *  cd /path/to/treasury && .venv/bin/python manage.py run_jobs

Each run works for at most --seconds (default 50) so runs don't pile up; a long
SMS send carries on from its next message on the following run. Does nothing
but record its heartbeat when Settings → SMS → background jobs is off.
"""
from django.core.management.base import BaseCommand

from core.services import jobs


class Command(BaseCommand):
    help = "Run queued background jobs (statement imports, campaign SMS)."

    def add_arguments(self, parser):
        parser.add_argument("--seconds", type=int, default=50)

    def handle(self, *args, **opts):
        n = jobs.run_pending(budget_seconds=max(5, opts["seconds"]))
        self.stdout.write(f"run_jobs: {n} job(s) worked on")
