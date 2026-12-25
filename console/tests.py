"""Phase 6: the platform console, provisioning, signup, support login,
releases, announcements and the console's billing pages."""
import datetime as dt
import os
import re
import shutil
import sqlite3
import tempfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import CommandError
from django.db import connections
from django.http import HttpResponse
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from console import auth, infographics, provision
from console.models import (Announcement, AuditEntry, MigrationRun, PlatformSettings,
                            ProvisionJob, Signup, StaffUser, SupportSession)
from tenants import context, licensing, lookup
from tenants.models import Church, ChurchDomain, Licence, Plan

PLATFORM = "admin.example.test"


def make_staff(username="edwin", password="Correct-horse-9", owner=True, **kw):
    s = StaffUser(username=username, full_name=username.title(), is_owner=owner, **kw)
    s.set_password(password)
    s.save(using="control")
    return s


def staff_client(staff):
    c = Client(HTTP_HOST=PLATFORM)
    response = auth.login(HttpResponse(), staff)
    c.cookies[auth.COOKIE] = response.cookies[auth.COOKIE].value
    return c


def clean_control():
    from billing.models import (ChurchBilling, CreditNote, Invoice, Payment, PaymentPrompt,
                                ReminderLog)
    for model in (SupportSession, AuditEntry, MigrationRun, ProvisionJob, Signup,
                  Announcement, ReminderLog, PaymentPrompt, Payment, CreditNote, Invoice,
                  ChurchBilling):
        model.objects.using("control").all().delete()
    from console.models import ChurchUsage
    ChurchUsage.objects.using("control").all().delete()
    Licence.objects.using("control").all().delete()
    Church.objects.using("control").filter(parent__isnull=False).delete()
    Church.objects.using("control").all().delete()
    Plan.objects.using("control").all().delete()
    StaffUser.objects.using("control").all().delete()
    PlatformSettings.objects.using("control").all().delete()
    licensing.clear()
    lookup.clear()


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class ConsoleAuthTests(TestCase):
    databases = {"control"}

    def setUp(self):
        clean_control()
        self.staff = make_staff()

    def test_signed_out_staff_go_to_the_login_page(self):
        r = Client(HTTP_HOST=PLATFORM).get("/console/churches/")
        self.assertRedirects(r, "/console/login/?next=/console/churches/",
                             fetch_redirect_response=False)

    def test_login_wrong_password_locks_after_five_tries(self):
        c = Client(HTTP_HOST=PLATFORM)
        for _ in range(5):
            r = c.post("/console/login/", {"username": "edwin", "password": "nope"})
            self.assertContains(r, "not right")
        r = c.post("/console/login/", {"username": "edwin", "password": "Correct-horse-9"})
        self.assertContains(r, "Too many wrong tries")
        StaffUser.objects.using("control").update(locked_until=None)
        r = c.post("/console/login/?next=/console/plans/",
                   {"username": "edwin", "password": "Correct-horse-9",
                    "next": "/console/plans/"})
        self.assertRedirects(r, "/console/plans/", fetch_redirect_response=False)
        self.assertEqual(c.get("/console/").status_code, 200)
        self.assertTrue(AuditEntry.objects.using("control").filter(action="staff.login").exists())

    def test_next_never_leaves_the_console(self):
        c = Client(HTTP_HOST=PLATFORM)
        r = c.post("/console/login/", {"username": "edwin", "password": "Correct-horse-9",
                                       "next": "https://evil.example/"})
        self.assertRedirects(r, "/console/", fetch_redirect_response=False)

    def test_authenticator_code_is_needed_once_set(self):
        import pyotp
        secret = pyotp.random_base32()
        self.staff.totp_secret = secret
        self.staff.save(using="control")
        c = Client(HTTP_HOST=PLATFORM)
        r = c.post("/console/login/", {"username": "edwin", "password": "Correct-horse-9"})
        self.assertContains(r, "authenticator app is not right")
        r = c.post("/console/login/", {"username": "edwin", "password": "Correct-horse-9",
                                       "code": pyotp.TOTP(secret).now()})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(StaffUser.objects.using("control").get().totp_secret, secret)

    def test_signing_out_everywhere_and_switching_off(self):
        c = staff_client(self.staff)
        self.assertEqual(c.get("/console/").status_code, 200)
        self.staff.session_epoch += 1
        self.staff.save(using="control")
        self.assertEqual(c.get("/console/").status_code, 302)

    def test_only_owners_manage_staff(self):
        helper = make_staff("helper", owner=False)
        self.assertEqual(staff_client(helper).get("/console/staff/").status_code, 403)
        c = staff_client(self.staff)
        r = c.post("/console/staff/", {"action": "add", "username": "anne",
                                       "full_name": "Anne", "password": "Another-long-pass-7"})
        self.assertEqual(r.status_code, 302)
        anne = StaffUser.objects.using("control").get(username="anne")
        self.assertFalse(anne.is_owner)
        self.assertTrue(anne.check_password("Another-long-pass-7"))

    def test_a_church_login_cookie_never_opens_the_console(self):
        c = Client(HTTP_HOST=PLATFORM)
        c.cookies[auth.COOKIE] = "forged"
        self.assertEqual(c.get("/console/").status_code, 302)

    def test_every_console_page_opens(self):
        c = staff_client(self.staff)
        for url in ("/console/", "/console/churches/", "/console/churches/new/",
                    "/console/users/", "/console/cases/", "/console/cases/new/",
                    "/console/signups/", "/console/billing/", "/console/billing/payments/",
                    "/console/billing/reminders/", "/console/billing/reports/",
                    "/console/billing/settings/", "/console/plans/", "/console/releases/",
                    "/console/health/", "/console/announcements/", "/console/staff/",
                    "/console/settings/", "/console/audit/", "/console/account/",
                    "/terms/", "/privacy/", "/dpa/", "/signup/"):
            self.assertEqual(c.get(url).status_code, 200, url)

    # ------------------------------------------------ the overview and the lists

    def _church(self, code, days=None, term="annual", **kw):
        """A registered church whose licence ends in ``days`` (None: never)."""
        church = Church(code=code, name=f"{code.title()} SDA Church",
                        db_name=f"unused-{code}", **kw)
        church.save(using="control")
        ChurchDomain(church=church, host=f"{code}.example.test",
                     is_primary=True).save(using="control")
        end = timezone.localdate() + dt.timedelta(days=days) if days is not None else None
        Licence(church=church, term=term if end else "open", modules=["budget"],
                starts_on=timezone.localdate(), ends_on=end,
                staff_user_limit=4).save(using="control")
        licensing.clear()
        return church

    def test_the_overview_is_calm_when_nothing_waits(self):
        ps = PlatformSettings.get()
        ps.last_jobs_run = timezone.now()
        ps.save(using="control")
        r = staff_client(self.staff).get("/console/")
        self.assertContains(r, "Nothing needs you")
        self.assertContains(r, "No payments in the last 12 months")

    def test_the_overview_lists_what_needs_doing_worst_first(self):
        from billing.models import Invoice, Payment
        from console import overview
        today = timezone.localdate()
        self._church("alpha", 200)
        held = self._church("beta", -40, update_held=True)
        # an archived church's old licence is not something to act on
        self._church("gone", -300, status=Church.ARCHIVED)
        Invoice.objects.using("control").create(
            church=held, number="INV-1", status=Invoice.SENT, total=Decimal("25000"),
            issue_date=today - dt.timedelta(days=30), due_date=today - dt.timedelta(days=9))
        Payment.objects.using("control").create(
            method="bank", amount=Decimal("500"), received_at=timezone.now())
        ProvisionJob.objects.using("control").create(
            code="hope", church_name="Hope", host="hope.example.test", licence="open",
            treasurer_name="M", treasurer_email="m@x.example",
            status=ProvisionJob.FAILED, error="disk full")
        Signup.objects.using("control").create(
            church_name="Grace", code="grace", contact_name="M", email="m@y.example",
            phone="0700000000", terms_version="1", accepted_at=timezone.now(),
            status=Signup.PENDING)
        ctx = overview.context()
        self.assertEqual([t["title"] for t in ctx["todo"]], [
            "An update failed for 1 church", "The scheduled jobs have never run here",
            "Setting up Hope failed", "1 signup to approve", "1 payment to match",
            "1 invoice overdue", "1 licence past the end date"])
        self.assertIn("KES 25,000 from Beta SDA Church", ctx["todo"][5]["detail"])
        self.assertEqual(ctx["churches"], 2)
        self.assertEqual({s["key"]: s["n"] for s in ctx["states"]},
                         {"active": 1, "readonly": 1})
        r = staff_client(self.staff).get("/console/")
        self.assertContains(r, "Needs your attention")
        self.assertContains(r, 'title="1 waiting"', count=3)   # the menu's numbers

    def test_the_overview_says_when_the_scheduled_jobs_stopped(self):
        ps = PlatformSettings.get()
        ps.last_jobs_run = timezone.now() - dt.timedelta(hours=2)
        ps.save(using="control")
        self.assertContains(staff_client(self.staff).get("/console/"),
                            "The scheduled jobs have stopped")

    def test_the_income_columns_share_one_scale_with_the_year_before(self):
        rows = [{"month": "2026-11", "received": Decimal("0")},
                {"month": "2026-12", "received": Decimal("135000")}]
        chart = infographics.income_columns(rows)
        self.assertEqual((chart["top"], chart["half"]), ("150K", "75K"))
        self.assertEqual([b["height"] for b in chart["bars"]], ["0", "90"])
        self.assertFalse(chart["ghosts"])
        self.assertFalse(infographics.income_columns(rows[:1])["any"])
        before = [{"month": "2025-11", "received": Decimal("300000")},
                  {"month": "2025-12", "received": Decimal("30000")}]
        chart = infographics.income_columns(rows, before)
        self.assertEqual(chart["top"], "300K")
        self.assertEqual([(b["height"], b["ghost"]) for b in chart["bars"]],
                         [("0", "100"), ("45", "10")])

    def test_the_ring_goes_all_the_way_round(self):
        arcs = infographics.ring([{"key": "active", "n": 3}, {"key": "trial", "n": 1},
                                  {"key": "grace", "n": 0}])
        self.assertEqual([(a["key"], a["dash"], a["offset"]) for a in arcs],
                         [("active", "73.8", "0"), ("trial", "23.8", "-75")])
        self.assertEqual(infographics.ring([{"key": "active", "n": 2}])[0]["dash"], "100")

    def test_the_runway_keeps_its_labels_apart(self):
        today = dt.date(2026, 12, 24)

        def end(name, days):
            return {"name": name, "end": today + dt.timedelta(days=days)}

        r = infographics.runway([
            end("Long ago", -46), end("First", -45), end("Yesterday", -1), end("Today", 0),
            end("Soon", 3), end("Last", 90), end("Too far", 91)], today)
        self.assertEqual([m["name"] for m in r["marks"]],
                         ["First", "Yesterday", "Today", "Soon", "Last"])
        at = {m["name"]: (m["left"], m["lane"], m["flip"]) for m in r["marks"]}
        self.assertEqual(at["First"], ("0", 0, False))
        self.assertTrue(at["Yesterday"][2])      # written away from today's line
        self.assertEqual(at["Today"][0], r["today"])
        self.assertNotEqual(at["Today"][1], at["Soon"][1])
        self.assertEqual(at["Last"][0], "100")
        self.assertTrue(at["Last"][2])           # and never off the edge
        self.assertEqual((r["earlier"], r["more"]), (1, 0))
        self.assertEqual([t["day"].month for t in r["ticks"]], [12, 1, 2, 3])

    def test_the_ways_to_pay_count_m_pesa_once(self):
        ways = infographics.ways_to_pay(
            [("mpesa_c2b", Decimal("100"), 1), ("bank", Decimal("250"), 2),
             ("mpesa_stk", Decimal("150"), 3)], {"bank": "Bank transfer"})
        self.assertEqual([(w["label"], w["percent"], w["n"]) for w in ways],
                         [("M-Pesa", 50, 4), ("Bank transfer", 50, 2)])

    def test_a_church_nobody_signs_in_to_is_quiet(self):
        now = timezone.now()
        work = infographics.at_work([
            {"name": "A", "gifts": 5, "last": now},
            {"name": "B", "gifts": 10, "last": now - dt.timedelta(days=14)},
            {"name": "C", "gifts": 0, "last": None}], now)
        self.assertEqual([(r["name"], r["width"]) for r in work["rows"]],
                         [("B", "100"), ("A", "50"), ("C", "0")])
        self.assertEqual([r["name"] for r in work["quiet"]], ["B", "C"])

    def test_the_overview_draws_the_money(self):
        """The figures and pictures agree with the invoices and payments."""
        from billing.models import Invoice, Payment
        from console import overview
        from console.models import ChurchUsage
        today = timezone.localdate()
        a, b = self._church("alpha", 30), self._church("beta", 200)
        self._church("shut", -400)
        for church, price, term in ((a, "25000", "annual"), (b, "1000", "monthly")):
            lic = Licence.objects.using("control").get(church=church)
            lic.price, lic.term = Decimal(price), term
            lic.save(using="control")
        Licence.objects.using("control").filter(church__code="shut").update(price=9999)
        paid = Invoice.objects.using("control").create(
            church=a, number="INV-1", status=Invoice.PAID, total=Decimal("30000"),
            amount_paid=Decimal("30000"), issue_date=today, due_date=today)
        Invoice.objects.using("control").create(
            church=b, number="INV-2", status=Invoice.SENT, total=Decimal("10000"),
            issue_date=today - dt.timedelta(days=20), due_date=today - dt.timedelta(days=1))
        Payment.objects.using("control").create(
            church=a, invoice=paid, method="bank", amount=Decimal("30000"),
            received_at=timezone.now())
        ChurchUsage.objects.using("control").create(
            church=a, members=120, office_users=2, transactions_month=7,
            last_activity=timezone.now(), measured_at=timezone.now(), reachable=False)
        ctx = overview.context()
        self.assertEqual(ctx["value"]["total"], Decimal("37000"))   # the shut one is left out
        self.assertEqual((ctx["renewals"], ctx["renewals_count"]), (Decimal("25000"), 1))
        self.assertEqual(ctx["money"]["percent"], 75)
        self.assertEqual({p["key"]: p["amount"] for p in ctx["money"]["parts"]},
                         {"paid": 30000, "waiting": 0, "overdue": 10000})
        self.assertEqual((ctx["members"], ctx["gifts"], ctx["seats_used"], ctx["seats"]),
                         (120, 7, 2, 4))
        self.assertIsNone(ctx["growth"])          # no year before to compare with
        self.assertEqual([s["name"] for s in ctx["down"]],
                         ["Scheduled jobs", "Daily billing", "Church databases"])
        r = staff_client(self.staff).get("/console/")
        self.assertContains(r, "Bank transfer")
        self.assertContains(r, 'class="st-active"')
        self.assertContains(r, "worth KES 25,000 if they renew")

    def test_churches_are_filtered_by_licence_state(self):
        a = self._church("alpha", 200)
        self._church("beta", 10, term="trial")
        self._church("gone", 200, status=Church.ARCHIVED)
        copy = Church(code="training-alpha", name="Alpha copy", db_name="unused-t",
                      is_training=True, parent=a)
        copy.save(using="control")
        c = staff_client(self.staff)
        r = c.get("/console/churches/")
        self.assertContains(r, "Alpha SDA Church")
        self.assertContains(r, "Beta SDA Church")
        self.assertNotContains(r, "Gone SDA Church")
        self.assertContains(c.get("/console/churches/?show=all"), "Gone SDA Church")
        r = c.get("/console/churches/?state=trial")
        self.assertContains(r, "Beta SDA Church")
        self.assertNotContains(r, "Alpha SDA Church")
        r = c.get("/console/churches/?state=active")
        self.assertContains(r, "Alpha SDA Church")
        self.assertNotContains(r, "Alpha copy")
        self.assertContains(c.get("/console/churches/?state=training"), "Alpha copy")
        # a state nobody has, or a made-up one, never breaks the page
        self.assertContains(c.get("/console/churches/?state=grace"), "No church matches")
        self.assertContains(c.get("/console/churches/?state=nope"), "Alpha SDA Church")

    def test_a_change_comes_back_to_its_tab(self):
        self._church("alpha", 200)
        c = staff_client(self.staff)
        for action, data, tab in (("contact", {"email": "a@b.example"}, "billing"),
                                  ("plan", {}, "licence"),
                                  ("domain_add", {"host": "bad"}, "setup")):
            r = c.post(f"/console/churches/alpha/do/{action}/", data)
            self.assertRedirects(r, f"/console/churches/alpha/#{tab}",
                                 fetch_redirect_response=False)

    def test_every_action_has_a_tab_that_exists(self):
        from console import church_actions
        from console.views import ACTION_TAB
        self._church("alpha", 200)
        page = staff_client(self.staff).get("/console/churches/alpha/").content.decode()
        self.assertLessEqual(set(ACTION_TAB), set(church_actions.HANDLERS))
        for tab in set(ACTION_TAB.values()) | {"setup"}:
            self.assertIn(f'<section class="tab-panel stack-y" id="{tab}">', page)

    def test_only_owners_see_staff_in_the_menu(self):
        helper = make_staff("helper", owner=False)
        self.assertNotContains(staff_client(helper).get("/console/"), "/console/staff/")
        self.assertContains(staff_client(self.staff).get("/console/"), "/console/staff/")

    def test_badges_and_audit_words(self):
        from console.templatetags import console_ui as ui
        self.assertEqual(ui.initials("Hope Hill SDA Church"), "HH")
        self.assertEqual(ui.initials("Bethel SDA Church"), "BE")
        self.assertEqual(ui.initials(""), "?")
        self.assertEqual(ui.action_label("staff.login"), "Signed in")
        self.assertEqual(ui.action_label("new.thing_done"), "New: thing done")

    def test_plans_and_prices_are_edited_on_screen(self):
        c = staff_client(self.staff)
        # the Member portal needs Benevolent: a plan with only the portal is refused
        r = c.post("/console/plans/", {"code": "basic", "name": "Basic", "modules": ["portal"],
                                       "monthly_price": "1,000", "annual_price": "10000",
                                       "active": "1"}, follow=True)
        self.assertContains(r, "Member portal needs Benevolent")
        self.assertFalse(Plan.objects.using("control").filter(code="basic").exists())
        c.post("/console/plans/", {"code": "basic", "name": "Basic",
                                   "modules": ["portal", "benevolent"],
                                   "monthly_price": "1,000", "annual_price": "10000",
                                   "active": "1"})
        p = Plan.objects.using("control").get(code="basic")
        self.assertEqual((p.monthly_price, sorted(p.modules)),
                         (Decimal("1000"), ["benevolent", "portal"]))
        c.post("/console/billing/settings/", {
            "vat_enabled": "1", "vat_rate": "16", "prices_include_vat": "1",
            "extra_staff_monthly": "200", "extra_staff_annual": "2000",
            "training_monthly": "0", "training_annual": "5000",
            "reminder_days": "-10, -1, 0, 10", "invoice_days_before": "21",
            "module_loans_annual": "6000", "mpesa_passkey": "secret-pass"})
        from billing.models import BillingSettings
        s = BillingSettings.get()
        self.assertTrue(s.vat_enabled and s.prices_include_vat)
        self.assertEqual(s.schedule(), [-10, -1, 0, 10])
        self.assertEqual(s.module_price("loans", "annual"), Decimal("6000"))
        self.assertEqual(s.mpesa_passkey, "secret-pass")
        # a blank secret keeps the stored one
        c.post("/console/billing/settings/", {"vat_rate": "16", "reminder_days": "0",
                                              "invoice_days_before": "30"})
        self.assertEqual(BillingSettings.get().mpesa_passkey, "secret-pass")
        self.assertFalse(BillingSettings.get().vat_enabled)


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class PlatformCase(TransactionTestCase):
    """Real church databases (SQLite files), set up through provisioning from
    a ready-built empty database taken from the test database."""

    databases = {"default", "control"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="console-")
        cls.template_dir = os.path.join(cls.tmp, "templates")
        os.makedirs(cls.template_dir)
        conn = connections["default"]
        conn.ensure_connection()
        dest = sqlite3.connect(os.path.join(cls.template_dir, "church-template.sqlite3"))
        conn.connection.backup(dest)
        dest.close()
        cls._settings = override_settings(TREASURY_TEMPLATE_DIR=cls.template_dir)
        cls._settings.enable()

    @classmethod
    def tearDownClass(cls):
        cls._settings.disable()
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
        clean_control()
        self.addCleanup(licensing.clear)
        self.addCleanup(lookup.clear)
        from console import context_processors, support
        context_processors.clear()
        support._banner_cache.clear()
        self.staff = make_staff()
        self.console = staff_client(self.staff)
        ps = PlatformSettings.get()
        ps.provision_backend = ps.BACKEND_SQLITE
        # The absolute database path must fit Church.db_name even in long workspaces.
        ps.sqlite_dir = tempfile.mkdtemp(prefix="dbs-", dir=self.tmp)
        ps.product_domain = "example.test"
        ps.console_url = f"https://{PLATFORM}"
        ps.save(using="control")
        self.plan = Plan.objects.using("control").create(
            code="standard", name="Standard", modules=["budget", "pledges"],
            annual_price=Decimal("25000"), staff_user_limit=5)
        sync = mock.patch.object(provision, "start_in_background", side_effect=self._run_now)
        sync.start()
        self.addCleanup(sync.stop)
        # no test opens a real address or writes to the real backup folder
        from console import onboarding
        self.queue = os.path.join(self.tmp, f"queue-{self._testMethodName}")
        queue = override_settings(TREASURY_SITE_QUEUE=self.queue)
        queue.enable()
        self.addCleanup(queue.disable)
        self.probe = self._patch(onboarding, "probe", return_value=(True, "It opens."))
        self.resolves = self._patch(onboarding, "resolves", return_value=False)
        onboarding._wildcard.clear()
        self.backup = self._patch(onboarding, "first_backup", return_value="Saved.")

    def _patch(self, target, name, **kw):
        patcher = mock.patch.object(target, name, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def _run_now(job):
        if provision.claim(job.pk):
            job.refresh_from_db(using="control")
            provision.run(job, by=job.requested_by)

    def new_church(self, code="grace", name="Grace SDA Church"):
        r = self.console.post("/console/churches/new/", {
            "church_name": name, "code": code, "licence": "trial", "plan": self.plan.pk,
            "treasurer_name": "Mary Atieno", "treasurer_email": f"mary@{code}.example",
            "treasurer_phone": "0712345678"})
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.content[:500])
        job = ProvisionJob.objects.using("control").get(code=code)
        self.assertEqual(job.status, ProvisionJob.DONE, job.log + job.error)
        return Church.objects.using("control").get(code=code), job

    def church_client(self, church, username=None):
        c = Client(HTTP_HOST=f"{church.code}.example.test")
        if username:
            with context.use(church):
                c.force_login(User.objects.get(username=username))
        return c


