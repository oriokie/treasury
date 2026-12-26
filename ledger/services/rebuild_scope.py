"""Keep locked vouchers and their original reference numbers during rebuilds."""
from collections import defaultdict

from django.db.models import Exists, OuterRef, Q

from core.models import PeriodLocks
from ledger.models import JournalEntry


class RebuildScope:
    def __init__(self):
        self.locks = PeriodLocks()
        months = defaultdict(list)
        for year, month in self.locks.months:
            if month and year > self.locks.through:
                months[year].append(month)
        self.months = months

    def _protected(self, field):
        condition = Q()
        if self.locks.through:
            condition |= Q(**{field + "__year__lte": self.locks.through})
        for year, months in self.months.items():
            condition |= Q(**{field + "__year": year, field + "__month__in": months})
        return condition

    def replaceable(self):
        return JournalEntry.objects.exclude(source_type="manual").exclude(self._protected("date"))

    def sources(self, records, kind, field="date"):
        if not self.locks.months:
            return records
        # The open-period vouchers have already been cleared. A remaining
        # header for this key belongs to a locked period. Even if a broken
        # import moved the source to a new date, leave its voucher alone
        # and let the integrity check flag the date difference.
        retained = JournalEntry.objects.filter(source_type=kind, source_id=OuterRef("pk"))
        return records.exclude(self._protected(field)).filter(~Exists(retained))

    def opening_is_open(self, day):
        return not self.locks.covers(day) and not JournalEntry.objects.filter(
            source_type__in=["opening", "asset_opening"]).exists()
