"""Phase 3: training copies and the KWS switch tools."""
import io
import json
import os
import shutil
import sqlite3
import tempfile
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings

from core.models import SiteConfig
from tenants import context, lookup, training
from tenants.models import Church, ChurchDomain


@override_settings(TREASURY_MULTI_CHURCH=True, ALLOWED_HOSTS=["*"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class TrainingTests(TransactionTestCase):
    databases = {"default", "control"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="training-")
        conn = connections["default"]
        conn.ensure_connection()
        cls.files = {}
        for code in ("kws", "trainkws"):
            path = os.path.join(cls.tmp, f"{code}.sqlite3")
            dest = sqlite3.connect(path)
            conn.connection.backup(dest)
            dest.close()
            cls.files[code] = path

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
        settle = mock.patch.object(training, "SETTLE_SECONDS", 0)
        settle.start()
        self.addCleanup(settle.stop)
        self.kws = Church(code="kws", name="KWS", db_name=self.files["kws"])
        self.kws.save(using="control")
        ChurchDomain(church=self.kws, host="kws.test").save(using="control")
        self.train = Church(code="training-kws", name="KWS (training)", is_training=True,
                            parent=self.kws, db_name=self.files["trainkws"])
        self.train.save(using="control")
        ChurchDomain(church=self.train, host="training-kws.test").save(using="control")
        self.addCleanup(lookup.clear)
        from members.models import Member
        with context.use(self.kws):
            from benevolent.models_portal import MemberAccount, PortalRequest
            PortalRequest.objects.all().delete()
            MemberAccount.objects.all().delete()
            Member.objects.all().delete()
            cfg = SiteConfig.get()
            cfg.church_name = "KWS Church"
            cfg.sms_api_key = "real-sms-key"
            cfg.sms_enabled = True
            cfg.email_host = "smtp.real.example"
            cfg.save()
            Member.objects.create(name="Grace Wanjiku Real", phone="254711000111",
                                  email="grace@real.example")
            import datetime as dt
            from statements.models import BankReconciliation
            BankReconciliation.objects.all().delete()
            User.objects.all().delete()
            u = User.objects.create_user("recon", password="x")
            BankReconciliation.objects.create(
                statement_date=dt.date(2026, 11, 30), bank_balance=0, book_balance=0,
                notes="Called Grace Wanjiku Real on 0711000111 about the deposit",
                created_by=u)
            from benevolent.models_portal import MemberAccount, PortalRequest
            from cashbook.models import Claimant, ClaimantAlias
            from core.models import HistoricalYear
            from members.models import MemberPhone
            member = Member.objects.get()
            MemberPhone.objects.create(member=member, number="254711000112")
            MemberPhone.objects.create(member=member, number="254711000113")
            for model in (PortalRequest, MemberAccount, ClaimantAlias, Claimant,
                          HistoricalYear):
                model.objects.all().delete()
            Claimant.objects.create(name="Peter Kamau Real")
            HistoricalYear.objects.create(year=2019, collection=1000)
            from core.models import OffsiteBackup
            OffsiteBackup.objects.all().delete()
            OffsiteBackup.objects.create(kind="S3", config='{"S3": {"secret": "real"}}',
                                         enabled=True)
            account = MemberAccount.objects.create(
                user=User.objects.create_user("portal-grace", password="x"),
                member=member)
            PortalRequest.objects.create(
                reference="REQ-2026-0001", account=account, kind="HOUSEHOLD",
                subject="Add my son", payload={"op": "add", "name": "Brian Otieno Real",
                                               "phone": "254722333444",
                                               "date_of_birth": "2012-05-17"})
            from core.models import SmsLog
            SmsLog.objects.all().delete()
            SmsLog.objects.create(to="254711000111", message="Thanks Grace Wanjiku Real")

    def _reset(self):
        return training.reset(lookup.church_by_code("training-kws"))

    def test_reset_copies_then_scrambles_and_leaves_the_real_books_alone(self):
        from core.models import SmsLog
        from members.models import Member
        self._reset()
        with context.use(self.train):
            m = Member.objects.get()
            self.assertNotIn("GRACE", m.name.upper())
            self.assertEqual(m.name, m.name.upper())
            self.assertNotEqual(m.phone, "254711000111")
            self.assertTrue(m.email.endswith("@example.org"))
            self.assertFalse(SmsLog.objects.exists())
            self.assertFalse(Member.history.exists())
            cfg = SiteConfig.get()
            self.assertEqual(cfg.sms_api_key, "")
            self.assertFalse(cfg.sms_enabled)
            self.assertEqual(cfg.email_host, "")
            self.assertTrue(cfg.church_name.startswith("TRAINING"))
        with context.use(self.kws):
            self.assertEqual(Member.objects.get().name.upper(), "GRACE WANJIKU REAL")
            self.assertEqual(SiteConfig.get().sms_api_key, "real-sms-key")
            self.assertEqual(SmsLog.objects.count(), 1)

    def test_real_names_and_phones_copied_into_other_text_are_replaced(self):
        from members.models import Member
        from statements.models import BankReconciliation
        self._reset()
        with context.use(self.train):
            notes = BankReconciliation.objects.get().notes
            fake_name = Member.objects.get().name
        self.assertNotIn("Grace", notes)
        self.assertNotIn("0711000111", notes)
        self.assertIn(fake_name.title(), notes.title())

    def test_structured_records_survive_and_lose_their_real_values(self):
        from benevolent.models_portal import PortalRequest
        from cashbook.models import Claimant
        from core.models import HistoricalYear
        from members.models import MemberPhone
        self._reset()
        with context.use(self.train):
            numbers = list(MemberPhone.objects.values_list("number", flat=True))
            self.assertEqual(len(set(numbers)), 2)
            self.assertFalse({"254711000112", "254711000113"} & set(numbers))
            claimant = Claimant.objects.get()
            self.assertNotIn("Real", claimant.name)
            self.assertEqual(Claimant.id_for_name(claimant.name), claimant.pk)
            payload = PortalRequest.objects.get().payload
            self.assertNotIn("Real", payload["name"])
            self.assertNotEqual(payload["phone"], "254722333444")
            self.assertNotEqual(payload["date_of_birth"], "2012-05-17")
            self.assertTrue(payload["date_of_birth"].startswith("2012-"))
            # the real church's off-site backup destination is not copied
            from core.models import OffsiteBackup
            self.assertFalse(OffsiteBackup.objects.exists())
            # financial history is not audit history: it stays
            self.assertEqual(HistoricalYear.objects.get().collection, 1000)

    def test_copy_stays_shut_while_it_holds_real_data(self):
        seen = {}

        def spy():
            seen["status"] = Church.objects.using("control").get(pk=self.train.pk).status
            seen["page"] = Client(HTTP_HOST="training-kws.test").get("/healthz/").status_code
            raise RuntimeError("scramble broke")
        with mock.patch.object(training, "scramble", side_effect=spy):
            with self.assertRaises(RuntimeError):
                self._reset()
        self.assertEqual(seen, {"status": Church.SUSPENDED, "page": 503})
        # a failed reset leaves it shut; a good one opens it again
        self.assertEqual(Church.objects.using("control").get(pk=self.train.pk).status,
                         Church.SUSPENDED)
        self._reset()
        self.assertEqual(Church.objects.using("control").get(pk=self.train.pk).status,
                         Church.ACTIVE)

    def test_a_blank_host_is_the_deployment_host(self):
        twin = Church(code="t2", name="T2", is_training=True, parent=self.kws,
                      db_name=self.files["kws"], db_host="localhost")
        self.assertTrue(training.shares_database(twin, self.kws))
        mysql = {"ENGINE": "django.db.backends.mysql", "HOST": "", "PORT": "",
                 "NAME": "tutoress_treasury"}
        a = Church(code="a", name="A", db_name="tutoress_treasury", db_host="localhost")
        b = Church(code="b", name="B", db_name="tutoress_treasury", db_port="3306")
        with mock.patch.object(Church, "database_settings",
                               lambda self: {**mysql, **({"HOST": self.db_host} if self.db_host else {}),
                                             **({"PORT": self.db_port} if self.db_port else {}),
                                             "NAME": self.db_name}):
            self.assertTrue(training.shares_database(a, b))
            b.db_name = "tutoress_training"
            self.assertFalse(training.shares_database(a, b))

    def test_scramble_refuses_anything_but_a_training_church(self):
        with context.use(self.kws):
            with self.assertRaises(RuntimeError):
                training.scramble()
        with self.assertRaises(RuntimeError):
            training.reset(self.kws)

    def test_a_copy_cannot_share_its_parents_database(self):
        twin = Church(code="twin", name="Twin", is_training=True, parent=self.kws,
                      db_name=self.files["kws"])
        with self.assertRaises(RuntimeError):
            training.reset(twin)

    def test_nothing_leaves_a_training_church(self):
        from django.core.mail import EmailMessage
        from core.services.sms import send_sms
        from core.services.telegram_bot import send_message
        from core.services.whatsapp import send_whatsapp
        self._reset()
        with context.use(lookup.church_by_code("training-kws")):
            log = send_sms("254700000000", "code 123456", system=True)
            self.assertEqual(log.status, "DISABLED")
            self.assertIn("Training", log.response)
            self.assertFalse(send_whatsapp("254700000000", "hi", system=True)[0])
            self.assertFalse(send_message(1, "hi")[0])
            self.assertEqual(EmailMessage("s", "b", to=["a@example.org"]).send(), 0)
        self.assertEqual(mail.outbox, [])
        with context.use(self.kws):
            EmailMessage("s", "b", to=["a@example.org"]).send()
        self.assertEqual(len(mail.outbox), 1)

    def test_banner_and_reset_page_only_on_the_training_copy(self):
        from core import roles
        self._reset()
        for church, host in ((self.kws, "kws.test"), (self.train, "training-kws.test")):
            with context.use(church):
                u = User.objects.create_user("t", password="x")
                u.groups.add(Group.objects.get_or_create(name=roles.TREASURER)[0])
                c = Client(HTTP_HOST=host)
                c.force_login(u)
            r = c.get("/")
            if church is self.train:
                self.assertContains(r, "trainingBanner")
                self.assertContains(r, "Reset training data")
                self.assertEqual(c.get("/training/reset/").status_code, 200)
            else:
                self.assertNotContains(r, "trainingBanner")
                self.assertEqual(c.get("/training/reset/").status_code, 404)

    def test_reset_button_needs_a_treasurer_and_confirmation(self):
        self._reset()
        with context.use(self.train):
            clerk = User.objects.create_user("clerk", password="x")
            boss = User.objects.create_user("boss", password="x", is_superuser=True)
        c = Client(HTTP_HOST="training-kws.test")
        with context.use(self.train):
            c.force_login(clerk)
        self.assertEqual(c.get("/training/reset/").status_code, 404)
        with context.use(self.train):
            c.force_login(boss)
        with mock.patch("tenants.training.reset") as reset, \
                mock.patch("threading.Thread.start", lambda t: t.run()):
            c.post("/training/reset/", {"confirm": "no"})
            reset.assert_not_called()
            c.post("/training/reset/", {"confirm": "RESET"})
            reset.assert_called_once()
            self.assertEqual(reset.call_args[0][0].code, "training-kws")

    def test_training_reset_command(self):
        with self.assertRaises(CommandError):
            call_command("training_reset", "kws")
        out = io.StringIO()
        call_command("training_reset", "--all", stdout=out)
        self.assertIn("training-kws: reset", out.getvalue())

    def test_control_backup_is_encrypted_and_rotated(self):
        out = os.path.join(self.tmp, "control-bk")
        for _ in range(3):
            call_command("backup_control", "--out", out, "--keep", "2",
                         stdout=io.StringIO())
        files = sorted(os.listdir(out))
        self.assertLessEqual(len(files), 2)
        raw = open(os.path.join(out, files[-1])).read()
        self.assertTrue(raw.startswith("enc1:"))
        self.assertNotIn("training-kws", raw)
        import base64
        from tenants import secrets
        data = base64.b64decode(secrets.decrypt(raw))
        self.assertTrue(data.startswith(b"SQLite format 3"))


class BooksCheckTests(TestCase):
    def test_old_snapshot_compares_exact_values_across_decimal_formats(self):
        from tenants.management.commands.books_check import differences
        old = {"trial_balance": {"debit": "200", "credit": "200.00000000",
                                 "rows": {"1000 Cash": ["200.00000000", "0"]}},
               "funds": {"1 A": "200"}, "reconciliation": {"bank_balance": "200.0"}}
        new = {"trial_balance": {"debit": "200.00", "credit": "200.00",
                                 "rows": {"1000 Cash": ["200.00", "0.00"]}},
               "funds": {"1 A": "200.00"}, "reconciliation": {"bank_balance": "200.00"}}
        self.assertEqual(differences(old, new), [])
        for changed in ("200.01", "200.001", "invalid"):
            new["trial_balance"]["rows"]["1000 Cash"][0] = changed
            self.assertEqual(differences(old, new), [
                ("/trial_balance/rows/1000 Cash/0", "200.00000000", changed)])

    def test_comparison_preserves_dates_missing_fields_and_row_shape(self):
        from tenants.management.commands.books_check import differences
        for old, new in [
            ({"as_of": "2026"}, {"as_of": "2026.0"}),
            ({"reconciliation": None}, {}),
            ({"funds": {"1 A": "0.00"}}, {"funds": {}}),
            ({"trial_balance": {"rows": {"A": ["1", "0"]}}},
             {"trial_balance": {"rows": {"A": ["1"]}}}),
        ]:
            self.assertTrue(differences(old, new))

    def test_save_then_compare_matches_and_catches_a_change(self):
        from departments.models import Department
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "before.json")
        out = io.StringIO()
        call_command("books_check", "--as-of", "2026-11-30", "--save", path, stdout=out)
        saved = json.load(open(path))
        self.assertEqual(saved["as_of"], "2026-11-30")
        out = io.StringIO()
        call_command("books_check", "--compare", path, stdout=out)
        self.assertIn("The books match", out.getvalue())
        Department.objects.create(name="New fund after the switch")
        with self.assertRaises(CommandError):
            call_command("books_check", "--compare", path, stdout=io.StringIO(),
                         stderr=io.StringIO())