class ProvisioningTests(PlatformCase):
    def test_new_church_in_one_go(self):
        mail.outbox = []
        church, job = self.new_church()
        self.assertEqual(church.status, Church.ACTIVE)
        self.assertEqual(church.domains.using("control").get().host, "grace.example.test")
        self.assertIn("Started from the ready-built empty database", job.log)
        self.assertLess(job.seconds, 120)
        info = licensing.for_church(church)
        self.assertEqual((info.state(), info.plan_name), (licensing.TRIAL, "Standard"))
        from billing.models import ChurchBilling
        self.assertEqual(ChurchBilling.for_church(church).email, "mary@grace.example")
        with context.use(church):
            from core.models import SiteConfig
            from departments.models import Department
            mary = User.objects.get(email="mary@grace.example")
            self.assertFalse(mary.has_usable_password())
            self.assertTrue(mary.groups.filter(name="Treasurer").exists())
            self.assertFalse(mary.is_superuser)
            cfg = SiteConfig.get()
            self.assertEqual(cfg.church_name, "Grace SDA Church")
            self.assertTrue(cfg.setup_pending)
            self.assertTrue(Department.objects.filter(name="Tithe").exists())
        email = mail.outbox[-1]
        self.assertEqual(email.to, ["mary@grace.example"])
        link = re.search(r"https://grace\.example\.test(/\S+)", email.body).group(1)
        # the link lets her choose a password, on her church's address only
        c = self.church_client(church)
        r = c.get(link, follow=True)
        self.assertContains(r, "new_password1")
        c.post(r.redirect_chain[-1][0], {"new_password1": "Sabbath-offering-77",
                                         "new_password2": "Sabbath-offering-77"})
        with context.use(church):
            self.assertTrue(User.objects.get(pk=mary.pk).check_password("Sabbath-offering-77"))
        # the welcome banner and the setup steps
        c = self.church_client(church, mary.username)
        self.assertContains(c.get("/settings/setup/"), "Set up your church")
        r = c.get("/settings/plan/")
        self.assertContains(r, "Finish setting up your church")
        r = c.get("/settings/setup/")
        self.assertEqual((r.context["done"], r.context["next_key"]), (1, "details"))
        self.assertNotContains(r, 'id="setupBanner"')
        self.assertContains(r, 'id="navSetup"')
        c.post("/settings/setup/", {"action": "details", "church_name": "Grace Church",
                                    "field_name": "Central Kenya", "church_address": "Box 1"})
        r = c.get("/settings/setup/")
        self.assertEqual((r.context["done"], r.context["next_key"]), (2, "bank"))
        c.post("/settings/setup/", {"action": "finish"})
        self.assertNotContains(c.get("/settings/plan/"), "Finish setting up")
        # the console page opens, with the church's figures
        self.console.post(f"/console/churches/{church.code}/do/usage/")
        r = self.console.get(f"/console/churches/{church.code}/")
        self.assertContains(r, "Grace SDA Church")
        self.assertContains(r, "Office users")

    def test_taken_and_reserved_addresses_are_refused(self):
        self.new_church()
        for code, why in (("grace", "taken"), ("admin", "reserved"), ("Bad Code", "Lower-case")):
            r = self.console.post("/console/churches/new/", {
                "church_name": "X", "code": code, "licence": "open",
                "treasurer_name": "Y", "treasurer_email": "y@example.org"})
            self.assertContains(r, why)

    def _assert_registration_failed(self, reason):
        job = ProvisionJob.objects.using("control").create(
            code="hope", church_name="Hope", host="hope.example.test", licence="open",
            treasurer_name="Y", treasurer_email="y@example.org", requested_by="edwin")
        with self.assertLogs("console.provision", level="ERROR"), \
                mock.patch.object(provision, "discard_database") as discard:
            self._run_now(job)
        discard.assert_called_once()
        job.refresh_from_db(using="control")
        self.assertEqual(job.status, ProvisionJob.FAILED)
        self.assertIsNotNone(job.finished_at)
        self.assertIn(reason, job.error)
        self.assertIsNone(job.church_id)
        self.assertFalse(Church.objects.using("control").filter(code=job.code).exists())
        event = AuditEntry.objects.using("control").get(action="church.provision_failed")
        self.assertIsNone(event.church_id)
        self.assertIn(job.code, event.detail)
        self.assertIn(reason, event.detail)

    def test_invalid_church_is_audited_without_an_unsaved_foreign_key(self):
        db = {"name": "x" * 201, "user": "", "password": "", "host": ""}
        with mock.patch.object(provision, "create_database", return_value=db):
            self._assert_registration_failed("db_name")

    def test_domain_failure_rolls_back_the_church_and_finishes_the_job(self):
        with mock.patch.object(ChurchDomain, "save", side_effect=RuntimeError("domain failed")):
            self._assert_registration_failed("domain failed")

    def test_a_failed_setup_can_be_retried(self):
        with mock.patch("console.seed.starter_data", side_effect=RuntimeError("disk full")):
            self.console.post("/console/churches/new/", {
                "church_name": "Hope", "code": "hope", "licence": "open",
                "treasurer_name": "Y", "treasurer_email": "y@example.org"})
        job = ProvisionJob.objects.using("control").get(code="hope")
        self.assertEqual(job.status, ProvisionJob.FAILED)
        self.assertIn("disk full", job.error)
        self.assertEqual(Church.objects.using("control").get(code="hope").status,
                         Church.SUSPENDED)
        r = self.console.post(f"/console/jobs/{job.pk}/")
        self.assertEqual(r.status_code, 302)
        job.refresh_from_db(using="control")
        self.assertEqual(job.status, ProvisionJob.DONE, job.log)
        self.assertEqual(Church.objects.using("control").get(code="hope").status, Church.ACTIVE)

    def test_licence_changes_from_the_console_need_a_reason(self):
        church, _ = self.new_church()
        url = f"/console/churches/{church.code}/do/"
        r = self.console.post(url + "extend/", {"until": "2099-01-01"}, follow=True)
        self.assertContains(r, "Give a reason")
        self.console.post(url + "modules/", {"add": ["loans"], "reason": "Asked for loans",
                                             "when": "renewal"})
        lic = Licence.objects.using("control").get(church=church)
        self.assertIn("loans", lic.modules)
        self.assertEqual(lic.changes.using("control").first().reason, "Asked for loans")
        r = self.console.post(url + "modules/", {"add": ["portal"], "reason": "Portal",
                                                 "when": "now"}, follow=True)
        self.assertContains(r, "Member portal needs Benevolent")
        self.assertNotIn("portal", Licence.objects.using("control").get(church=church).modules)
        staff = make_staff("helper", owner=False)
        r = staff_client(staff).post(url + "unlimited/", {"reason": "x"}, follow=True)
        self.assertContains(r, "Only an owner")

    def test_adding_a_training_copy_can_be_invoiced_once(self):
        church, _ = self.new_church()
        url = f"/console/churches/{church.code}/do/limits/"
        lic = Licence.objects.using("control").get(church=church)
        self.assertFalse(lic.includes_training)
        with mock.patch("billing.services.invoices.raise_change", return_value=None) as rc:
            self.console.post(url, {"staff_user_limit": "5", "includes_training": "1",
                                    "invoice": "1", "reason": "Wants training"})
            rc.assert_called_once()
            self.assertTrue(rc.call_args.kwargs["training"])
            self.assertEqual(rc.call_args.kwargs["staff"], 0)
            rc.reset_mock()
            # more users later: training is not charged again
            self.console.post(url, {"staff_user_limit": "7", "includes_training": "1",
                                    "invoice": "1", "reason": "Two more"})
            rc.assert_called_once()
            self.assertFalse(rc.call_args.kwargs["training"])
            self.assertEqual(rc.call_args.kwargs["staff"], 2)


