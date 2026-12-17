"""B2: the claimant register.

The rule that matters most: the claimant text typed on existing expenses and
advances is never rewritten. Records only gather rows whose text matches one
of their spellings, and every grouping can be undone.
"""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.roles import ASSISTANT, AUDITOR, TREASURER
from departments.models import Department
from members.models import Member

from .models import Claimant, ClaimantAlias, Expense, StaffAdvance
from .services import claimants as svc

TODAY = dt.date.today()


class ClaimantBase(TestCase):
    def setUp(self):
        self.tr = User.objects.create_user("cl_tr", password="x")
        self.tr.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.asst = User.objects.create_user("cl_as", password="x")
        self.asst.groups.add(Group.objects.get_or_create(name=ASSISTANT)[0])
        self.aud = User.objects.create_user("cl_au", password="x")
        self.aud.groups.add(Group.objects.get_or_create(name=AUDITOR)[0])
        self.fund = Department.objects.create(
            name="Youth", slug="cl-youth", fund_type=Department.FundType.LOCAL,
            category=Department.Category.MINISTRY, show_in_expenses=True)

    def exp(self, claimant, amount, status=Expense.Status.PAID, **kw):
        return Expense.objects.create(date=kw.pop("date", TODAY), department=self.fund,
                                      description=kw.pop("description", "Fuel"),
                                      amount=Decimal(amount), status=status,
                                      claimant=claimant, recorded_by=self.tr, **kw)

    def adv(self, name, amount):
        return StaffAdvance.objects.create(
            staff_name=name, department=self.fund, amount=Decimal(amount),
            date_issued=TODAY, purpose="Trip", method="CASH",
            from_petty_cash=False, issued_by=self.tr)


class ExistingDataTests(ClaimantBase):
    def test_existing_rows_are_untouched_until_a_record_is_confirmed(self):
        e = self.exp("john motari", "500")
        self.assertIsNone(e.claimant_record_id)
        before = e.history.count()
        c, n = svc.create("John Motari", user=self.tr)
        e.refresh_from_db()
        self.assertEqual(n, 1)
        self.assertEqual(e.claimant_record_id, c.pk)
        self.assertEqual(e.claimant, "john motari")  # text unchanged
        self.assertEqual(e.history.count(), before)   # no history row written

    def test_word_order_and_punctuation_are_ignored(self):
        c, _ = svc.create("John Motari")
        e = self.exp("MOTARI, John.", "10")
        self.assertEqual(e.claimant_record_id, c.pk)

    def test_new_expense_links_and_unlinks_as_the_text_changes(self):
        c, _ = svc.create("Ruth Momanyi")
        e = self.exp("Ruth Momanyi", "10")
        self.assertEqual(e.claimant_record_id, c.pk)
        e.claimant = "Someone Else"
        e.save()
        self.assertIsNone(e.claimant_record_id)
        e.claimant = "momanyi ruth"
        e.save(update_fields=["claimant"])
        e.refresh_from_db()
        self.assertEqual(e.claimant_record_id, c.pk)

    def test_advances_follow_staff_name(self):
        c, _ = svc.create("Peter Kim")
        a = self.adv("peter kim", "2000")
        self.assertEqual(a.claimant_record_id, c.pk)

    def test_one_spelling_belongs_to_one_record(self):
        svc.create("Mary Atieno")
        with self.assertRaises(svc.ClaimantError):
            svc.create("Atieno Mary")


