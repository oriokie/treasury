"""Depreciation run generation and posting (EAM Phase 1).

`generate_run(year, month)` computes each live asset's charge for the month
(via the monthly engine, so it ties to the register's accumulated depreciation)
and stores a DepreciationRun with one line per asset. `post_run(run)` books it
to the general ledger through the posting engine. Runs in a closed accounting
period are locked and cannot be regenerated or reposted.
"""
import calendar
import datetime as dt
from decimal import Decimal

from django.utils import timezone

from cashbook.services.locks import balance_lock


def _policy_caches():
    from assets.models import DepreciationRule
    from core.models import SiteConfig
    rules = {r.category: r for r in DepreciationRule.objects.all()}
    return rules, SiteConfig.get()


def _charges(run_date):
    """Value every charge at month end, including the owning fund at that date."""
    from assets.models import AssetTransfer, FixedAsset, with_improvements
    from assets.services import depreciation as dep

    # Undo later transfers for the purpose of this run only. The first
    # subsequent transfer records the fund which owned it at this cutoff.
    owners = {}
    moves = (AssetTransfer.objects.filter(status=AssetTransfer.Status.APPROVED, date__gt=run_date)
             .order_by("date", "approved_at", "pk").values_list("asset_id", "from_fund_id"))
    for asset_id, owner in moves:
        owners.setdefault(asset_id, owner)
    rules, cfg = _policy_caches()
    # Disposed assets still have a final charge in their disposal month.
    assets = FixedAsset.objects.select_related("asset_class")
    for asset in with_improvements(assets):
        amount = dep.charge_for_month(asset, run_date.year, run_date.month, rules=rules, cfg=cfg)
        if amount and amount > 0:
            accumulated = dep.accumulated_depreciation(asset, run_date, rules=rules, cfg=cfg)
            yield asset.pk, owners.get(asset.pk, asset.department_id), amount, accumulated


def generate_run(year, month, user=None):
    """Create (or regenerate) the draft run for a month. Refuses if a posted/
    locked run already exists for that month."""
    # Generating deletes the old draft lines, then replaces them. Do both
    # in one transaction and serialise with a concurrent post/regenerate.
    with balance_lock("asset_depreciation_run"):
        from assets.models import DepreciationRun, DepreciationLine
        run_date = dt.date(year, month, calendar.monthrange(year, month)[1])
        from core.models import period_locked
        lock = period_locked(run_date)
        if lock:
            raise ValueError(f"{lock} is locked — unlock the period (Controls) before "
                             f"generating its depreciation.")
        existing = DepreciationRun.objects.filter(year=year, month=month).first()
        if existing and existing.status != DepreciationRun.Status.DRAFT:
            raise ValueError(f"A {existing.get_status_display().lower()} run already "
                             f"exists for {year}-{month:02d}.")
        if existing:
            existing.lines.all().delete()
            run = existing
            run.run_date = run_date
        else:
            run = DepreciationRun(year=year, month=month, run_date=run_date)
        run.created_by = user
        run.total_charge = Decimal(0)
        run.save()

        lines = [DepreciationLine(run=run, asset_id=asset, department_id=owner, amount=amount,
                                  accumulated_after=accumulated)
                 for asset, owner, amount, accumulated in _charges(run_date)]
        total = sum((line.amount for line in lines), Decimal(0))
        DepreciationLine.objects.bulk_create(lines)
        run.total_charge = total
        run.save(update_fields=["total_charge"])
        return run


def post_run(run):
    """Post a draft run to the ledger and mark it POSTED."""
    # Keep the journal write and the status/foreign-key update atomic, and
    # prevent two stale draft objects from independently posting the month.
    with balance_lock("asset_depreciation_run"):
        from assets.models import DepreciationRun
        from ledger.services import posting
        run.refresh_from_db()
        if run.status == DepreciationRun.Status.LOCKED:
            raise ValueError("This run is in a closed period and cannot be posted.")
        from core.models import period_locked
        lock = period_locked(run.run_date)
        if lock:
            raise ValueError(f"{lock} is locked — unlock the period (Controls) before "
                             f"posting its depreciation.")
        if run.status == DepreciationRun.Status.POSTED:
            return run  # the posted voucher/reference is already permanent
        # Compare the reviewed draft, including its split by fund. New
        # purchases, corrections or a disposal can make a stale draft balance
        # perfectly while still charging the wrong expense.
        proposed = list(run.lines.values_list("asset_id", "department_id", "amount",
                                              "accumulated_after").order_by("asset_id"))
        if (proposed != sorted(_charges(run.run_date), key=lambda line: line[0])
                or run.total_charge != sum((line[2] for line in proposed), Decimal(0))):
            raise ValueError("Asset details changed. Regenerate and review the draft before posting.")
        entry = posting.post_depreciation_run(run)
        if run.total_charge and entry is None:
            raise ValueError("Depreciation could not be posted to the ledger. Check the "
                             "chart of accounts before trying again.")
        run.status = DepreciationRun.Status.POSTED
        run.posted_at = timezone.now()
        run.journal = entry
        run.save(update_fields=["status", "posted_at", "journal"])
        return run
