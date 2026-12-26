"""Exercise the actual asset workflows and assert both sides of each journal."""
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from assets.models import Acquisition, FixedAsset
from assets.services import runs
from cashbook.models import Expense, ExpenseRefund
from core.metrics import metrics
from core.models import PeriodLock
from core.roles import TREASURER
from departments.models import Department
from giving.models import Transaction
from ledger.models import JournalEntry, JournalLine
from ledger.services import posting


class AssetJournalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        posting.ensure_chart()
        cls.general = Department.objects.create(name="General", fund_type="LOCAL")
        cls.youth = Department.objects.create(name="Youth", fund_type="LOCAL")
        cls.trust = Department.objects.create(name="Trust", fund_type="TRUST")
        cls.maker = User.objects.create_user("asset-maker")
        cls.checker = User.objects.create_user("asset-checker")
        for u in (cls.maker, cls.checker):
            u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        # Establish the first book year independently of any asset transactions.
        Transaction.objects.create(date=date(2026, 1, 2), direction="CREDIT",
                                   amount=D("40000"), channel="CASH", department=cls.general,
                                   allocation_status="MANUAL", confirmed=True)

    def setUp(self):
        self.client.force_login(self.maker)

    def asset(self, **kwargs):
        return FixedAsset.objects.create(**{
            "name": "Piano", "acquired_on": date(2025, 12, 21), "department": self.general,
            "cost": D("12000"), "method": "STRAIGHT", "rate": D("12"), **kwargs})

    def payment(self, amount="800.18", **kwargs):
        return Expense.objects.create(**{
            "date": date(2026, 2, 5), "description": "Keyboard", "category": "EQUIPMENT",
            "amount": D(amount), "department": self.general, "recorded_by": self.maker,
            "expenditure_type": Expense.ExpenditureType.CAPITAL, "status": "PAID", **kwargs})

    def post(self, route, obj, **params):
        return self.client.post(reverse(route, args=[obj.pk]), params)

    def sell(self, asset, **params):
        return self.post("asset_dispose", asset, **{
            "disposed_on": "2026-01-01", "fund": self.general.pk, "method": "SOLD",
            "proceeds": "12600.37", **params})

    def journal(self, kind, source, when, *expected):
        entry = JournalEntry.objects.get(source_type=kind, source_id=source and source.pk)
        self.assertEqual(entry.date, when)
        self.assertCountEqual(
            entry.lines.values_list("account__system_key", "department_id", "debit", "credit"),
            [(key, owner and owner.pk, D(dr), D(cr)) for key, owner, dr, cr in expected])

    def test_disposal_on_first_day_keeps_both_sides_of_opening_and_one_cash_receipt(self):
        asset = self.asset()
        posting.rebuild()
        self.sell(asset)
        self.sell(asset)  # duplicate submission
        receipt = Transaction.objects.get(excluded_from_income=True)
        run = runs.post_run(runs.generate_run(2026, 1))
        for rebuild in (False, True):
            if rebuild:
                posting.rebuild()
            self.journal("asset_opening", None, date(2026, 1, 1),
                         ("FIXED_ASSETS", None, "12000", 0),
                         ("ACCUM_DEPRECIATION", None, 0, "120"),
                         ("CAPITAL_FUND", None, 0, "11880"))
            self.journal("asset_depr", run, date(2026, 1, 31),
                         ("DEPRECIATION_EXPENSE", self.general, "120", 0),
                         ("ACCUM_DEPRECIATION", self.general, 0, "120"))
            self.journal("transaction", receipt, date(2026, 1, 1),
                         ("CASH", self.general, "12600.37", 0),
                         ("INC_OFFERINGS", self.general, 0, "12600.37"))
            self.journal("asset_disposal", asset, date(2026, 1, 1),
                         ("INC_OFFERINGS", self.general, "12600.37", 0),
                         ("ACCUM_DEPRECIATION", self.general, "240", 0),
                         ("FIXED_ASSETS", self.general, 0, "12000"),
                         ("ASSET_DISPOSAL_GAIN", self.general, 0, "840.37"))
            for line in metrics.register_vs_ledger(run.run_date).values():
                self.assertEqual(line["diff"], 0)
            cash = JournalLine.objects.get(account__system_key="CASH", department=self.general,
                                           entry__date=date(2026, 1, 1))
            self.assertEqual(cash.debit, D("12600.37"))

    def test_expense_moves_from_cwip_to_fixed_assets_and_never_posts_cash_twice(self):
        exp = self.payment()
        self.journal("expense", exp, exp.date, ("CWIP", self.general, "800.18", 0),
                     ("CASH", self.general, 0, "800.18"))
        self.post("expense_capitalise", exp, name="Keyboard", category="unknown")
        self.assertFalse(FixedAsset.objects.exists())
        self.post("expense_capitalise", exp, name="Keyboard")
        self.journal("expense", exp, exp.date, ("FIXED_ASSETS", self.general, "800.18", 0),
                     ("CASH", self.general, 0, "800.18"))
        self.assertFalse(JournalEntry.objects.filter(source_type="asset_acq").exists())

    def test_bulk_additions_replace_each_cwip_debit_immediately(self):
        asset = self.asset(category="CONSTRUCTION")
        posting.rebuild()
        first = self.payment()
        second = self.payment("1134.51", status="APPROVED")
        self.post("asset_accumulate", asset, fund=self.general.pk)
        self.post("asset_accumulate", asset, fund=self.general.pk)
        asset.refresh_from_db()
        self.assertEqual(asset.cost, D("13934.69"))
        for row in (first, second):
            self.journal("expense", row, row.date, ("FIXED_ASSETS", self.general, row.amount, 0),
                         ("CASH", self.general, 0, row.amount))
        self.assertEqual(metrics.register_vs_ledger(second.date)["cost"]["diff"], 0)

    def test_non_posting_or_refunded_vouchers_cannot_inflate_asset_cost(self):
        asset = self.asset()
        rejected = self.payment(status="REJECTED")
        pending = self.payment(status="PENDING")
        refunded = self.payment()
        ExpenseRefund.objects.create(expense=refunded, recorded_by=self.maker,
                                     date=refunded.date, amount=D("50.18"))
        for exp in (pending, rejected, refunded):
            self.post("expense_capitalise", exp, name="Invalid")
            self.post("expense_capitalise", exp, existing=asset.pk)
        self.post("asset_accumulate", asset, fund=self.general.pk)
        self.assertFalse(Expense.objects.filter(capitalized_asset__isnull=False).exists())
        self.assertEqual(FixedAsset.objects.count(), 1)

    def test_invalid_disposals_do_not_change_the_register_cash_or_ledger(self):
        asset = self.asset()
        for params in ({"proceeds": "-200"}, {"proceeds": "12.344"}, {"proceeds": "bad"},
                       {"proceeds": "NaN"}, {"disposed_on": "bad"}, {"disposed_on": "2025-01-01"},
                       {"method": "OTHER"}, {"fund": self.trust.pk}):
            self.sell(asset, **params)
            asset.refresh_from_db()
            self.assertFalse(asset.disposed, params)
        self.assertFalse(JournalEntry.objects.filter(source_type="asset_disposal").exists())
        self.assertFalse(Transaction.objects.filter(excluded_from_income=True).exists())

    def test_later_capital_cost_prevents_backdating_disposal(self):
        asset = self.asset()
        exp = self.payment()
        self.post("expense_capitalise", exp, existing=asset.pk)
        self.sell(asset)
        asset.refresh_from_db()
        self.assertFalse(asset.disposed)

    def test_approval_rechecks_period_and_ownership(self):
        asset = self.asset()
        self.post("asset_transfer", asset, to_fund=self.youth.pk, date="2026-02-03")
        request = asset.transfers.get()
        self.client.force_login(self.checker)
        lock = PeriodLock.objects.create(year=2026, month=2, locked_by=self.maker)
        self.post("asset_transfer_decide", request, decision="approve")
        request.refresh_from_db()
        self.assertEqual(request.status, "PENDING")
        lock.delete()
        asset.department = self.trust
        asset.save(update_fields=["department"])
        self.post("asset_transfer_decide", request, decision="approve")
        request.refresh_from_db()
        self.assertEqual(request.status, "PENDING")
        self.assertFalse(JournalEntry.objects.filter(source_type="asset_transfer").exists())

    def test_same_day_sale_keeps_preceding_transfer_value_after_rebuild(self):
        asset = self.asset()
        self.post("asset_transfer", asset, to_fund=self.youth.pk, to_location="", date="2026-01-08")
        move = asset.transfers.get()
        self.client.force_login(self.checker)
        self.post("asset_transfer_decide", move, decision="approve")
        self.sell(asset, disposed_on="2026-01-08", fund=self.youth.pk)
        for rebuild in (False, True):
            if rebuild:
                posting.rebuild()
            self.journal("asset_transfer", move, move.date,
                         ("CAPITAL_FUND", self.general, "11760", 0),
                         ("CAPITAL_FUND", self.youth, 0, "11760"))

    def test_late_depreciation_is_charged_to_the_fund_which_owned_the_asset_then(self):
        asset = self.asset()
        self.post("asset_transfer", asset, to_fund=self.youth.pk, date="2026-02-03")
        self.client.force_login(self.checker)
        self.post("asset_transfer_decide", asset.transfers.get(), decision="approve")
        for month, owner in [(1, self.general), (3, self.youth)]:
            run = runs.post_run(runs.generate_run(2026, month))
            self.journal("asset_depr", run, run.run_date,
                         ("DEPRECIATION_EXPENSE", owner, "120", 0),
                         ("ACCUM_DEPRECIATION", owner, 0, "120"))

    def test_profile_uses_source_ids_and_shows_only_this_assets_postings(self):
        first, second = self.asset(), self.asset()
        donation = Acquisition.objects.create(asset=second, source="DONATION", amount=second.cost,
                                               date=second.acquired_on, fund=self.trust)
        self.journal("asset_acq", donation, donation.date,
                     ("FIXED_ASSETS", self.trust, second.cost, 0),
                     ("DESIGNATED_FUNDS", self.trust, 0, second.cost))
        for asset, expected in [(first, 0), (second, 2)]:
            page = self.client.get(reverse("asset_detail", args=[asset.pk]))
            self.assertEqual(len(page.context["journal_lines"]), expected)

    def test_changed_draft_must_be_reviewed_again_before_posting(self):
        self.asset()
        run = runs.generate_run(2026, 1)
        self.asset(name="Second instrument")
        with self.assertRaisesRegex(ValueError, "Regenerate"):
            runs.post_run(run)
        self.assertFalse(JournalEntry.objects.filter(source_type="asset_depr").exists())
        run = runs.post_run(runs.generate_run(2026, 1))
        self.assertEqual(run.total_charge, D("240"))

    def test_donation_failure_rolls_back_asset_acquisition_and_ledger(self):
        with patch.object(posting, "post_acquisition", side_effect=posting.UnbalancedEntryError):
            r = self.client.post(reverse("asset_create"), {
                "name": "Donated desk", "category": "FURNITURE", "status": "IN_SERVICE",
                "acquired_on": "2026-01-02", "cost": "45000", "salvage_value": "0",
                "acq_source": "DONATION", "department": self.general.pk})
        self.assertContains(r, "Asset not recorded")
        self.assertFalse(FixedAsset.objects.exists())
        self.assertFalse(Acquisition.objects.exists())
        self.assertFalse(JournalEntry.objects.filter(source_type="asset_acq").exists())

    def test_direct_edit_cannot_bypass_transfer_approval_or_rewrite_closed_cost(self):
        asset = self.asset()
        PeriodLock.objects.create(year=2025, month=12, locked_by=self.maker)
        payload = dict(name="Renamed piano", category=asset.category,
                       status=asset.status, acquired_on=asset.acquired_on.isoformat(),
                       cost="12000", salvage_value="0", method="STRAIGHT", rate="12",
                       department=self.general.pk)
        r = self.post("asset_edit", asset, **dict(payload, status="DISPOSED"))
        self.assertContains(r, "Use the asset page to record")
        r = self.post("asset_edit", asset, **dict(payload, department=self.youth.pk))
        self.assertContains(r, "Request a fund transfer")
        r = self.post("asset_edit", asset, **dict(payload, cost="13000"))
        self.assertContains(r, "locked period")
        r = self.post("asset_edit", asset, **payload)
        self.assertEqual(r.status_code, 302)
        asset.refresh_from_db()
        self.assertEqual(asset.name, "Renamed piano")
        self.assertEqual(asset.cost, D("12000"))
        self.assertEqual(asset.department, self.general)

    def test_no_partial_entry_when_asset_control_account_is_missing(self):
        from ledger.models import Account
        asset = self.asset()
        exp = self.payment()
        Account.objects.get(system_key="FIXED_ASSETS").delete()
        self.post("expense_capitalise", exp, existing=asset.pk)
        self.post("asset_accumulate", asset, fund=self.general.pk)
        self.sell(asset)
        asset.refresh_from_db()
        exp.refresh_from_db()
        self.assertFalse(asset.disposed)
        self.assertEqual(asset.cost, D("12000"))
        self.assertIsNone(exp.capitalized_asset_id)
        self.journal("expense", exp, exp.date, ("CWIP", self.general, "800.18", 0),
                     ("CASH", self.general, 0, "800.18"))
        self.assertFalse(Transaction.objects.filter(excluded_from_income=True).exists())