class StatementTests(ClaimantBase):
    def test_statement_totals_by_status_and_open_advances(self):
        c, _ = svc.create("Peter Kim")
        self.exp("Peter Kim", "100", Expense.Status.PAID)
        self.exp("peter kim", "40", Expense.Status.APPROVED)
        self.exp("Kim Peter", "25", Expense.Status.PENDING)
        self.exp("Peter Kim", "999", Expense.Status.REJECTED)
        self.exp("Other", "777")
        self.adv("Peter Kim", "300")
        st = svc.statement(c)
        self.assertEqual(st["paid"], Decimal("100"))
        self.assertEqual(st["approved"], Decimal("40"))
        self.assertEqual(st["pending"], Decimal("25"))
        self.assertEqual(st["rejected_count"], 1)
        self.assertEqual(st["advance_outstanding"], Decimal("300"))

    def test_page_and_csv(self):
        c, _ = svc.create("Peter Kim")
        self.exp("=cmd Peter Kim", "100")  # not this claimant: different key
        self.exp("peter kim", "100", description="=HYPERLINK(x)", voucher_no="=SUM(A1)")
        self.client.force_login(self.aud)
        r = self.client.get(reverse("claimant_detail", args=[c.pk]))
        self.assertContains(r, 'id="claimantStatement"')
        self.assertNotContains(r, 'id="claimantMerge"')  # read-only role
        r = self.client.get(reverse("claimant_detail", args=[c.pk]) + "?export=csv")
        body = r.content.decode()
        self.assertIn("'=HYPERLINK(x)", body)
        self.assertIn("'=SUM(A1)", body)
        self.assertNotIn(",=SUM(A1)", body)
        self.assertEqual(r["Content-Type"], "text/csv")

    def test_list_totals_are_not_multiplied_by_spellings(self):
        c, _ = svc.create("Peter Kim", extra_spellings=["Pete Kim", "P Kim"])
        self.exp("Peter Kim", "100")
        self.client.force_login(self.tr)
        r = self.client.get(reverse("claimant_list"))
        row = [x for x in r.context["page"] if x.pk == c.pk][0]
        self.assertEqual(row.paid, Decimal("100"))
        self.assertEqual(row.n_spellings, 3)

    def test_expense_detail_links_to_statement(self):
        c, _ = svc.create("Peter Kim")
        e = self.exp("Peter Kim", "100")
        self.client.force_login(self.tr)
        r = self.client.get(reverse("expense_detail", args=[e.pk]))
        self.assertContains(r, reverse("claimant_detail", args=[c.pk]))


class SuggestionTests(ClaimantBase):
    def test_groups_spellings_and_matches_members(self):
        Member.objects.create(name="John Motari")
        self.exp("John Motari", "100")
        self.exp("motari john", "50")
        self.adv("JOHN MOTARI", "10")
        g = [x for x in svc.suggestions() if x["key"] == "JOHN MOTARI"][0]
        self.assertEqual(g["expenses"], 2)
        self.assertEqual(g["advances"], 1)
        self.assertEqual(g["total"], Decimal("150"))
        self.assertEqual(g["kind"], Claimant.Kind.MEMBER)
        self.assertIsNotNone(g["member"])

    def test_confirm_creates_and_links_only_ticked(self):
        m = Member.objects.create(name="John Motari")
        e1 = self.exp("John Motari", "100")
        e2 = self.exp("Jane Doe", "50")
        self.client.force_login(self.tr)
        r = self.client.get(reverse("claimant_suggestions"))
        self.assertContains(r, 'id="suggestTable"')
        self.client.post(reverse("claimant_suggestions"), {
            "key": ["JOHN MOTARI"], "name_JOHN MOTARI": "John Motari",
            "kind_JOHN MOTARI": "MEMBER", "member_JOHN MOTARI": m.pk})
        e1.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual(e1.claimant_record.member, m)
        self.assertIsNone(e2.claimant_record_id)
        self.assertEqual(Claimant.objects.count(), 1)

    def test_confirm_into_existing_record_adds_spelling(self):
        c, _ = svc.create("John Motari")
        e = self.exp("Jon Motari", "10")
        self.client.force_login(self.tr)
        self.client.post(reverse("claimant_suggestions"), {
            "key": ["JON MOTARI"], "into_JON MOTARI": c.pk})
        e.refresh_from_db()
        self.assertEqual(e.claimant_record_id, c.pk)
        self.assertEqual(e.claimant, "Jon Motari")

    def test_setup_is_treasurer_only(self):
        self.client.force_login(self.asst)
        self.assertNotEqual(self.client.get(reverse("claimant_suggestions")).status_code, 200)
        self.client.post(reverse("claimant_create"), {"name": "X Y"})
        self.assertFalse(Claimant.objects.exists())


