"""Statement import: small reference tables are read once per file, with the
same outcome as reading them on every line.

A 2,000-line statement made ~95,000 queries (about 56 a line) and took over two
minutes on MySQL. Most of them asked tables that do not change during an import
the same question line after line: which pledges carry a match code (each code
lookup ran three times a line, loading every candidate), which scheme rules
exist, which Sabbaths are closed. ``run_import`` now opens a batch lookup memo
(``core.perfcache.lookup_scope``); it halved the queries and the time.

What must not change is the result. These tests cover the memo's two promises:
  * it never answers with something the database would not — a row created,
    changed or deleted during the scope is seen by the next lookup;
  * an import gives exactly the same transactions with the memo as without it,
    including pledges filled part-way through and givers created mid-file.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from core import perfcache
from core.models import SabbathClose, SiteConfig, next_open_sabbath
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction
from members.models import Member
from pledges.models import Pledge, PledgeCampaign
from pledges.services.codes import find_pledge_by_code
from statements.models import BankAccount, StatementImport
from statements.services.importer import run_import

TODAY = dt.date.today()


class LookupMemoTests(TestCase):
    def setUp(self):
        self.fund = Department.objects.create(
            name="Building Fund", slug="building-fund",
            fund_type=Department.FundType.LOCAL)
        self.member = Member.objects.create(name="Pledging Giver", phone="254711000001")
        self.camp = PledgeCampaign.objects.create(
            name="Roof Appeal", target_department=self.fund)

    def _pledge(self, code):
        return Pledge.objects.create(
            campaign=self.camp, member=self.member, amount=Decimal("5000"),
            status=Pledge.Status.ACTIVE, start_date=TODAY - dt.timedelta(days=30),
            match_code=code)

    def test_outside_a_scope_every_call_reads_the_database(self):
        self._pledge("PGAAA111")
        find_pledge_by_code("for PGAAA111")
        with self.assertNumQueries(1):
            find_pledge_by_code("for PGAAA111")

    def test_inside_a_scope_the_candidates_are_read_once(self):
        self._pledge("PGAAA111")
        with perfcache.lookup_scope():
            find_pledge_by_code("for PGAAA111")
            with self.assertNumQueries(0):
                for _ in range(10):
                    self.assertIsNotNone(find_pledge_by_code("for PGAAA111"))

    def test_a_row_created_during_the_scope_is_seen(self):
        with perfcache.lookup_scope():
            self.assertIsNone(find_pledge_by_code("for PGBBB222"))
            pledge = self._pledge("PGBBB222")
            self.assertEqual(find_pledge_by_code("for PGBBB222"), pledge)

    def test_a_row_changed_or_deleted_during_the_scope_is_seen(self):
        pledge = self._pledge("PGCCC333")
        with perfcache.lookup_scope():
            self.assertEqual(find_pledge_by_code("for PGCCC333"), pledge)
            pledge.status = Pledge.Status.CANCELLED
            pledge.save()
            self.assertIsNone(find_pledge_by_code("for PGCCC333"))
            pledge.status = Pledge.Status.ACTIVE
            pledge.save()
            self.assertEqual(find_pledge_by_code("for PGCCC333"), pledge)
            pledge.delete()
            self.assertIsNone(find_pledge_by_code("for PGCCC333"))

    def test_memo_stays_off_unless_its_invalidation_is_wired(self):
        self._pledge("PGDDD444")
        old = perfcache.LOOKUP_INVALIDATION_WIRED
        perfcache.LOOKUP_INVALIDATION_WIRED = False
        try:
            with perfcache.lookup_scope():
                find_pledge_by_code("for PGDDD444")
                with self.assertNumQueries(1):
                    find_pledge_by_code("for PGDDD444")
        finally:
            perfcache.LOOKUP_INVALIDATION_WIRED = old

    def test_next_open_sabbath_is_unchanged(self):
        # Closed Sabbaths before, on and after the natural one; the walk must
        # skip only those on or after it, inside a scope and outside.
        sat = TODAY - dt.timedelta(days=(TODAY.weekday() - 5) % 7)
        for d in (sat - dt.timedelta(days=7), sat, sat + dt.timedelta(days=7)):
            SabbathClose.objects.create(sabbath=d)
        expected = sat + dt.timedelta(days=14)
        self.assertEqual(next_open_sabbath(sat), expected)
        with perfcache.lookup_scope():
            self.assertEqual(next_open_sabbath(sat), expected)
            self.assertEqual(next_open_sabbath(sat - dt.timedelta(days=14)),
                             sat - dt.timedelta(days=14))
            SabbathClose.objects.create(sabbath=expected)
            self.assertEqual(next_open_sabbath(sat), expected + dt.timedelta(days=7))


class ImportWithLookupMemoTests(TestCase):
    """The same statement imported with the memo and without it."""

    def setUp(self):
        self.user = User.objects.create_user("memo_import_treasurer", password="x")
        self.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        BankAccount.objects.create(name="Main", is_default=True, active=True)
        cfg = SiteConfig.get()
        cfg.pledge_match_mode = SiteConfig.PledgeMatchMode.AUTO
        cfg.save()
        self.fund = Department.objects.create(
            name="Building Fund", slug="building-fund",
            fund_type=Department.FundType.LOCAL)
        self.member = Member.objects.create(name="Pledging Giver", phone="254711000001")
        camp = PledgeCampaign.objects.create(
            name="Roof Appeal", target_department=self.fund,
            status=PledgeCampaign.Status.ACTIVE)
        # small enough that the file fills it part-way through, so later
        # lines meet a pledge whose state changed earlier in the same import
        Pledge.objects.create(
            campaign=camp, member=self.member, amount=Decimal("700"),
            status=Pledge.Status.ACTIVE, start_date=TODAY - dt.timedelta(days=30),
            match_code="PGROOF77")
        # one line already on the books, so the file has a duplicate to skip
        Transaction.objects.create(
            date=TODAY - dt.timedelta(days=2), channel=Transaction.Channel.BANK,
            direction=Transaction.Direction.CREDIT, amount=Decimal("100"),
            mpesa_ref="QAB0000001", allocation_status=Transaction.Status.REVIEW)

    def _statement(self):
        when = (TODAY - dt.timedelta(days=2)).isoformat() + " 09:14:00"
        lines = ["Receipt No,Completion Time,Details,Paid In,Withdrawn,Balance"]
        bal = 0
        for i in range(24):
            receipt = f"QAB{i:07d}"
            if i % 3 == 0:
                # pays toward the pledge by its code, from the pledgor's phone
                details = f"{receipt}~4412{i}#PGROOF77~254711000001~MPESAC2B~PLEDGING GIVER"
            elif i % 3 == 1:
                # a giver nobody knows yet: a Member is created mid-file
                details = f"{receipt}~4412{i}#tithe~2547990{i:05d}~MPESAC2B~NEW GIVER {i}"
            else:
                details = f"{receipt}~4412{i}#offering~254711000001~MPESAC2B~PLEDGING GIVER"
            bal += 200
            lines.append(f"{receipt},{when},{details},200,,{bal}")
        lines.append(lines[5])  # the same line twice in one file
        return "\n".join(lines).encode()

    def _import(self):
        imp = StatementImport.objects.create(uploaded_by=self.user, filename="s.csv")
        with CaptureQueriesContext(connection) as ctx:
            run_import(imp, self._statement(), "s.csv")
        imp.refresh_from_db()
        created = list(
            Transaction.objects.filter(statement_import=imp).order_by("id").values_list(
                "core_ref", "bank_receipt", "mpesa_ref", "amount", "direction",
                "allocation_status", "department__name", "member__name",
                "is_reversal", "is_reversed"))
        pledge = Pledge.objects.get(match_code="PGROOF77")
        outcome = {
            "counts": (imp.imported, imp.queued_for_review, imp.duplicates_skipped,
                       imp.status),
            "created": created,
            "pledge": (pledge.status, pledge.paid),
            "members": sorted(Member.objects.values_list("name", flat=True)),
        }
        return outcome, ctx.captured_queries

    def _import_and_roll_back(self):
        class _Undo(Exception):
            pass
        result = {}
        try:
            with transaction.atomic():
                result["outcome"], result["queries"] = self._import()
                raise _Undo
        except _Undo:
            pass
        return result["outcome"], result["queries"]

    def test_same_result_with_and_without_the_memo(self):
        old = perfcache.LOOKUP_INVALIDATION_WIRED
        perfcache.LOOKUP_INVALIDATION_WIRED = False
        try:
            without, q_without = self._import_and_roll_back()
        finally:
            perfcache.LOOKUP_INVALIDATION_WIRED = old
        with_memo, q_with = self._import_and_roll_back()
        self.assertEqual(with_memo, without)
        # sanity: the fixture really exercised the paths it claims to
        self.assertEqual(without["counts"][2], 2)        # duplicates skipped
        self.assertGreater(without["pledge"][1], 0)      # the pledge was paid into
        self.assertLess(len(q_with), len(q_without))

    def test_pledge_code_candidates_are_not_read_on_every_line(self):
        def code_reads(queries):
            # the code lookup's own condition, not any query that merely
            # selects the column
            return sum('"pledges_pledge"."match_code" >' in q["sql"] for q in queries)
        old = perfcache.LOOKUP_INVALIDATION_WIRED
        perfcache.LOOKUP_INVALIDATION_WIRED = False
        try:
            _, q_without = self._import_and_roll_back()
        finally:
            perfcache.LOOKUP_INVALIDATION_WIRED = old
        _, q_with = self._import_and_roll_back()
        # With the memo the candidates are read again only after something
        # they depend on changed — a giver created (every third line here) or
        # the pledge filled — instead of on every matching pass of every line.
        self.assertLessEqual(code_reads(q_with) * 3, code_reads(q_without),
                             (code_reads(q_with), code_reads(q_without)))
