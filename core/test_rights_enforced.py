"""Every right on /profiles/ does something.

A right that no code checks is a switch wired to nothing: the treasurer ticks
it, and nothing changes. These tests keep every right checked somewhere, and
prove a sample of them open (or close) the pages they name.
"""
import pathlib
import re

from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Profile
from core import rights as R
from core import roles

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP_DIRS = {"node_modules", "migrations", ".git", "static", "staticfiles", "media"}


def _sources():
    for path in ROOT.rglob("*"):
        if path.suffix not in (".py", ".html"):
            continue
        parts = set(path.relative_to(ROOT).parts)
        if parts & SKIP_DIRS:
            continue
        name = path.name
        if name.startswith("test") or name == "rights.py" or "/e2e/" in str(path):
            continue
        yield path


class EveryRightIsCheckedTests(TestCase):
    def test_every_right_is_referenced_outside_its_catalogue(self):
        text = "\n".join(p.read_text(errors="ignore") for p in _sources())
        # rights.py's own checks count (display_phone, display_giver), its
        # catalogue and defaults do not
        own = (ROOT / "core" / "rights.py").read_text()
        text += own[own.index("def has_right"):]
        dead = [k for k in R.RIGHT_KEYS
                if not re.search(rf"""["'.]{k}\b|can\.{k}\b""", text)]
        self.assertEqual(dead, [], "rights no code checks")

    def test_every_right_says_what_it_controls(self):
        self.assertEqual(set(R.RIGHT_CONTROLS), set(R.RIGHT_KEYS))
        self.assertTrue(all(R.RIGHT_CONTROLS.values()))


def _person(name, role=None, rights=None):
    u = User.objects.create_user(name, password="x")
    if role:
        u.groups.add(Group.objects.get_or_create(name=role)[0])
    if rights is not None:
        p = Profile.objects.create(name=f"p-{name}", rights=list(rights))
        p.users.add(u)
    c = Client()
    c.force_login(u)
    return u, c


def _turned_away(resp):
    return resp.status_code in (302, 403) and "/login" not in resp.get("Location", "x")


class RightsOpenPagesTests(TestCase):
    """An auditor (read-only role) is turned away from each page; the same
    auditor with a profile granting the right gets in."""
    PAGES = [
        ("record_giving", "cash_new", []),
        ("manage_members", "member_create", []),
        ("manage_funds", "department_create", []),
        ("manage_assets", "asset_create", []),
        ("lock_periods", "controls", []),
        ("manage_profiles", "user_list", []),
    ]

    def test_auditor_without_the_right_is_turned_away(self):
        _, c = _person("aud", roles.AUDITOR)
        for right, name, args in self.PAGES:
            with self.subTest(right=right):
                self.assertTrue(_turned_away(c.get(reverse(name, args=args))), name)

    def test_the_right_opens_the_page(self):
        base = set(R.GROUP_RIGHTS[roles.AUDITOR])
        for right, name, args in self.PAGES:
            with self.subTest(right=right):
                _, c = _person(f"aud_{right}", roles.AUDITOR, base | {right})
                self.assertEqual(c.get(reverse(name, args=args)).status_code, 200, name)

    def test_roles_keep_their_pages_with_a_narrow_profile(self):
        # a role's own pages stay open whatever the profile ticks
        _, c = _person("asst", roles.ASSISTANT, {"view_reports"})
        self.assertEqual(c.get(reverse("cash_new")).status_code, 200)


class ExpenseDecisionRightsTests(TestCase):
    def _expense(self):
        import datetime as dt
        from decimal import Decimal
        from cashbook.models import Expense
        from departments.models import Department
        fund = Department.objects.create(name="Building", fund_type="LOCAL",
                                         category="MINISTRY")
        return Expense.objects.create(date=dt.date.today(), amount=Decimal("100"),
                                      department=fund, description="Cement",
                                      category="REFRESHMENTS", status="PENDING",
                                      recorded_by=User.objects.create_user("clerk"))

    def test_approve_right_lets_an_assistant_approve(self):
        from cashbook.models import Expense
        exp = self._expense()
        _, plain = _person("a1", roles.ASSISTANT)
        plain.post(reverse("expense_approve", args=[exp.pk]), {"action": "approve"})
        exp.refresh_from_db()
        self.assertNotEqual(exp.status, Expense.Status.APPROVED)
        _, granted = _person("a2", roles.ASSISTANT,
                             R.GROUP_RIGHTS[roles.ASSISTANT] | {"approve_expenses"})
        granted.post(reverse("expense_approve", args=[exp.pk]), {"action": "approve"})
        exp.refresh_from_db()
        self.assertEqual(exp.status, Expense.Status.APPROVED)

    def test_approve_right_does_not_grant_paying(self):
        exp = self._expense()
        _, c = _person("a3", roles.ASSISTANT,
                       R.GROUP_RIGHTS[roles.ASSISTANT] | {"approve_expenses"})
        resp = c.post(reverse("expense_approve", args=[exp.pk]), {"action": "pay"})
        exp.refresh_from_db()
        self.assertNotEqual(str(exp.status).lower(), "paid")
        self.assertTrue(_turned_away(resp))

    def test_pay_only_right_pays_approved_expenses_only(self):
        from cashbook.models import Expense
        exp = self._expense()
        _, c = _person("a4", roles.ASSISTANT,
                       R.GROUP_RIGHTS[roles.ASSISTANT] | {"mark_paid"})
        # pending: refused, and nobody is recorded as approving it
        c.post(reverse("expense_approve", args=[exp.pk]), {"action": "pay"})
        exp.refresh_from_db()
        self.assertEqual(exp.status, Expense.Status.PENDING)
        self.assertIsNone(exp.approved_by_id)
        # once an approver has approved it, the payer can pay it
        approver = User.objects.create_user("approver1")
        exp.status, exp.approved_by = Expense.Status.APPROVED, approver
        exp.save()
        c.post(reverse("expense_approve", args=[exp.pk]), {"action": "pay"})
        exp.refresh_from_db()
        self.assertEqual(exp.status, Expense.Status.PAID)
        self.assertEqual(exp.approved_by_id, approver.id)