class MergeTests(ClaimantBase):
    def test_merge_and_undo_restore_everything(self):
        a, _ = svc.create("John Motari", extra_spellings=["J Motari"])
        b, _ = svc.create("Jon Motari")
        ea = self.exp("J Motari", "10")
        eb = self.exp("Jon Motari", "20")
        svc.merge(b, a)
        eb.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(eb.claimant_record_id, a.pk)
        self.assertFalse(b.active)
        self.assertEqual(b.merged_into, a)
        self.assertEqual(svc.statement(a)["paid"], Decimal("30"))
        svc.unmerge(b)
        eb.refresh_from_db()
        ea.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(eb.claimant_record_id, b.pk)
        self.assertEqual(ea.claimant_record_id, a.pk)
        self.assertTrue(b.active)
        self.assertEqual(set(b.aliases.values_list("name", flat=True)), {"Jon Motari"})
        self.assertEqual(eb.claimant, "Jon Motari")

    def test_undo_takes_back_copied_identity_fields(self):
        a, _ = svc.create("Grace Wanjiru")
        b, _ = svc.create("Grace W")
        b.phone = "0711000000"
        b.save()
        svc.merge(b, a)
        a.refresh_from_db()
        self.assertEqual(a.phone, "0711000000")
        svc.unmerge(Claimant.objects.get(pk=b.pk))
        a.refresh_from_db()
        self.assertEqual(a.phone, "")
        # a field edited by hand after the merge is left alone
        c, _ = svc.create("Grace Wa")
        c.phone = "0722000000"
        c.save()
        svc.merge(c, a)
        a.refresh_from_db()
        a.phone = "0733000000"
        a.save()
        svc.unmerge(Claimant.objects.get(pk=c.pk))
        a.refresh_from_db()
        self.assertEqual(a.phone, "0733000000")

    def test_chained_merges_undo_in_turn(self):
        a, _ = svc.create("Aa Bb")
        b, _ = svc.create("Cc Dd")
        c, _ = svc.create("Ee Ff")
        svc.merge(a, b)
        svc.merge(b, c)
        a.refresh_from_db()
        self.assertEqual(a.merged_into, c)
        svc.unmerge(b)
        self.assertEqual(ClaimantAlias.objects.get(name="Cc Dd").claimant, b)
        self.assertEqual(ClaimantAlias.objects.get(name="Aa Bb").claimant, c)
        svc.unmerge(Claimant.objects.get(pk=a.pk))
        self.assertEqual(ClaimantAlias.objects.get(name="Aa Bb").claimant_id, a.pk)

    def test_split_off_a_wrong_spelling(self):
        a, _ = svc.create("Peter Kim")
        svc.add_spelling(a, "Peter Kimani")
        e = self.exp("Peter Kimani", "10")
        self.assertEqual(e.claimant_record_id, a.pk)
        alias = ClaimantAlias.objects.get(name="Peter Kimani")
        self.client.force_login(self.tr)
        self.client.post(reverse("claimant_save", args=[a.pk]),
                         {"action": "split", "alias": alias.pk})
        e.refresh_from_db()
        self.assertNotEqual(e.claimant_record_id, a.pk)
        self.assertEqual(e.claimant_record.name, "Peter Kimani")

    def test_rename_keeps_old_spelling(self):
        a, _ = svc.create("Pete Kim")
        e = self.exp("Pete Kim", "10")
        self.client.force_login(self.tr)
        self.client.post(reverse("claimant_save", args=[a.pk]), {
            "action": "update", "name": "Peter Kim", "kind": "STAFF", "active": "on"})
        a.refresh_from_db()
        e.refresh_from_db()
        self.assertEqual(a.name, "Peter Kim")
        self.assertEqual(e.claimant_record_id, a.pk)


class SearchAndFormTests(ClaimantBase):
    def test_search_lists_claimants_before_members_without_duplicates(self):
        m = Member.objects.create(name="Grace Wanjiru")
        Member.objects.create(name="Grace Otieno")
        svc.create("Grace Wanjiru", kind=Claimant.Kind.MEMBER, member=m)
        self.client.force_login(self.asst)
        d = self.client.get(reverse("claimant_search"), {"q": "grace"}).json()["results"]
        self.assertEqual(d[0]["source"], "claimant")
        self.assertEqual([r["name"].upper() for r in d].count("GRACE WANJIRU"), 1)
        self.assertIn("GRACE OTIENO", [r["name"].upper() for r in d])

    def test_expense_form_uses_register_search(self):
        self.client.force_login(self.tr)
        r = self.client.get(reverse("expense_create"))
        self.assertContains(r, reverse("claimant_search"))
        self.assertNotContains(r, "it.innerHTML=`${m.name}")

    def test_nav_has_claimants(self):
        self.client.force_login(self.tr)
        r = self.client.get(reverse("claimant_list"))
        self.assertContains(r, 'id="navClaimants"')
        self.assertContains(r, 'id="claimantSetupPrompt"', count=0)
        self.exp("New Person", "5")
        r = self.client.get(reverse("claimant_list"))
        self.assertContains(r, 'id="claimantSetupPrompt"')
