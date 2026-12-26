"""A balanced journal can still be the wrong journal for its source."""
import datetime as dt
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cashbook.models import Expense, ExpenseRefund, FundTransfer
from core.models import FundCarryForward, PeriodLock, YearEndClose
from departments.models import Department
from giving.models import Transaction
from ledger.models import JournalEntry, JournalLine
from ledger.services import health, posting
from ledger.services.source_review import compare_sources

DEC = dt.date(2026, 12, 31)
JAN = dt.date(2027, 1, 1)


class SourceReviewTests(TestCase):
    def setUp(self):
        posting.ensure_chart()
        self.user = User.objects.create_user("audited", is_superuser=True)
        self.user.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
        self.client.force_login(self.user)
        self.fund = Department.objects.create(name="Building project", fund_type="LOCAL")
        self.other = Department.objects.create(name="Welfare", fund_type="LOCAL")
        self.receipt = self.credit(DEC)
        self.je = JournalEntry.objects.get(source_type="transaction", source_id=self.receipt.pk)

    def credit(self, day):
        return Transaction.objects.create(
            date=day, amount=D("158.13"), department=self.fund, channel="BANK",
            confirmed=True, direction="CREDIT", allocation_status="MANUAL")

    def test_wrong_credit_is_flagged_even_when_cash_and_trial_balance_agree(self):
        self.je.lines.filter(credit__gt=0).update(account=posting._acct("INC_OTHER"))
        for _ in range(2):
            response = self.client.get(reverse("ledger_health"))
            self.assertTrue(response.context["trial_balance_balanced"])
            self.assertEqual(response.context["funds_out_of_balance"], [])
            self.assertFalse(response.context["all_clear"])
            self.assertContains(response, "INC_DEVELOPMENT")
            self.assertContains(response, self.je.number)
        self.assertTrue(self.je.lines.filter(account__system_key="INC_OTHER").exists())

    def test_wrong_year_wrong_fund_and_wrong_amount_are_separate_findings(self):
        second, third = self.credit(DEC), self.credit(DEC)
        JournalEntry.objects.filter(pk=self.je.pk).update(date=JAN)
        JournalLine.objects.filter(entry__source_id=second.pk).update(department=self.other)
        JournalLine.objects.filter(entry__source_id=third.pk, debit__gt=0).update(debit=D("158.14"))
        JournalLine.objects.filter(entry__source_id=third.pk, credit__gt=0).update(credit=D("158.14"))
        result = compare_sources()
        self.assertEqual(result["count"], 3)
        self.assertEqual({r["reason"].split()[0] for r in result["rows"]},
                         {"Posting", "Fund", "Debit,"})
        self.assertFalse(health.unbalanced_journals())

    def test_reversed_source_left_in_ledger(self):
        Transaction.objects.filter(pk=self.receipt.pk).update(is_reversed=True)
        self.assertIn("no longer", compare_sources()["rows"][0]["reason"])

    def test_refund_and_transfer_must_both_post_even_if_their_cash_effect_is_small(self):
        expense = Expense.objects.create(date=DEC, department=self.fund, description="Paper",
            amount=D("15.04"), recorded_by=self.user, status="PAID", category="OTHER")
        ExpenseRefund.objects.create(expense=expense, date=JAN, amount=D("0.01"),
                                    recorded_by=self.user)
        FundTransfer.objects.create(source=self.fund, destination=self.other, amount=D("0.01"),
                                    recorded_by=self.user, date=JAN)
        self.assertEqual(compare_sources()["count"], 0)
        JournalEntry.objects.filter(source_type__in=["refund", "transfer"]).delete()
        response = self.client.get(reverse("ledger_health"))
        self.assertEqual(response.context["missing_posting_count"], 2)
        self.assertContains(response, "Expense refunds #")
        self.assertContains(response, "Fund transfers #")
        posting.rebuild()
        self.assertFalse(any(health.missing_source_documents().values()))

    def test_unknown_asset_source_and_null_source_are_orphans(self):
        for kind, pk in (("asset_depr", 999), ("transfer", None)):
            JournalEntry.objects.create(source_type=kind, source_id=pk, date=JAN)
        self.assertEqual({j.source_type for j in health.orphan_journals()}, {"asset_depr", "transfer"})

    def test_founding_deficit_requires_a_correctly_tagged_opening(self):
        Department.objects.filter(pk=self.other.pk).update(opening_balance=D("-19.05"))
        self.assertEqual(compare_sources()["rows"][0]["kind"], "opening")
        posting.post_opening()
        self.assertEqual(compare_sources()["count"], 0)

    def test_negative_or_empty_balanced_manual_postings_are_rejected(self):
        for value in [D("-1"), D("0")]:
            with self.assertRaises(posting.UnbalancedEntryError):
                posting._entry(DEC, "invalid", "manual", None, [
                    (posting._acct("CASH"), value, 0), (posting._acct("INC_OTHER"), 0, value)])
        self.assertFalse(JournalEntry.objects.filter(source_type="manual").exists())

    def test_malformed_historical_entries_cannot_receive_all_clear(self):
        for value in [D("-1"), D("0")]:
            je = JournalEntry.objects.create(date=DEC, source_type="manual")
            JournalLine.objects.create(entry=je, account=posting._acct("CASH"), debit=value)
            JournalLine.objects.create(entry=je, account=posting._acct("INC_OTHER"), credit=value)
        self.assertEqual(len(health.unbalanced_journals()), 2)

    def test_closed_year_is_not_renumbered_or_reclassified_on_open_year_rebuild(self):
        close = YearEndClose.objects.create(year=DEC.year, closed_by=self.user)
        FundCarryForward.objects.create(close=close, department=self.fund, closing_balance=D("158.13"))
        recorded = self.je.number
        new = self.credit(JAN)
        JournalEntry.objects.filter(source_id=new.pk, source_type="transaction").delete()
        Department.objects.filter(pk=self.fund.pk).update(income_account="INC_OTHER")
        posting.rebuild()
        self.je.refresh_from_db()
        self.assertEqual(self.je.number, recorded)
        self.assertTrue(self.je.lines.filter(account__system_key="INC_DEVELOPMENT").exists())
        self.assertTrue(JournalLine.objects.filter(entry__date=JAN, account__system_key="INC_OTHER",
                                                   credit=D("158.13")).exists())
        self.assertEqual(compare_sources()["count"], 1)

    def test_moved_source_cannot_replace_a_locked_voucher(self):
        PeriodLock.objects.create(year=DEC.year, month=12, locked_by=self.user)
        Transaction.objects.filter(pk=self.receipt.pk).update(date=JAN)
        posting.rebuild()
        self.je.refresh_from_db()
        self.assertEqual(self.je.date, DEC)
        self.assertEqual(JournalEntry.objects.filter(source_type="transaction").count(), 1)
        self.assertIn("Posting date", compare_sources()["rows"][0]["reason"])
