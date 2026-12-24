"""Phase 4: licences, their states and how the app enforces them."""
import datetime as dt
import io
import os
import shutil
import sqlite3
import tempfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import (Client, SimpleTestCase, TestCase, TransactionTestCase,
                         override_settings)
from django.utils import timezone

from core.models import SiteConfig
from tenants import context, licensing, lookup
from tenants.models import Church, ChurchDomain, Licence, LicenceChange, LicenceSettings, Plan

TODAY = dt.date(2027, 3, 10)


def clean_control():
    """The plans the seed migration adds, when the control test database
    was built by migrating."""
    Licence.objects.using("control").all().delete()
    Plan.objects.using("control").all().delete()
    Church.objects.using("control").filter(code__in=("grace", "training-grace")).delete()


def info(**kw):
    base = dict(source="control", plan_name="Standard", modules=frozenset({"budget"}),
                term="annual")
    base.update(kw)
    return licensing.LicenceInfo(**base)


class StateTimelineTests(SimpleTestCase):
    """Every state, from the dates alone."""

    def test_no_end_date_is_always_active(self):
        self.assertEqual(licensing.UNLIMITED.state(TODAY), licensing.ACTIVE)
        self.assertTrue(licensing.UNLIMITED.unlimited)
        self.assertTrue(licensing.UNLIMITED.includes("loans"))
        self.assertEqual(info(ends_on=None).state(TODAY), licensing.ACTIVE)

    def test_a_paid_term_walks_through_every_state(self):
        end = TODAY
        lic = info(ends_on=end)
        day = lambda n: end + dt.timedelta(days=n)  # noqa: E731
        self.assertEqual(lic.state(day(-30)), licensing.ACTIVE)
        self.assertEqual(lic.state(day(-29)), licensing.EXPIRING)   # last 30 days
        self.assertEqual(lic.state(day(0)), licensing.EXPIRING)
        self.assertEqual(lic.state(day(1)), licensing.GRACE)
        self.assertEqual(lic.state(day(14)), licensing.GRACE)
        self.assertEqual(lic.state(day(15)), licensing.READONLY)
        self.assertEqual(lic.state(day(90)), licensing.READONLY)
        self.assertEqual(lic.state(day(91)), licensing.SUSPENDED)
        self.assertEqual(lic.state(day(90 + 365)), licensing.SUSPENDED)
        self.assertEqual(lic.state(day(91 + 365)), licensing.ARCHIVED)

    def test_trial_counts_down_then_lapses_like_a_term(self):
        lic = info(term="trial", ends_on=TODAY + dt.timedelta(days=9))
        self.assertEqual(lic.state(TODAY), licensing.TRIAL)
        self.assertEqual(lic.days_left(TODAY), 10)
        self.assertEqual(lic.state(TODAY + dt.timedelta(days=10)), licensing.GRACE)

    def test_the_lengths_are_settings(self):
        lic = info(ends_on=TODAY, grace_days=3, readonly_until_day=10)
        self.assertEqual(lic.state(TODAY + dt.timedelta(days=4)), licensing.READONLY)
        self.assertEqual(lic.state(TODAY + dt.timedelta(days=11)), licensing.SUSPENDED)

    def test_a_hand_extension_moves_the_end(self):
        lic = info(ends_on=TODAY, extended_until=TODAY + dt.timedelta(days=20))
        self.assertEqual(lic.end, TODAY + dt.timedelta(days=20))
        self.assertEqual(lic.state(TODAY + dt.timedelta(days=16)), licensing.EXPIRING)

    def test_an_untrusted_file_is_read_only_never_locked_out(self):
        self.assertEqual(info(problem="bad").state(TODAY), licensing.READONLY)


