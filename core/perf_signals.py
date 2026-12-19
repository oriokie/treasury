"""Bust the aggregate cache (core.perfcache) whenever financial data changes,
so cached dashboard/executive/controls figures are never stale. No-op overhead
when caching is disabled (the version counter is cheap)."""
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver

from core.perfcache import bump_data_version, cache_ttl


def _bust(*args, **kwargs):
    if cache_ttl() > 0:
        bump_data_version()


def register():
    from giving.models import Transaction
    from cashbook.models import Expense
    senders = [Transaction, Expense]
    try:
        from cashbook.models import RemittanceBatch, FundTransfer
        senders += [RemittanceBatch, FundTransfer]
    except Exception:
        pass
    for s in senders:
        post_save.connect(_bust, sender=s, dispatch_uid=f"perfbust_save_{s.__name__}")
        post_delete.connect(_bust, sender=s, dispatch_uid=f"perfbust_del_{s.__name__}")


#: Models whose rows the batch lookup memo (core.perfcache.scoped_lookup)
#: reads, directly or through select_related. A save or delete of any of them
#: clears the memo. Add a model here before memoising a read of it.
LOOKUP_MODELS = (
    "pledges.Pledge", "pledges.PledgeCampaign", "pledges.PledgeCampaignItem",
    "members.Member", "giving.Campaign", "giving.CampaignMember",
    "departments.Department", "departments.DevelopmentGroup",
    "benevolent.ContributionRule", "benevolent.BenevolentScheme",
    "core.SabbathClose", "ledger.Account",
)


def _clear_account_cache(*args, **kwargs):
    """ledger.posting.account_cache() memoises system accounts for a batch; a
    change to the chart must reach the rest of that batch."""
    from ledger.services import posting
    memo = getattr(posting._acct_cache, "memo", None)
    if memo:
        memo.clear()


def register_lookup_invalidation():
    from django.apps import apps
    from core import perfcache
    for label in LOOKUP_MODELS:
        model = apps.get_model(label)
        uid = f"lookupmemo_{label}"
        post_save.connect(perfcache.clear_lookups, sender=model,
                          dispatch_uid=f"{uid}_save")
        post_delete.connect(perfcache.clear_lookups, sender=model,
                            dispatch_uid=f"{uid}_del")
    from ledger.models import Account
    post_save.connect(_clear_account_cache, sender=Account,
                      dispatch_uid="lookupmemo_acct_save")
    post_delete.connect(_clear_account_cache, sender=Account,
                        dispatch_uid="lookupmemo_acct_del")
    perfcache.LOOKUP_INVALIDATION_WIRED = True