class PlatformEmailTests(PlatformCase):
    """A church without its own email sends through Treasury's own."""

    def test_a_new_church_sends_through_treasury_until_it_has_its_own(self):
        from core.models import SiteConfig
        from core.services import email as church_email
        church, _ = self.new_church()
        self.assertTrue(church.platform_email)
        mail.outbox = []
        with override_settings(PLATFORM_EMAIL_READY=True,
                               DEFAULT_FROM_EMAIL="Treasury <no-reply@example.test>"), \
                context.use(church):
            self.assertTrue(church_email.is_configured())
            self.assertTrue(church_email.platform_fallback())
            ok, detail = church_email.send_email("Receipt", "Thank you", "john@example.test")
            self.assertTrue(ok, detail)
            msg = mail.outbox[-1]
            self.assertEqual(msg.from_email, "Grace SDA Church <no-reply@example.test>")
            self.assertEqual(msg.reply_to, ["mary@grace.example"])
            # testing the church's own settings never passes on Treasury's
            ok, detail = church_email.test_email("mary@grace.example")
            self.assertFalse(ok)
            self.assertIn("Treasury sends your church's emails", detail)
            # once it has its own, its own is used
            cfg = SiteConfig.get()
            cfg.email_enabled, cfg.email_host = True, "smtp.grace.example"
            cfg.email_from = "treasurer@grace.example"
            cfg.save()
            self.assertFalse(church_email.platform_fallback())
        # without Treasury's email set up on the server, nothing goes
        with override_settings(PLATFORM_EMAIL_READY=False), context.use(church):
            cfg = SiteConfig.get()
            cfg.email_enabled = False
            cfg.save()
            self.assertFalse(church_email.is_configured())

    def test_a_church_with_the_switch_off_is_as_before(self):
        from core.services import email as church_email
        church, _ = self.new_church()
        r = self.console.post(f"/console/churches/{church.code}/do/platform_email/",
                              {"on": "0"})
        self.assertEqual(r.status_code, 302)
        church.refresh_from_db(using="control")
        self.assertFalse(church.platform_email)
        lookup.clear()
        with override_settings(PLATFORM_EMAIL_READY=True), context.use(church):
            self.assertFalse(church_email.is_configured())
            ok, detail = church_email.send_email("Receipt", "Thank you", "john@example.test")
            self.assertFalse(ok)
        self.assertContains(self.console.get(f"/console/churches/{church.code}/"),
                            "Use Treasury's email until then")
        self.assertTrue(AuditEntry.objects.using("control").filter(
            action="church.platform_email").exists())


class SupportLoginTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.church, _ = self.new_church()
        with context.use(self.church):
            self.mary = User.objects.get(email="mary@grace.example").username

    def _enter(self, mode="view"):
        r = self.console.post(f"/console/churches/{self.church.code}/do/support/",
                              {"mode": mode, "reason": "Help with the bank statement"})
        self.assertEqual(r.status_code, 302, r.content[:300])
        url = r["Location"]
        self.assertTrue(url.startswith("https://grace.example.test/support/enter/?t="), url)
        c = self.church_client(self.church)
        path = url.replace("https://grace.example.test", "")
        self.assertRedirects(c.get(path), "/", fetch_redirect_response=False)
        return c, path

    def test_an_unknown_support_mode_is_refused(self):
        from console.models import SupportSession
        r = self.console.post(f"/console/churches/{self.church.code}/do/support/",
                              {"mode": "foo", "reason": "Help"}, follow=True)
        self.assertContains(r, "Choose view only or with edit rights")
        self.assertFalse(SupportSession.objects.using("control").exists())
        # a stored session with an odd mode is treated as view only (fail closed)
        from console import support
        session, url = support.start(self.staff, self.church, "view", "Help")
        SupportSession.objects.using("control").filter(pk=session.pk).update(mode="xx")
        c = self.church_client(self.church)
        path = url.replace("https://grace.example.test", "")
        r = c.get(path)
        self.assertContains(r, "withdrawn support access", status_code=403)

    def test_view_only_support(self):
        c, path = self._enter()
        r = c.get("/settings/setup/")
        self.assertContains(r, "as Treasury support, view only")
        # nothing can be changed, and the full data download is closed
        c.post("/settings/setup/", {"action": "details", "church_name": "Hacked"})
        with context.use(self.church):
            from core.models import SiteConfig
            self.assertEqual(SiteConfig.get().church_name, "Grace SDA Church")
        self.assertNotEqual(c.get("/backup/data-export/").status_code, 200)
        # the link works once
        self.assertEqual(self.church_client(self.church).get(path).status_code, 403)
        # the church's own users see the banner
        m = self.church_client(self.church, self.mary)
        self.assertContains(m.get("/settings/plan/"), "is signed in to your church now")
        # both audit logs
        self.assertTrue(AuditEntry.objects.using("control").filter(
            action="support.entered", church=self.church).exists())
        with context.use(self.church):
            from accounts.models import SupportVisit, UserAdminLogEntry
            self.assertEqual(SupportVisit.objects.get().mode, "view")
            self.assertTrue(UserAdminLogEntry.objects.filter(action="SUPPORT_ENTERED").exists())
            self.assertEqual(licensing.staff_users().filter(
                username__startswith="treasury-support-").count(), 0)
        # leaving ends the session and signs out
        c.post("/support/exit/")
        self.assertIsNotNone(SupportSession.objects.using("control").get().ended_at)
        self.assertEqual(c.get("/settings/setup/").status_code, 302)

    def test_edits_need_the_treasurers_permission(self):
        r = self.console.post(f"/console/churches/{self.church.code}/do/support/",
                              {"mode": "edit", "reason": "Fix a fund"}, follow=True)
        self.assertContains(r, "hasn&#x27;t allowed support")
        m = self.church_client(self.church, self.mary)
        m.post("/settings/support/", {"action": "grant", "hours": "4", "note": "Funds"})
        c, _ = self._enter("edit")
        c.post("/settings/setup/", {"action": "details", "church_name": "Grace (fixed)"})
        with context.use(self.church):
            from core.models import SiteConfig
            self.assertEqual(SiteConfig.get().church_name, "Grace (fixed)")
        # support can't extend its own permission
        c.post("/settings/support/", {"action": "grant", "hours": "72"})
        # the treasurer withdraws it: support is signed out on its next page
        m.post("/settings/support/", {"action": "revoke"})
        r = c.get("/settings/setup/")
        self.assertRedirects(r, "/accounts/login/?support_ended=1",
                             fetch_redirect_response=False)
        with context.use(self.church):
            from accounts.models import SupportGrant
            self.assertEqual(SupportGrant.objects.count(), 1)
        # one history, newest first: allowed, visited, stopped
        r = m.get("/settings/support/")
        self.assertEqual([h["kind"] for h in r.context["history"]], ["stop", "edit", "allow"])
        self.assertContains(r, "allowed changes for 4 hours")
        self.assertContains(r, "Support can look, but not change anything")

    def test_ended_or_expired_sessions_sign_support_out(self):
        c, _ = self._enter()
        SupportSession.objects.using("control").update(expires_at=timezone.now()
                                                       - dt.timedelta(minutes=1))
        r = c.get("/settings/setup/")
        self.assertEqual(r.status_code, 302)
        with context.use(self.church):
            self.assertFalse(User.objects.get(username="treasury-support-edwin").is_active)

    def test_an_old_entry_link_is_refused(self):
        r = self.console.post(f"/console/churches/{self.church.code}/do/support/",
                              {"mode": "view", "reason": "x"})
        SupportSession.objects.using("control").update(
            created_at=timezone.now() - dt.timedelta(minutes=10))
        path = r["Location"].replace("https://grace.example.test", "")
        self.assertEqual(self.church_client(self.church).get(path).status_code, 403)


