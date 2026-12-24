"""Run queued background jobs (B6): statement imports and campaign SMS sends.

Meant for cron, every minute:

    * * * * *  cd /path/to/treasury && .venv/bin/python manage.py run_jobs

Each run works for at most --seconds (default 50) so runs don't pile up; a long
SMS send carries on from its next message on the following run. Does nothing
but record its heartbeat when Settings → SMS → background jobs is off.
"""
import logging
import time

from django.core.management.base import BaseCommand

from core.services import jobs

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run queued background jobs (statement imports, campaign SMS)."

    def add_arguments(self, parser):
        parser.add_argument("--seconds", type=int, default=50)

    def handle(self, *args, **opts):
        budget = max(5, opts["seconds"])
        from tenants import context
        if context.multi_church() and context.current() is None:
            try:
                from console.ops import platform_tick
                platform_tick()
            except Exception:  # noqa: BLE001 - the churches' jobs still run
                logger.exception("run_jobs: the platform step failed")
            n = run_for_every_church(budget)
        else:
            from tenants import licensing
            if licensing.current().state() in licensing.LOCKED:
                # a read-only or suspended licence (a church on its own
                # server): queued imports and texts wait for renewal, since
                # nothing may be added or sent; off-site backups keep going
                from core.services import offsite
                offsite.tick()
                n = 0
            else:
                n = jobs.run_pending(budget_seconds=budget)
        self.stdout.write(f"run_jobs: {n} job(s) worked on")


def run_for_every_church(budget, clock=time.monotonic, now=time.time):
    """Multi-church mode: one pass shares its time budget across the active
    churches, each in its own database. The starting church moves on every
    minute, so a busy church early in the list cannot starve the rest."""
    from tenants import context, lookup
    churches = lookup.active_churches()
    if not churches:
        return 0
    start = int(now() // 60) % len(churches)
    order = churches[start:] + churches[:start]
    deadline = clock() + budget
    share = max(5, budget / len(order))
    touched = 0
    for church in order:
        left = deadline - clock()
        if left < 1:
            break
        try:
            from tenants import licensing
            if church.update_held or \
                    licensing.for_church(church).state() in licensing.LOCKED:
                # a read-only or suspended licence, or a church held after a
                # failed update: queued imports and texts wait, but the
                # church's off-site backups keep going
                with context.use(church):
                    from core.services import offsite
                    offsite.tick()
                continue
            with context.use(church):
                touched += jobs.run_pending(budget_seconds=min(share, left))
        except Exception:  # noqa: BLE001 - one church must not stop the rest
            logger.exception("run_jobs failed for church %s", church.code)
    return touched