class LicenceChangeTests(TestCase):
    databases = {"default", "control"}

    def setUp(self):
        licensing.clear()
        clean_control()
        self.church = Church.objects.using("control").create(
            code="grace", name="Grace", db_name="grace.sqlite3")
        self.standard = Plan.objects.using("control").create(
            code="standard", name="Standard", modules=["budget", "pledges", "payables"],
            monthly_price=Decimal("2500"), annual_price=Decimal("25000"),
            staff_user_limit=5, includes_training=True)
        self.complete = Plan.objects.using("control").create(
            code="complete", name="Complete",
            modules=["budget", "pledges", "payables", "loans", "assets"],
            annual_price=Decimal("60000"))
        self.addCleanup(licensing.clear)

    def _paid(self, ends_on, term=Licence.ANNUAL):
        return Licence.objects.using("control").create(
            church=self.church, plan=self.standard, modules=self.standard.modules,
            term=term, starts_on=ends_on - dt.timedelta(days=364), ends_on=ends_on)

    def test_paying_early_loses_nothing(self):
        lic = self._paid(dt.date(2027, 4, 30))
        licensing.renew(lic, "staff", "Paid INV-1", today=dt.date(2027, 4, 1))
        self.assertEqual(lic.starts_on, dt.date(2027, 5, 1))
        self.assertEqual(lic.ends_on, dt.date(2028, 4, 30))
        self.assertEqual(lic.price, Decimal("25000"))

    def test_paying_in_grace_runs_on_from_the_old_end(self):
        lic = self._paid(dt.date(2027, 4, 30))
        licensing.renew(lic, "staff", "Paid", today=dt.date(2027, 5, 10))
        self.assertEqual(lic.starts_on, dt.date(2027, 5, 1))

    def test_paying_after_grace_starts_on_the_day_of_payment(self):
        lic = self._paid(dt.date(2027, 4, 30))
        licensing.renew(lic, "staff", "Paid", term=Licence.MONTHLY,
                        today=dt.date(2027, 7, 20))
        self.assertEqual((lic.starts_on, lic.ends_on),
                         (dt.date(2027, 7, 20), dt.date(2027, 8, 19)))
        self.assertEqual(lic.price, Decimal("2500"))

    def test_renewal_clears_a_hand_extension_and_counts_from_the_paid_end(self):
        lic = self._paid(dt.date(2027, 4, 30))
        licensing.extend(lic, dt.date(2027, 5, 20), "staff", "Board meets on the 18th")
        licensing.renew(lic, "staff", "Paid", today=dt.date(2027, 5, 19))
        self.assertEqual(lic.starts_on, dt.date(2027, 5, 1))
        self.assertIsNone(lic.extended_until)

    def test_trial_then_payment(self):
        lic = licensing.start_trial(self.church, self.standard, "signup",
                                    today=dt.date(2027, 1, 1))
        self.assertEqual((lic.term, lic.ends_on), (Licence.TRIAL, dt.date(2027, 1, 30)))
        self.assertEqual(lic.staff_user_limit, 5)
        licensing.renew(lic, "staff", "Paid", today=dt.date(2027, 1, 20))
        self.assertEqual((lic.term, lic.starts_on, lic.ends_on),
                         (Licence.ANNUAL, dt.date(2027, 1, 31), dt.date(2028, 1, 30)))

    def test_a_dropped_module_stays_read_only_and_comes_back(self):
        lic = self._paid(dt.date(2027, 4, 30))
        licensing.change_plan(lic, self.complete, "staff", "Upgrade")
        licensing.change_plan(lic, self.standard, "staff", "Downgrade")
        self.assertEqual(sorted(lic.readonly_modules), ["assets", "loans"])
        licensing.set_modules(lic, add=["loans"], by="staff", reason="Add-on")
        self.assertEqual(lic.readonly_modules, ["assets"])
        self.assertIn("loans", lic.modules)

    def test_every_change_is_logged_with_a_reason(self):
        lic = self._paid(dt.date(2027, 4, 30))
        with self.assertRaises(ValueError):
            licensing.extend(lic, dt.date(2027, 5, 9), "staff", "  ")
        licensing.update(lic, "edwin", "More users", staff_user_limit=9)
        change = LicenceChange.objects.using("control").get(licence=lic)
        self.assertEqual((change.by, change.action, change.reason),
                         ("edwin", "update", "More users"))
        self.assertEqual(change.before["staff_user_limit"], None)
        self.assertEqual(change.after["staff_user_limit"], 9)

    def test_a_refused_change_leaves_the_licence_as_it_was(self):
        lic = self._paid(dt.date(2027, 4, 30))
        for call in (lambda: licensing.extend(lic, dt.date(2027, 5, 9), "staff", " "),
                     lambda: licensing.renew(lic, "staff", ""),
                     lambda: licensing.change_plan(lic, self.complete, "staff", ""),
                     lambda: licensing.set_modules(lic, add=["loans"], by="staff"),
                     lambda: licensing.update(lic, "staff", "", staff_user_limit=3),
                     lambda: licensing.make_unlimited(lic, "staff", None)):
            with self.assertRaises(ValueError):
                call()
        lic = Licence.objects.using("control").get(pk=lic.pk)
        self.assertIsNone(lic.extended_until)
        self.assertEqual(lic.ends_on, dt.date(2027, 4, 30))
        self.assertEqual(lic.plan, self.standard)
        self.assertNotIn("loans", lic.modules)
        self.assertFalse(LicenceChange.objects.using("control").filter(licence=lic).exists())

    def test_a_module_cannot_be_licensed_without_the_module_it_needs(self):
        from django.core.exceptions import ValidationError
        lic = self._paid(dt.date(2027, 4, 30))
        with self.assertRaisesMessage(ValueError, "Member portal needs Benevolent"):
            licensing.set_modules(lic, add=["portal"], by="staff", reason="Add-on")
        self.assertNotIn("portal", Licence.objects.using("control").get(pk=lic.pk).modules)
        licensing.set_modules(lic, add=["portal", "benevolent"], by="staff", reason="Add-on")
        self.assertIn("portal", lic.modules)
        plan = Plan(code="lite", name="Lite", modules=["portal"])
        with self.assertRaises(ValidationError):
            plan.full_clean()

    def test_the_seeded_plans_only_list_modules_that_can_work(self):
        import importlib
        from core.modules import missing_dependencies
        seed = importlib.import_module("tenants.migrations.0003_licensing_seed")
        for code, _name, mods, _training, _order in seed.PLANS:
            self.assertEqual(missing_dependencies(mods), [], code)

    def test_a_church_with_no_licence_row_has_everything(self):
        self.assertTrue(licensing.for_church(self.church).unlimited)
        lic = licensing.ensure_licence(self.church)
        self.assertIsNone(lic.ends_on)
        self.assertEqual(licensing.for_church(self.church).state(), licensing.ACTIVE)

    def test_licence_command(self):
        out = io.StringIO()
        call_command("licence", "trial", "grace", "standard", "--reason", "Signup",
                     "--by", "edwin", stdout=out)
        self.assertIn("Trial", out.getvalue())
        call_command("licence", "plan", "standard", "--monthly-price", "3000",
                     "--staff-limit", "none", stdout=io.StringIO())
        self.standard.refresh_from_db(using="control")
        self.assertEqual((self.standard.monthly_price, self.standard.staff_user_limit),
                         (Decimal("3000"), None))
        call_command("licence", "settings", "--grace-days", "21",
                     "--support-contact", "billing@example.org", stdout=io.StringIO())
        self.assertEqual(LicenceSettings.get().grace_days, 21)
        with self.assertRaises(CommandError):
            call_command("licence", "settings", "--readonly-days", "5",
                         stdout=io.StringIO())
        out = io.StringIO()
        call_command("licence", "history", "grace", stdout=out)
        self.assertIn("edwin: Signup", out.getvalue())