class SignupTests(PlatformCase):
    def setUp(self):
        super().setUp()
        ps = PlatformSettings.get()
        ps.signup_open = True
        ps.alert_email = "edwin@example.test"
        ps.save(using="control")

    def _form(self, **kw):
        data = {"church_name": "Faith SDA", "code": "faith", "contact_name": "John Otieno",
                "email": "john@faith.example", "phone": "0722 000 111", "plan": self.plan.pk,
                "accept": "on", "website": ""}
        data.update(kw)
        return data

    def test_signup_confirm_approve_set_up(self):
        mail.outbox = []
        c = Client(HTTP_HOST=PLATFORM)
        r = c.post("/signup/", self._form())
        self.assertContains(r, "Check your email")
        s = Signup.objects.using("control").get()
        self.assertEqual(s.status, Signup.EMAIL)
        link = re.search(r"https://\S+/signup/confirm/\S+/", mail.outbox[-1].body).group(0)
        r = c.get(link.replace(f"https://{PLATFORM}", ""))
        self.assertContains(r, "Email confirmed")
        s.refresh_from_db(using="control")
        self.assertEqual(s.status, Signup.PENDING)
        self.assertEqual(mail.outbox[-1].to, ["edwin@example.test"])
        r = self.console.post(f"/console/signups/{s.pk}/approve/")
        s.refresh_from_db(using="control")
        self.assertEqual(s.status, Signup.DONE)
        self.assertEqual(s.church.code, "faith")
        self.assertEqual(licensing.for_church(s.church).state(), licensing.TRIAL)

    def test_robots_reserved_and_taken_addresses(self):
        c = Client(HTTP_HOST=PLATFORM)
        self.assertContains(c.post("/signup/", self._form(website="spam")), "try again")
        self.assertContains(c.post("/signup/", self._form(code="www")), "reserved")
        c.post("/signup/", self._form())
        self.assertContains(c.post("/signup/", self._form(email="x@y.example")),
                            "asked for that address")
        r = c.post("/signup/", self._form(code="hope", accept=""))
        self.assertContains(r, "Please accept these to sign up")
        self.assertContains(r, 'data-open="you"')

    def test_the_plans_are_shown_with_their_prices(self):
        from billing.models import BillingSettings
        Plan.objects.using("control").filter(pk=self.plan.pk).update(
            name="Standard", modules=["budget"], annual_price=Decimal("25000"),
            monthly_price=Decimal("2500"), staff_user_limit=6, sort_order=1)
        Plan.objects.using("control").create(
            code="complete", name="Complete", modules=["budget", "loans"], sort_order=2,
            annual_price=Decimal("45000"))
        s = BillingSettings.get()
        s.vat_enabled, s.vat_rate, s.prices_include_vat = True, Decimal("16"), False
        s.save(using="control")
        c = Client(HTTP_HOST=PLATFORM)
        r = c.get("/signup/?plan=complete")
        for words in ("KES 25,000", "or KES 2,500 a month", "6 office users", "KES 45,000",
                      "Any number of office users", "Everything in Standard, and:",
                      "Free for 30 days, then KES 45,000 a year.",
                      "16% VAT is added to these prices."):
            self.assertContains(r, words)
        self.assertEqual(re.findall(r'data-label="(\w+)\.[^>]* checked', r.content.decode()),
                         ["Complete"])

    def test_each_step_is_checked_before_the_next(self):
        c = Client(HTTP_HOST=PLATFORM)

        def check(step, **kw):
            return c.post("/signup/check/", {"step": step, **kw}).json()["errors"]
        self.assertEqual(check("plan"), {"plan": "Choose a plan."})
        self.assertEqual(check("plan", plan=self.plan.pk), {})
        self.new_church("alpha", "Alpha")
        self.assertEqual(check("church", church_name="Alpha", code="alpha"),
                         {"code": "That address is taken. Choose another."})
        self.assertEqual(check("church", church_name="Faith", code="faith"), {})
        self.assertEqual(set(check("you")), {"contact_name", "email", "phone", "accept"})
        self.assertEqual(c.post("/signup/check/", {"step": "x"}).status_code, 404)
        self.assertEqual(c.get("/signup/check/").status_code, 405)
        # a form sent back opens at the step to put right
        r = c.post("/signup/", self._form(code="alpha"))
        self.assertContains(r, 'data-open="church"')

    def test_signing_up_again_gets_past_the_church_step(self):
        """The email never came, so they start again; the church step comes
        before the email, so it can't tell whose unconfirmed signup it is."""
        c = Client(HTTP_HOST=PLATFORM)
        form = self._form()
        c.post("/signup/", form)
        church = {"step": "church", "church_name": form["church_name"], "code": form["code"]}

        def check(**kw):
            return c.post("/signup/check/", {**church, **kw}).json()["errors"]
        self.assertEqual(check(), {})
        self.assertEqual(check(email=form["email"]), {})
        self.assertContains(c.post("/signup/", form), "Check your email")
        # somebody else is still refused, once their email is known
        taken = "Someone has asked for that address already."
        self.assertEqual(check(email="x@y.example"), {"code": taken})
        r = c.post("/signup/", self._form(email="x@y.example"))
        self.assertContains(r, taken)
        self.assertContains(r, 'data-open="church"')
        # and a confirmed signup holds the address whoever asks
        Signup.objects.using("control").update(status=Signup.PENDING)
        self.assertEqual(check(), {"code": taken})

    def test_a_confirmation_email_that_fails_does_not_hold_the_address(self):
        c = Client(HTTP_HOST=PLATFORM)
        with mock.patch("tenants.letter.Letter.send", side_effect=OSError("SMTP down")):
            r = c.post("/signup/", self._form())
        self.assertEqual(r.status_code, 503)
        self.assertContains(r, "couldn&#x27;t send the confirmation email", status_code=503)
        self.assertFalse(Signup.objects.using("control").exists())
        mail.outbox = []
        self.assertContains(c.post("/signup/", self._form()), "Check your email")
        # the same person again (the email never came): replaced, not refused
        self.assertContains(c.post("/signup/", self._form()), "Check your email")
        self.assertEqual(Signup.objects.using("control").count(), 1)
        # an unconfirmed signup stops holding the address once its link expires
        Signup.objects.using("control").update(
            created_at=timezone.now() - dt.timedelta(days=4))
        self.assertContains(c.post("/signup/", self._form(email="x@y.example")),
                            "Check your email")

    def test_closed_signup(self):
        ps = PlatformSettings.get()
        ps.signup_open = False
        ps.save(using="control")
        c = Client(HTTP_HOST=PLATFORM)
        self.assertContains(c.get("/signup/"), "not open yet")
        self.assertEqual(c.post("/signup/check/", {"step": "plan"}).status_code, 404)

    def test_signup_is_closed_while_no_plan_is_offered(self):
        ps = PlatformSettings.get()
        ps.signup_plan_codes = ["none-of-them"]
        ps.save(using="control")
        self.assertContains(Client(HTTP_HOST=PLATFORM).get("/signup/"), "not open yet")