class ReportRightsTests(TestCase):
    def test_export_needs_the_export_right(self):
        url = reverse("engine_report", args=["weekly_v2"])
        _, c = _person("ro", roles.AUDITOR,
                       R.GROUP_RIGHTS[roles.AUDITOR] - {"export_reports"})
        page = c.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("export=xlsx", page.content.decode())
        resp = c.get(url + "?export=xlsx")
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn("export", resp["Location"])
        _, ok = _person("ex", roles.AUDITOR)
        self.assertEqual(ok.get(url + "?export=csv").status_code, 200)

    def test_audit_log_needs_view_audit(self):
        url = reverse("engine_report", args=["audit_log_v2"])
        _, c = _person("noaud", roles.AUDITOR,
                       R.GROUP_RIGHTS[roles.AUDITOR] - {"view_audit"})
        self.assertEqual(c.get(url).status_code, 403)
        _, ok = _person("aud", roles.AUDITOR)
        self.assertEqual(ok.get(url).status_code, 200)

    def test_assistants_keep_the_audit_log(self):
        _, c = _person("asst", roles.ASSISTANT)
        url = reverse("engine_report", args=["audit_log_v2"])
        self.assertEqual(c.get(url).status_code, 200)

    def test_member_statement_needs_its_right(self):
        url = reverse("engine_report", args=["member_statement_v2"])
        _, c = _person("nostmt", roles.AUDITOR,
                       R.GROUP_RIGHTS[roles.AUDITOR] - {"view_member_statements"})
        self.assertEqual(c.get(url).status_code, 403)


class ProfilesPageTests(TestCase):
    def setUp(self):
        self.t, self.c = _person("treas", roles.TREASURER)

    def test_page_shows_matrix_and_role_defaults(self):
        Profile.objects.create(name="Counters", rights=["count_envelopes"])
        body = self.c.get(reverse("profile_list")).content.decode()
        self.assertIn('id="matrix"', body)
        self.assertIn("Counters", body)
        self.assertIn(R.RIGHT_CONTROLS["count_envelopes"], body)
        self.assertIn('id="role-only"', body)
        self.assertIn("treas", body)

    def test_duplicate_copies_rights_not_people(self):
        src = Profile.objects.create(name="Counters", rights=["count_envelopes"])
        counter, _ = _person("counter", roles.ASSISTANT)
        src.users.add(counter)
        resp = self.c.post(reverse("profile_clone", args=[src.pk]))
        copy = Profile.objects.get(name="Counters (copy)")
        self.assertRedirects(resp, reverse("profile_edit", args=[copy.pk]),
                             fetch_redirect_response=False)
        self.assertEqual(copy.rights, ["count_envelopes"])
        self.assertEqual(copy.users.count(), 0)
        self.c.post(reverse("profile_clone", args=[src.pk]))
        self.assertTrue(Profile.objects.filter(name="Counters (copy 2)").exists())

    def test_duplicate_of_a_full_length_name_keeps_its_number(self):
        src = Profile.objects.create(name="N" * 60, rights=[])
        for _ in range(3):
            self.c.post(reverse("profile_clone", args=[src.pk]))
        names = set(Profile.objects.exclude(pk=src.pk)
                    .filter(name__startswith="N" * 50)
                    .values_list("name", flat=True))
        self.assertEqual(len(names), 3)
        self.assertTrue(all(len(n) <= 60 for n in names))
        self.assertIn("N" * 53 + " (copy)", names)
        self.assertIn("N" * 51 + " (copy 2)", names)
        self.assertIn("N" * 51 + " (copy 3)", names)

    def test_editor_offers_role_presets_and_explains_replacement(self):
        body = self.c.get(reverse("profile_create")).content.decode()
        self.assertIn('id="rightPreset"', body)
        self.assertIn("role's default rights no longer apply", body)
        self.assertNotIn("on top of whatever their", body)

    def test_profiles_need_manage_profiles(self):
        _, c = _person("aud", roles.AUDITOR)
        self.assertTrue(_turned_away(c.get(reverse("profile_list"))))