class LicenceFileTests(SimpleTestCase):
    def setUp(self):
        self.private, self.public = licensing.generate_keypair()
        self.payload = {"church_code": "own", "church_name": "Own Server Church",
                        "plan_code": "standard", "plan_name": "Standard",
                        "modules": ["budget"], "term": "annual",
                        "starts_on": "2027-01-01", "ends_on": "2027-12-31"}
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(licensing.clear)

    def _write(self, text):
        path = os.path.join(self.tmp, "church.licence")
        with open(path, "w") as fh:
            fh.write(text)
        licensing.clear()
        return path

    def test_a_signed_file_is_accepted_offline(self):
        text = licensing.sign(self.payload, self.private)
        payload = licensing.verify(text, self.public)
        lic = licensing.info_from_payload(payload)
        self.assertEqual(lic.end, dt.date(2027, 12, 31))
        self.assertTrue(lic.includes("budget"))
        self.assertFalse(lic.includes("loans"))

    def test_an_altered_file_or_another_key_is_refused(self):
        text = licensing.sign(self.payload, self.private)
        with self.assertRaises(ValueError):
            licensing.verify(text.replace("2027-12-31", "2099-12-31"), self.public)
        _, other_public = licensing.generate_keypair()
        with self.assertRaises(ValueError):
            licensing.verify(text, other_public)

    def test_single_church_install_reads_its_file(self):
        path = self._write(licensing.sign(self.payload, self.private))
        with override_settings(TREASURY_LICENCE_FILE=path,
                               TREASURY_LICENCE_PUBLIC_KEY=self.public.decode()):
            lic = licensing.current()
            self.assertEqual((lic.source, lic.plan_name), ("file", "Standard"))
            self.assertEqual(licensing.licensed_modules(["budget", "loans"]), {"budget"})

    def test_a_tampered_file_leaves_the_install_read_only(self):
        path = self._write(licensing.sign(self.payload, self.private).replace(
            "Standard", "Complete"))
        with override_settings(TREASURY_LICENCE_FILE=path,
                               TREASURY_LICENCE_PUBLIC_KEY=self.public.decode()):
            lic = licensing.current()
            self.assertEqual(lic.state(), licensing.READONLY)
            self.assertIn("signature", lic.problem)

    def test_an_unreadable_file_leaves_the_install_read_only(self):
        # a folder where the file should be: stat works, open fails
        path = os.path.join(self.tmp, "folder.licence")
        os.mkdir(path)
        licensing.clear()
        with override_settings(TREASURY_LICENCE_FILE=path,
                               TREASURY_LICENCE_PUBLIC_KEY=self.public.decode()):
            lic = licensing.current()
            self.assertEqual(lic.state(), licensing.READONLY)
            self.assertTrue(lic.problem)

    def test_no_file_means_every_module(self):
        with override_settings(TREASURY_LICENCE_FILE=""):
            self.assertTrue(licensing.current().unlimited)


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"])
class LicenceEnforcementTests(TransactionTestCase):
    """A test church through every state, as its users see it."""

    databases = {"default", "control"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="licence-")
        conn = connections["default"]
        conn.ensure_connection()
        cls.path = os.path.join(cls.tmp, "grace.sqlite3")
        dest = sqlite3.connect(cls.path)
        conn.connection.backup(dest)
        dest.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    @classmethod
    def _fixture_setup(cls):
        with context.home_database():
            super()._fixture_setup()

    def _fixture_teardown(self):
        with context.home_database():
            super()._fixture_teardown()

    def setUp(self):
        lookup.clear()
        licensing.clear()
        Church.objects.using("control").filter(code="training-grace").delete()
        clean_control()
        self.addCleanup(lookup.clear)
        self.addCleanup(licensing.clear)
        self.church = Church.objects.using("control").create(
            code="grace", name="Grace", db_name=self.path)
        ChurchDomain.objects.using("control").create(church=self.church, host="grace.test")
        self.plan = Plan.objects.using("control").create(
            code="standard", name="Standard", modules=["budget", "pledges"],
            staff_user_limit=2)
        self.lic = Licence.objects.using("control").create(
            church=self.church, plan=self.plan, modules=["budget", "pledges"],
            readonly_modules=["assets"], term=Licence.ANNUAL, staff_user_limit=2)
        with context.use(self.church):
            from accounts.models import UserAdminLogEntry
            UserAdminLogEntry.objects.all().delete()
            User.objects.all().delete()
            cfg = SiteConfig.get()
            cfg.module_states = {}
            cfg.save()
            self.treasurer = User.objects.create_user("t", password="x", is_superuser=True)
            self.assistant = User.objects.create_user("a", password="x")
            self.assistant.groups.add(Group.objects.get_or_create(name="Assistant")[0])
            self.tc = Client(HTTP_HOST="grace.test")
            self.tc.force_login(self.treasurer)
            self.ac = Client(HTTP_HOST="grace.test")
            self.ac.force_login(self.assistant)

    def _ends_in(self, days, term=Licence.ANNUAL):
        today = timezone.localdate()
        Licence.objects.using("control").filter(pk=self.lic.pk).update(
            term=term, ends_on=today + dt.timedelta(days=days),
            starts_on=today - dt.timedelta(days=300))
        licensing.clear()

    def _post_module_change(self):
        return self.tc.post("/settings/modules/", {"state_budget": "off",
                                                   "state_pledges": "on"})

    def _budget_state(self):
        with context.use(self.church):
            return (SiteConfig.get().module_states or {}).get("budget", "on")

    def test_a_church_moves_through_every_state_and_back_on_payment(self):
        # trial: everyone in the office sees the countdown
        self._ends_in(9, Licence.TRIAL)
        r = self.ac.get("/")
        self.assertContains(r, "Trial of the Standard plan: 10 days left")
        # active: nothing shown but the menu entry
        self._ends_in(200)
        self.assertNotContains(self.tc.get("/"), 'id="licenceBanner"')
        self.assertContains(self.tc.get("/"), 'id="navLicence"')
        # ending soon: the treasurer only
        self._ends_in(10)
        self.assertContains(self.tc.get("/"), "Your licence ends on")
        self.assertNotContains(self.ac.get("/"), 'id="licenceBanner"')
        # grace: everyone, and changes still work
        self._ends_in(-3)
        self.assertContains(self.ac.get("/"), "Everything works until")
        self._post_module_change()
        self.assertEqual(self._budget_state(), "off")
        # read-only: pages open, changes are refused, sign-out still works
        self._ends_in(-20)
        r = self.tc.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "read-only")
        self.tc.post("/settings/modules/", {"state_budget": "on", "state_pledges": "on"})
        self.assertEqual(self._budget_state(), "off")
        self.assertEqual(self.tc.get("/settings/plan/").status_code, 200)
        # the report designer's preview posts the report it is building: let through
        from django.test import RequestFactory
        from django.urls import resolve
        from tenants.middleware import LicenceMiddleware
        req = RequestFactory().post("/reports/designer/preview/")
        req.resolver_match = resolve("/reports/designer/preview/")
        req.church = self.church
        with context.use(self.church):
            self.assertIsNone(LicenceMiddleware(None).process_view(req, None, (), {}))
            req = RequestFactory().post("/settings/modules/")
            req.resolver_match = resolve("/settings/modules/")
            req.church = self.church
            req.user = mock.Mock(is_authenticated=False)
            self.assertEqual(
                LicenceMiddleware(None).process_view(req, None, (), {}).status_code, 403)
        # suspended: only renewal and the data download
        self._ends_in(-100)
        r = self.tc.get("/")
        self.assertEqual(r.status_code, 402)
        self.assertContains(r, "Download all our data", status_code=402)
        self.assertEqual(self.ac.get("/").status_code, 402)
        self.assertNotContains(self.ac.get("/"), "Download all our data", status_code=402)
        self.assertEqual(self.tc.get("/settings/plan/").status_code, 200)
        self.assertEqual(self.tc.get("/backup/data-export/").status_code, 200)
        # paid: active again at once
        licensing.renew(Licence.objects.using("control").get(pk=self.lic.pk),
                        "platform", "Paid INV-0001")
        self.assertEqual(self.tc.get("/").status_code, 200)
        self.assertNotContains(self.tc.get("/"), 'id="licenceBanner"')

    def test_modules_follow_the_licence(self):
        self._ends_in(200)
        from core import modules
        with context.use(self.church):
            st = modules.states()
        self.assertEqual(st["budget"], modules.ON)
        self.assertEqual(st["loans"], modules.OFF)          # never licensed
        self.assertEqual(st["assets"], modules.READONLY)    # left the licence
        self.assertEqual(self.tc.get("/loans/").status_code, 404)
        r = self.tc.get("/settings/plan/")
        self.assertContains(r, "No longer in the plan: read-only")
        self.assertContains(r, "Not in the plan")

    def test_the_office_user_limit(self):
        self._ends_in(200)
        from accounts.forms import NewUserForm
        with context.use(self.church):
            data = {"username": "new", "password1": "Very-long-pass-123",
                    "password2": "Very-long-pass-123", "role": "Assistant"}
            form = NewUserForm(data=data)
            self.assertTrue(form.is_valid(), form.errors)   # 1 of 2 in use
            form.save()
            form = NewUserForm(data=dict(data, username="third"))
            self.assertFalse(form.is_valid())
            self.assertIn("Your plan allows 2 office users", str(form.errors))
            # a portal member never counts
            form = NewUserForm(data=dict(data, username="member", role="Member"))
            form.is_valid()
            self.assertNotIn("Your plan allows", str(form.errors))
            self.assertEqual(User.objects.count(), 3)       # nobody was removed

    def test_the_office_user_limit_in_the_django_admin(self):
        self._ends_in(200)
        from accounts.admin import LicensedUserChangeForm
        with context.use(self.church):
            other = User.objects.create_user("other", password="x")
            office = Group.objects.get_or_create(name="Assistant")[0]
            extra = User.objects.create_user("extra", password="x")
            extra.groups.add(office)                       # 2 of 2 now in use
            form = LicensedUserChangeForm(instance=other, data={
                "username": "other", "is_active": "on", "groups": [office.pk],
                "date_joined_0": "2026-01-01", "date_joined_1": "00:00:00"})
            self.assertFalse(form.is_valid())
            self.assertIn("Your plan allows 2 office users", str(form.errors))

    def test_jobs_wait_while_suspended_but_backups_run(self):
        from core.management.commands.run_jobs import run_for_every_church
        self._ends_in(-100)
        with mock.patch("core.services.jobs.run_pending") as pending, \
                mock.patch("core.services.offsite.tick") as tick:
            run_for_every_church(30)
        pending.assert_not_called()
        tick.assert_called_once()
        self._ends_in(-20)
        self.assertEqual(licensing.for_church(self.church).state(), licensing.READONLY)
        with mock.patch("core.services.jobs.run_pending") as pending, \
                mock.patch("core.services.offsite.tick") as tick:
            run_for_every_church(30)          # read-only: nothing may be added
        pending.assert_not_called()
        tick.assert_called_once()
        out = io.StringIO()
        with mock.patch("tenants.management.commands.each_church.call_command") as run:
            from tenants.management.commands.each_church import Command
            cmd = Command(stdout=out)
            cmd._run("run_depreciation", [])
            run.assert_not_called()
            cmd._run("backup_db", [])
            run.assert_called_once()
        self.assertIn("skipped", out.getvalue())

    def test_a_church_with_no_licence_row_sees_no_difference(self):
        Licence.objects.using("control").all().delete()
        licensing.clear()
        r = self.tc.get("/")
        self.assertNotContains(r, 'id="licenceBanner"')
        self.assertNotContains(r, 'id="navLicence"')     # the menu is as it was
        from core import modules
        with context.use(self.church):
            self.assertTrue(all(s == modules.ON for s in modules.states().values()))
        self.assertContains(self.tc.get("/settings/plan/"), "Every module, with no end date")

    def test_a_training_copy_uses_its_parents_licence(self):
        train = Church.objects.using("control").create(
            code="training-grace", name="Grace (training)", is_training=True,
            parent=self.church, db_name=self.path + ".t")
        self._ends_in(-20)
        self.assertEqual(licensing.for_church(train).state(), licensing.READONLY)


class SingleChurchModeTests(TestCase):
    def test_a_suspended_licence_file_holds_queued_work_but_not_backups(self):
        from core.management.commands.run_jobs import Command
        lapsed = info(ends_on=timezone.localdate() - dt.timedelta(days=200))
        with mock.patch.object(licensing, "current", return_value=lapsed), \
                mock.patch("core.services.jobs.run_pending") as pending, \
                mock.patch("core.services.offsite.tick") as tick:
            Command(stdout=io.StringIO()).handle(seconds=5)
        pending.assert_not_called()
        tick.assert_called_once()

    def test_kws_today_has_every_module_and_never_touches_the_control_database(self):
        licensing.clear()
        with mock.patch.object(licensing, "_load") as load:
            self.assertTrue(licensing.current().unlimited)
            from core import modules
            self.assertTrue(all(s == modules.ON for s in modules.states().values()))
        load.assert_not_called()