class OperationsTests(PlatformCase):
    def test_a_failed_update_holds_the_church_read_only_until_retried(self):
        from console import ops
        church, _ = self.new_church()
        real = ops.call_command

        def broken(name, *a, **kw):
            if name == "migrate":
                raise RuntimeError("table already exists")
            return real(name, *a, **kw)
        with mock.patch.object(ops, "call_command", side_effect=broken):
            run = ops.migrate_church(church, by="test")
        self.assertFalse(run.ok)
        church.refresh_from_db(using="control")
        self.assertTrue(church.update_held)
        lookup.clear()
        # background writers wait too; backups still run
        import io
        from core.management.commands.run_jobs import run_for_every_church
        with mock.patch("core.services.jobs.run_pending") as pending, \
                mock.patch("core.services.offsite.tick") as tick:
            run_for_every_church(30)
        pending.assert_not_called()
        tick.assert_called_once()
        from tenants.management.commands import each_church
        out = io.StringIO()
        with mock.patch.object(each_church, "call_command") as run_cmd:
            cmd = each_church.Command(stdout=out)
            cmd._run("run_depreciation", [])
            run_cmd.assert_not_called()
            cmd._run("backup_db", [])
            run_cmd.assert_called_once()
        self.assertIn("held read-only", out.getvalue())
        with context.use(church):
            mary = User.objects.get(email="mary@grace.example").username
        c = self.church_client(church, mary)
        c.post("/settings/setup/", {"action": "details", "church_name": "Changed"})
        with context.use(church):
            from core.models import SiteConfig
            self.assertEqual(SiteConfig.get().church_name, "Grace SDA Church")
        self.assertEqual(c.get("/settings/setup/").status_code, 200)
        r = self.console.post("/console/releases/", {"action": "migrate", "code": church.code})
        church.refresh_from_db(using="control")
        self.assertFalse(church.update_held)
        self.assertContains(self.console.get("/console/releases/"), church.code)

    def test_announcements_reach_the_chosen_churches(self):
        a, _ = self.new_church("alpha", "Alpha")
        b, _ = self.new_church("beta", "Beta")
        self.console.post("/console/announcements/", {
            "title": "Maintenance on Sunday", "body": "From 2am", "level": "warn",
            "churches": "alpha"})
        with context.use(a):
            ua = User.objects.get(email="mary@alpha.example").username
        with context.use(b):
            ub = User.objects.get(email="mary@beta.example").username
        self.assertContains(self.church_client(a, ua).get("/settings/plan/"),
                            "Maintenance on Sunday")
        self.assertNotContains(self.church_client(b, ub).get("/settings/plan/"),
                               "Maintenance on Sunday")
        self.console.post("/console/announcements/", {
            "action": "end", "id": Announcement.objects.using("control").get().pk})
        self.assertNotContains(self.church_client(a, ua).get("/settings/plan/"),
                               "Maintenance on Sunday")

    def test_health_usage_and_the_jobs_heartbeat(self):
        from console import ops
        church, _ = self.new_church()
        u = ops.measure(church)
        self.assertTrue(u.reachable, u.error)
        self.assertEqual((u.office_users, u.pending_migrations), (1, 0))
        checks = ops.health()
        names = [c["name"] for c in checks]
        self.assertIn("Grace SDA Church (grace)", names)
        self.assertIn("Scheduled jobs (run_jobs)", names)
        ProvisionJob.objects.using("control").create(
            code="later", church_name="Later", host="later.example.test", licence="open",
            treasurer_name="T", treasurer_email="t@later.example", requested_by="test")
        from django.core.management import call_command
        with mock.patch("core.services.jobs.run_pending", return_value=0):
            call_command("run_jobs", seconds=5)
        self.assertIsNotNone(PlatformSettings.get().last_jobs_run)
        self.assertEqual(ProvisionJob.objects.using("control").get(code="later").status,
                         ProvisionJob.DONE)

    def test_monthly_test_restore_loads_the_newest_backup_and_checks_it(self):
        import io
        from pathlib import Path
        from django.core.management import call_command
        from console import ops, restore_test
        church, _ = self.new_church()
        root = Path(self.tmp) / f"backups-{self._testMethodName}"
        # nothing yet: the health page asks for the cron line
        checks = {c["name"]: c for c in ops.health()}
        self.assertFalse(checks["Monthly test restore"]["ok"])
        result = restore_test.run(church, root=root)
        self.assertFalse(result.ok)
        self.assertIn("no backup found", result.summary())
        with context.use(church):
            call_command("backup_db", out=str(root), stdout=io.StringIO())
        result = restore_test.run(church, root=root)
        self.assertTrue(result.ok, result.summary())
        self.assertIn("the books as at", result.summary())
        self.assertEqual(result.warnings, [])
        with mock.patch.object(ops, "BACKUP_ROOT", root):
            out = io.StringIO()
            call_command("platform", "restore-test", "--church", "grace", stdout=out)
        self.assertIn("Restored and checked", out.getvalue())
        checks = {c["name"]: c for c in ops.health()}
        self.assertTrue(checks["Monthly test restore"]["ok"], checks["Monthly test restore"])
        # a damaged newest backup fails the test, and the health page says so
        (root / "grace" / "treasury-backup-grace-29991231-000000.sqlite3.enc").write_text(
            "enc1:not a real backup")
        with mock.patch.object(ops, "BACKUP_ROOT", root), \
                self.assertRaises(CommandError):
            call_command("platform", "restore-test", stdout=io.StringIO())
        checks = {c["name"]: c for c in ops.health()}
        self.assertFalse(checks["Monthly test restore"]["ok"])
        self.assertIn("FAILED", checks["Monthly test restore"]["detail"])

    def test_the_scratch_database_is_never_a_real_one(self):
        from console import restore_test
        church, _ = self.new_church()
        # a database that has tables but was never used for test restores
        other = os.path.join(self.tmp, f"other-{self._testMethodName}.sqlite3")
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE precious (id INTEGER)")
        db.commit()
        db.close()
        scratch = restore_test.scratch_church(church, sqlite_path=other)
        with context.use(scratch), self.assertRaises(restore_test.RestoreTestError):
            restore_test._empty_scratch(connections["default"], first=True)
        db = sqlite3.connect(other)
        self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(),
                         [("precious",)])
        db.close()
        # the whole test, refused there, doesn't empty it on the way out either
        from pathlib import Path
        root = Path(self.tmp) / f"backups-{self._testMethodName}"
        (root / church.code).mkdir(parents=True)
        (root / church.code / "treasury-backup-grace-1.sql").write_text("-- dump\n")
        mysql = dict(church.database_settings(), ENGINE="django.db.backends.mysql")
        with mock.patch.object(Church, "database_settings", return_value=mysql), \
                mock.patch.object(restore_test, "scratch_church", return_value=scratch):
            result = restore_test.run(church, root=root)
        self.assertFalse(result.ok)
        self.assertIn("left alone", result.summary())
        db = sqlite3.connect(other)
        self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(),
                         [("precious",)])
        db.close()
        # MySQL: a church's own database (or the control one) is refused by name
        mysql = dict(church.database_settings(), ENGINE="django.db.backends.mysql")
        with mock.patch.object(Church, "database_settings", return_value=mysql), \
                override_settings(RESTORE_TEST_DB_NAME=church.db_name), \
                self.assertRaises(restore_test.RestoreTestError):
            restore_test.scratch_church(church)
        with override_settings(RESTORE_TEST_DB_NAME=""), \
                self.assertRaisesRegex(restore_test.RestoreTestError, "RESTORE_TEST_DB_NAME"):
            restore_test.scratch_church(church)

    def test_archive_then_delete_the_data(self):
        church, _ = self.new_church()
        url = f"/console/churches/{church.code}/do/"

        def failed(name, *a, **kw):              # backup_db reports and returns
            kw["stderr"].write("Backup failed: mysqldump not found")
        with mock.patch("django.core.management.call_command", side_effect=failed):
            r = self.console.post(url + "archive/", {"reason": "Left Treasury"}, follow=True)
        self.assertContains(r, "mysqldump not found")
        church.refresh_from_db(using="control")
        self.assertEqual(church.status, Church.ACTIVE)          # nothing changed
        snapshot = os.path.join(self.tmp, "last-backup.sqlite3.enc")

        def wrote(name, *a, **kw):
            with open(snapshot, "w") as fh:
                fh.write("backup")
            kw["stdout"].write(f"Wrote {snapshot} (1 KB) [encrypted]\n")
        with mock.patch("django.core.management.call_command", side_effect=wrote) as backup:
            self.console.post(url + "archive/", {"reason": "Left Treasury"})
        backup.assert_called_once()
        church.refresh_from_db(using="control")
        self.assertEqual(church.status, Church.ARCHIVED)
        self.assertEqual(self.church_client(church).get("/").status_code, 503)
        path = church.db_name
        self.assertTrue(os.path.exists(path))
        r = self.console.post(url + "erase/", {"reason": "Asked to leave", "confirm": "nope"},
                              follow=True)
        self.assertContains(r, "Type the church")
        self.console.post(url + "erase/", {"reason": "Asked to leave", "confirm": "grace"})
        self.assertFalse(os.path.exists(path))
        church.refresh_from_db(using="control")
        self.assertTrue(church.db_name.startswith("erased:"))
        self.assertTrue(AuditEntry.objects.using("control").filter(action="church.erased")
                        .exists())

    def test_paying_from_the_console_renews_the_licence(self):
        church, _ = self.new_church()
        lic = Licence.objects.using("control").get(church=church)
        licensing.change_plan(lic, self.plan, by="test", reason="Paid plan", term="annual")
        lic.refresh_from_db(using="control")
        old_end = licensing.info_from_licence(lic).end
        from billing.services import invoices
        inv = invoices.raise_renewal(lic, today=old_end - dt.timedelta(days=10), send=False)
        r = self.console.post(f"/console/billing/invoices/{inv.pk}/pay/", {
            "method": "bank", "amount": str(inv.total), "reference": "FT2701",
            "date": timezone.localdate().isoformat()})
        self.assertEqual(r.status_code, 302)
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.status, inv.PAID)
        lic.refresh_from_db(using="control")
        self.assertGreater(lic.ends_on, old_end)
        r = self.console.get("/console/billing/reports/?format=xlsx")
        self.assertEqual(r["Content-Type"].split(";")[0],
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def test_cash_recorded_from_the_console(self):
        church, _ = self.new_church()
        lic = Licence.objects.using("control").get(church=church)
        licensing.change_plan(lic, self.plan, by="test", reason="Paid plan", term="annual")
        lic.refresh_from_db(using="control")
        old_end = licensing.info_from_licence(lic).end
        from billing.models import Payment
        from billing.services import invoices
        inv = invoices.raise_renewal(lic, today=old_end - dt.timedelta(days=10), send=False)
        url = f"/console/billing/invoices/{inv.pk}/pay/"
        r = self.console.post(url, {"method": "cash", "amount": str(inv.total)}, follow=True)
        self.assertContains(r, "whoever took the cash")
        # part paid in cash, and the same form sent again: counted once
        part = {"method": "cash", "amount": "1000", "received_by": "Edwin", "pay_token": "t1"}
        self.console.post(url, part)
        r = self.console.post(url, part, follow=True)
        self.assertContains(r, "already recorded")
        self.assertEqual(Payment.objects.using("control").filter(invoice=inv).count(), 1)
        inv.refresh_from_db(using="control")
        r = self.console.post(url, {"method": "cash", "amount": str(inv.balance),
                                    "received_by": "Edwin", "banked_on": "", "pay_token": "t2",
                                    "date": timezone.localdate().isoformat()}, follow=True)
        self.assertContains(r, "in cash, receipt")
        inv.refresh_from_db(using="control")
        self.assertEqual(inv.status, inv.PAID)
        lic.refresh_from_db(using="control")
        self.assertGreater(lic.ends_on, old_end)
        pay = Payment.objects.using("control").filter(invoice=inv).latest("pk")
        self.assertEqual((pay.method, pay.received_by, pay.recorded_by),
                         ("cash", "Edwin", self.staff.username))
        # a second click records nothing
        r = self.console.post(url, {"method": "cash", "amount": str(inv.total),
                                    "received_by": "Edwin"}, follow=True)
        self.assertContains(r, "already paid in full")
        self.assertEqual(Payment.objects.using("control").filter(invoice=inv).count(), 2)
        # the cash setting is saved from the billing settings page
        self.console.post("/console/billing/settings/", {
            "cash_enabled": "1", "cash_instructions": "At our office"})
        from billing.models import BillingSettings
        s = BillingSettings.get()
        self.assertEqual((s.cash_enabled, s.cash_instructions), (True, "At our office"))


class TemplateCaptureTests(TestCase):
    def test_a_capture_that_loses_a_race_leaves_the_set_up_alone(self):
        from console import schema_template
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with override_settings(TREASURY_TEMPLATE_DIR=tmp), \
                mock.patch("core.services.backup.database_backup_bytes",
                           return_value=("x.sqlite3", b"data")):
            self.assertTrue(schema_template.capture_current())
            with mock.patch("os.replace", side_effect=FileNotFoundError("gone")):
                self.assertFalse(schema_template.capture_current())
        # no temporary files left behind, and the earlier capture stands
        self.assertEqual(sorted(os.listdir(tmp)), ["church-template.sqlite3"])


class CpanelCleanupTests(TestCase):
    databases = {"default", "control"}

    def _ps(self):
        ps = PlatformSettings.get()
        ps.provision_backend = ps.BACKEND_CPANEL
        ps.cpanel_host, ps.cpanel_user, ps.cpanel_token = "host.example", "acct", "tok"
        ps.db_prefix = "acct_"
        return ps

    def test_a_partial_cpanel_setup_is_removed(self):
        ps = self._ps()
        calls = []

        def call(api, module, function, **params):
            calls.append((function, params.get("name") or params.get("user")))
            if function == "set_privileges_on_database":
                raise provision.ProvisionError("cPanel Mysql::set_privileges: busy")
            return {}
        job = ProvisionJob(code="hope", church_name="Hope", host="hope.example.test")
        lines = []
        with mock.patch.object(provision.CpanelAPI, "call", call):
            with self.assertRaises(provision.ProvisionError):
                provision.create_database(ps, job, lines.append)
        self.assertIn(("delete_user", "acct_hope"), calls)
        self.assertIn(("delete_database", "acct_hope"), calls)

    def test_a_retry_removes_only_what_the_job_made(self):
        ps = self._ps()
        job = ProvisionJob(code="hope", church_name="Hope", host="hope.example.test",
                           log="10:00:00 cPanel: created the database acct_hope.\n"
                               "10:00:01 Stopped: killed")
        self.assertEqual(provision.leftover_database(ps, job),
                         {"name": "acct_hope", "user": ""})
        # a database that was there before (create failed) is never touched
        job.log = "10:00:00 Stopped: cPanel Mysql::create_database: exists"
        self.assertIsNone(provision.leftover_database(ps, job))


class SingleChurchTests(TestCase):
    """KWS today: one church, no control database in use. Nothing new shows."""

    def test_no_platform_banners_or_support_in_single_church_mode(self):
        from django.test import RequestFactory
        from console.context_processors import platform
        request = RequestFactory().get("/")
        request.user = User(username="t")
        self.assertEqual(platform(request), {})


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   TREASURY_PLATFORM_HOSTS=[PLATFORM])
class TrainingFromConsoleTests(PlatformCase):
    def test_create_reset_and_delete_a_training_copy(self):
        church, _ = self.new_church()
        url = f"/console/churches/{church.code}/do/"
        r = self.console.post(url + "training_create/", {}, follow=True)
        self.assertContains(r, "doesn&#x27;t include a training copy")
        self.console.post(url + "training_create/", {"not_in_licence": "1"})
        copy = Church.objects.using("control").get(code="training-grace")
        self.assertEqual(copy.status, Church.ACTIVE)
        self.assertEqual(copy.domains.using("control").get().host,
                         "training-grace.example.test")
        path = copy.db_name
        self.assertTrue(os.path.exists(path))
        self.console.post(f"/console/churches/{copy.code}/do/training_reset/")
        r = self.console.post(f"/console/churches/{copy.code}/do/training_delete/",
                              {"confirm": "training-grace"})
        self.assertRedirects(r, "/console/churches/grace/#training",
                             fetch_redirect_response=False)
        self.assertFalse(Church.objects.using("control").filter(code="training-grace").exists())
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(church.db_name))

    def test_the_in_app_updater_stops_once_a_second_church_joins(self):
        from core.services import updates
        updates._managed_cache.clear()
        self.new_church("alpha", "Alpha")
        self.assertFalse(updates.platform_managed())
        updates._managed_cache.clear()
        self.new_church("beta", "Beta")
        self.assertTrue(updates.platform_managed())
        self.assertIsNone(updates.start_update())
        updates._managed_cache.clear()


class YearlyValueTests(TestCase):
    def test_a_church_closed_by_staff_adds_nothing(self):
        from types import SimpleNamespace
        from console import overview

        def lic(status):
            church = SimpleNamespace(status=status, ACTIVE=Church.ACTIVE)
            return SimpleNamespace(term="annual", price=Decimal("25000"), church=church,
                                   plan_id=None, plan=None)
        running = SimpleNamespace(state=lambda today: licensing.ACTIVE)
        with mock.patch.object(licensing, "info_from_licence", return_value=running):
            value = overview.yearly_value([lic(Church.ACTIVE), lic(Church.SUSPENDED)],
                                          timezone.localdate())
        self.assertEqual((value["total"], value["churches"]), (Decimal("25000"), 1))
