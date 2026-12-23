"""Settings -> Modules (SaaS plan, phase 1): switching a module off hides its
pages, menu entries, rights and reports, read-only refuses changes, and the
default (everything on) changes nothing for an existing install."""
from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse

from core import modules, roles
from core.models import SiteConfig
from core.rights import has_right, user_rights


def _user(name, *groups, su=False):
    u = User.objects.create_user(name, password="x", is_superuser=su)
    for g in groups:
        u.groups.add(Group.objects.get_or_create(name=g)[0])
    c = Client()
    c.force_login(u)
    return u, c


def _set(**states):
    cfg = SiteConfig.get()
    cfg.module_states = states
    cfg.save()


# One page per optional module that a treasurer can open with no data.
SAMPLE_PAGE = {
    "budget": "budget",
    "leaders": "fund_leader_list",
    "pledges": "pledge_dashboard",
    "loans": "loan_dashboard",
    "payables": "vendor_list",
    "assets": "asset_list",
    "benevolent": "benevolent_dashboard",
    "designer": "designer_list",
    "assistant": "assistant",
    "messaging": "member_sms",
}


class DefaultIsUnchangedTests(TestCase):
    def test_every_module_is_on_by_default(self):
        self.assertEqual(SiteConfig.get().module_states, {})
        self.assertTrue(all(s == modules.ON for s in modules.states().values()))

    def test_sample_pages_open_with_everything_on(self):
        _, c = _user("t0", roles.TREASURER, su=True)
        for key, name in SAMPLE_PAGE.items():
            with self.subTest(module=key):
                r = c.get(reverse(name))
                self.assertNotEqual(r.status_code, 404, name)
                self.assertNotIn(b'id="moduleOff"', r.content)

    def test_every_sample_page_is_in_its_module(self):
        for key, name in SAMPLE_PAGE.items():
            self.assertEqual(modules.module_for_url_name(name), key, name)

    def test_every_optional_module_has_a_sample_page(self):
        missing = {m.key for m in modules.OPTIONAL} - set(SAMPLE_PAGE) - {"portal"}
        self.assertEqual(missing, set())


class UrlMapSnapshotTests(TestCase):
    def test_every_named_url_has_a_recorded_module(self):
        """A new page, or one that moves module, must update core/module_urls.txt
        (python manage.py module_map --write), so its module is a decision."""
        from core.management.commands.module_map import SNAPSHOT, render
        self.assertEqual(
            SNAPSHOT.read_text(), render(),
            "core/module_urls.txt is out of date: run "
            "`python manage.py module_map --write` and check the diff.")

    def test_module_registry_is_consistent(self):
        keys = [m.key for m in modules.MODULES]
        self.assertEqual(len(keys), len(set(keys)))
        from core.rights import RIGHT_KEYS
        for m in modules.MODULES:
            for dep in m.depends:
                self.assertIn(dep, modules.BY_KEY)
            for r in m.rights:
                self.assertIn(r, RIGHT_KEYS, f"{m.key}: unknown right {r}")
        for cat in modules._CATEGORY_MODULE:
            from core.reporting import registry
            self.assertTrue(any(r.category == cat for r in registry.all()),
                            f"no report in category {cat}")


class ModuleOffTests(TestCase):
    def setUp(self):
        self.user, self.c = _user("t1", roles.TREASURER, su=True)

    def test_each_module_off_hides_its_page(self):
        for key, name in SAMPLE_PAGE.items():
            with self.subTest(module=key):
                _set(**{key: modules.OFF})
                r = self.c.get(reverse(name))
                self.assertEqual(r.status_code, 404)
                self.assertIn(b'id="moduleOff"', r.content)
                self.assertIn(modules.get(key).label.encode(), r.content)
                # other modules are untouched
                other = next(n for k, n in SAMPLE_PAGE.items()
                             if k != key and k not in modules.dependants(key))
                self.assertNotEqual(self.c.get(reverse(other)).status_code, 404)
        _set()

    def test_core_pages_stay_open_with_everything_off(self):
        _set(**{m.key: modules.OFF for m in modules.OPTIONAL})
        for name in ("dashboard", "expense_list", "transaction_list",
                     "envelope_list", "reconciliation_list", "trial_balance",
                     "module_settings", "settings", "report_index"):
            with self.subTest(page=name):
                self.assertEqual(self.c.get(reverse(name)).status_code, 200)

    def test_menu_drops_switched_off_modules(self):
        body = self.c.get(reverse("dashboard")).content.decode()
        for name in ("loan_dashboard", "asset_list", "budget", "vendor_list",
                     "pledge_dashboard", "fund_leader_list", "benevolent_dashboard"):
            self.assertIn(f'href="{reverse(name)}"', body, name)
        _set(loans=modules.OFF, assets=modules.OFF, budget=modules.OFF,
             payables=modules.OFF, pledges=modules.OFF, benevolent=modules.OFF)
        body = self.c.get(reverse("dashboard")).content.decode()
        for name in ("loan_dashboard", "asset_list", "budget", "vendor_list",
                     "pledge_dashboard", "fund_leader_list", "benevolent_dashboard"):
            self.assertNotIn(f'href="{reverse(name)}"', body, name)
        self.assertIn(f'href="{reverse("expense_list")}"', body)

    def test_rights_of_an_off_module_stop_working_and_come_back(self):
        u, _ = _user("a1", roles.TREASURER)
        self.assertIn("view_loans", user_rights(u))
        _set(loans=modules.OFF)
        self.assertNotIn("view_loans", user_rights(u))
        self.assertNotIn("manage_loans", user_rights(u))
        self.assertIn("record_expenses", user_rights(u))
        self.assertFalse(has_right(self.user, "view_loans"))   # superuser too
        _set()
        self.assertIn("view_loans", user_rights(u))
        self.assertTrue(has_right(self.user, "view_loans"))

    def test_reports_of_an_off_module_are_refused(self):
        from core.reporting import registry
        loan_report = registry.get("loans_outstanding_v2")
        self.assertTrue(loan_report.allows(self.user))
        _set(loans=modules.OFF)
        self.assertFalse(loan_report.allows(self.user))
        self.assertTrue(registry.get("trial_balance_v2").allows(self.user))
        r = self.c.get(reverse("engine_report", args=["loans_outstanding_v2"]))
        self.assertEqual(r.status_code, 404)
        # the report library no longer lists it
        from reports.catalogue import for_user
        engines = {i.engine for g in for_user(self.user) for i in g["items"]}
        self.assertNotIn("loans_outstanding_v2", engines)
        self.assertIn("income_statement_v2", engines)

    def test_budget_off_takes_leaders_with_it(self):
        _set(budget=modules.OFF)
        self.assertEqual(modules.state("leaders"), modules.OFF)
        self.assertEqual(self.c.get(reverse("fund_leader_list")).status_code, 404)

    def test_data_is_kept(self):
        from loans.models import Lender
        Lender.objects.create(name="Bank A")
        _set(loans=modules.OFF)
        self.assertEqual(Lender.objects.count(), 1)
        _set()
        self.assertEqual(self.c.get(reverse("lender_list")).status_code, 200)


class ReadOnlyTests(TestCase):
    def setUp(self):
        self.user, self.c = _user("t2", roles.TREASURER, su=True)

    def test_read_only_opens_pages_but_refuses_changes(self):
        from loans.models import Lender
        _set(loans=modules.READONLY)
        self.assertEqual(self.c.get(reverse("lender_list")).status_code, 200)
        r = self.c.post(reverse("lender_new"), {"name": "Bank B"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Lender.objects.filter(name="Bank B").exists())
        msgs = [str(m) for m in r.wsgi_request._messages]
        self.assertTrue(any("read-only" in m for m in msgs))

    def test_read_only_json_callers_get_403(self):
        _set(loans=modules.READONLY)
        r = self.c.post(reverse("lender_new"), {"name": "x"},
                        HTTP_ACCEPT="application/json")
        self.assertEqual(r.status_code, 403)

    def test_read_only_keeps_rights_visible(self):
        _set(loans=modules.READONLY)
        self.assertTrue(has_right(self.user, "view_loans"))


class ModuleSettingsPageTests(TestCase):
    def test_treasurer_switches_a_module_off_and_back_on(self):
        _, c = _user("t3", roles.TREASURER)
        r = c.get(reverse("module_settings"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'name="state_loans"')
        post = {f"state_{m.key}": modules.ON for m in modules.OPTIONAL}
        post["state_loans"] = modules.OFF
        post["state_assets"] = modules.READONLY
        r = c.post(reverse("module_settings"), post)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(SiteConfig.get().module_states,
                         {"loans": modules.OFF, "assets": modules.READONLY})
        post["state_loans"] = modules.ON
        post["state_assets"] = modules.ON
        c.post(reverse("module_settings"), post)
        self.assertEqual(SiteConfig.get().module_states, {})

    def test_change_is_on_the_audit_history(self):
        _, c = _user("t4", roles.TREASURER)
        post = {f"state_{m.key}": modules.ON for m in modules.OPTIONAL}
        post["state_pledges"] = modules.OFF
        c.post(reverse("module_settings"), post)
        last = SiteConfig.history.order_by("-history_date").first()
        self.assertEqual(last.module_states, {"pledges": modules.OFF})

    def test_bad_values_are_treated_as_on(self):
        _, c = _user("t5", roles.TREASURER)
        c.post(reverse("module_settings"), {"state_loans": "delete-everything"})
        self.assertEqual(SiteConfig.get().module_states, {})

    def test_only_a_treasurer_can_change_modules(self):
        _, c = _user("a2", roles.ASSISTANT)
        r = c.post(reverse("module_settings"), {"state_loans": modules.OFF})
        self.assertNotEqual(r.status_code, 200)
        self.assertEqual(SiteConfig.get().module_states, {})

    def test_core_cannot_be_switched_off(self):
        _, c = _user("t6", roles.TREASURER)
        c.post(reverse("module_settings"), {"state_core": modules.OFF})
        self.assertEqual(modules.state("core"), modules.ON)


class BackgroundCommandTests(TestCase):
    def test_commands_skip_a_switched_off_module(self):
        from io import StringIO
        from django.core.management import call_command
        _set(assets=modules.OFF, pledges=modules.OFF, benevolent=modules.OFF)
        for cmd, args in (("run_depreciation", ["--year", "2026", "--month", "1"]),
                          ("pledge_auto_match", []),
                          ("benevolent_automation", [])):
            with self.subTest(cmd=cmd):
                out = StringIO()
                call_command(cmd, *args, stdout=out)
                self.assertIn("not switched on", out.getvalue())


class AuditFixTests(TestCase):
    """Gaps found re-auditing phase 1a."""

    def setUp(self):
        self.user, self.c = _user("t7", roles.TREASURER, su=True)

    def test_public_page_of_an_off_module_is_standalone(self):
        _set(pledges=modules.OFF)
        r = Client().get(reverse("public_pledge"))
        self.assertEqual(r.status_code, 404)
        self.assertIn(b'id="moduleOff"', r.content)
        self.assertNotIn(b'id="mainnav"', r.content)
        self.assertNotIn(b"Settings", r.content)

    def test_portal_pages_follow_the_portal_module(self):
        self.assertEqual(modules.module_for_url_name("portal_home"), "portal")
        _set(benevolent=modules.OFF)
        self.assertEqual(modules.state("portal"), modules.OFF)

    def test_read_only_sends_you_back_to_the_page_you_were_on(self):
        _set(loans=modules.READONLY)
        back = "http://testserver" + reverse("lender_list")
        r = self.c.post(reverse("lender_new"), {"name": "x"}, HTTP_REFERER=back)
        self.assertEqual(r["Location"], back)
        r = self.c.post(reverse("lender_new"), {"name": "x"},
                        HTTP_REFERER="https://evil.example/")
        self.assertEqual(r["Location"], "/")

    def test_pinned_pages_and_starred_reports_of_an_off_module_hide(self):
        from core.services import favourites
        from reports.models import ReportFavourite
        favourites.toggle(self.user, reverse("lender_list"), "Lenders")
        favourites.toggle(self.user, reverse("expense_list"), "Expenses")
        ReportFavourite.objects.create(user=self.user,
                                       report_key="loans_outstanding_v2")
        body = self.c.get(reverse("dashboard")).content.decode()
        fav = body.split('id="navFavourites"')[1][:3000]
        self.assertIn(reverse("lender_list"), fav)
        self.assertIn("loans_outstanding_v2", fav)
        _set(loans=modules.OFF)
        body = self.c.get(reverse("dashboard")).content.decode()
        fav = body.split('id="navFavourites"')[1][:3000]
        self.assertNotIn(reverse("lender_list"), fav)
        self.assertNotIn("loans_outstanding_v2", fav)
        self.assertIn(reverse("expense_list"), fav)
        _set()
        self.assertEqual(len(favourites.pages_for(self.user)), 2)  # kept

    def test_designed_reports_belong_to_the_designer(self):
        self.assertEqual(modules.module_for_report("def__my_report"), "designer")
        _set(designer=modules.OFF)
        r = self.c.get(reverse("engine_report", args=["def__my_report"]))
        self.assertEqual(r.status_code, 404)
        self.assertIn(b'id="moduleOff"', r.content)

    def test_scheduled_reports_of_an_off_module_pause(self):
        from django.utils import timezone
        from reports.models import ReportSchedule
        from reports.services.scheduling import run_due_schedules
        s = ReportSchedule.objects.create(
            name="Loans monthly", report_key="loans_outstanding_v2",
            next_run=timezone.now() - timezone.timedelta(minutes=5))
        _set(loans=modules.OFF)
        self.assertEqual(run_due_schedules(), [])
        s.refresh_from_db()
        self.assertEqual(s.last_status, "")          # not failed, just waiting
        _set()
        self.assertEqual(len(run_due_schedules()), 1)

    def test_django_admin_index_hides_off_modules(self):
        self.user.is_staff = True
        self.user.save()
        body = self.c.get("/admin/").content.decode()
        self.assertIn("/admin/loans/", body)
        _set(loans=modules.OFF)
        body = self.c.get("/admin/").content.decode()
        self.assertNotIn("/admin/loans/", body)
        self.assertIn("/admin/cashbook/", body)
        self.assertEqual(self.c.get("/admin/loans/loan/").status_code, 404)

    def test_pledge_matching_is_frozen_unless_pledges_is_on(self):
        from pledges.services import matching
        _set(pledges=modules.READONLY)
        self.assertIsNone(matching.handle_new_contribution(object()))
        self.assertEqual(matching.resync_contribution_pledges(object())["removed"], 0)


class ReviewFixTests(TestCase):
    """Findings from the automated review of PR 112."""

    def setUp(self):
        self.user, self.c = _user("t8", roles.TREASURER, su=True)

    def test_a_page_inside_two_modules_needs_both(self):
        from django.urls import resolve
        path = reverse("leader_loans")
        self.assertEqual(modules.modules_for_match(resolve(path), path),
                         ["loans", "leaders"])
        _set(leaders=modules.OFF)
        self.assertEqual(modules.gate(resolve(path), path), ("leaders", modules.OFF))
        r = self.c.get(path)
        self.assertEqual(r.status_code, 404)
        self.assertIn(b"Departmental leaders", r.content)
        _set(budget=modules.OFF)   # leaders goes off with its dependency
        self.assertEqual(self.c.get(path).status_code, 404)
        _set(portal=modules.READONLY)
        path = reverse("portal_pledges")
        self.assertEqual(modules.gate(resolve(path), path),
                         ("portal", modules.READONLY))

    def test_expense_form_cannot_write_payables_when_payables_is_not_on(self):
        from cashbook.models import Expense, Payable, PaymentInstrument
        from departments.models import Department
        dept = Department.objects.create(name="Church Expenses")
        _set(payables=modules.READONLY)
        body = self.c.get(reverse("expense_create")).content.decode()
        self.assertNotIn('name="raise_payable"', body)
        self.assertNotIn('name="issue_payment"', body)
        self.c.post(reverse("expense_create"), {
            "date": "2026-12-01", "department": dept.pk, "amount": "500",
            "description": "Chairs", "method": "CASH", "claimant": "John",
            "raise_payable": "1", "issue_payment": "1",
            "payment_method": "CHEQUE", "payment_reference": "100200"})
        self.assertEqual(Payable.objects.count(), 0)
        self.assertEqual(PaymentInstrument.objects.count(), 0)
        _set()
        body = self.c.get(reverse("expense_create")).content.decode()
        self.assertIn('name="raise_payable"', body)

    def test_scheduled_report_run_by_hand_is_refused_when_its_module_is_off(self):
        from reports.models import ReportSchedule, ScheduleRun
        from reports.services.scheduling import execute_schedule
        s = ReportSchedule.objects.create(name="Loans",
                                          report_key="loans_outstanding_v2")
        _set(loans=modules.OFF)
        run = execute_schedule(s)
        self.assertEqual(run.status, ScheduleRun.Status.SKIPPED)
        self.assertIn("switched off", run.detail)
        s.refresh_from_db()
        self.assertEqual(s.last_status, "")   # the schedule itself is untouched
        self.assertFalse(run.snapshot_id)


class Phase1bEdgeTests(TestCase):
    """Phase 1b: the edges of a switched-off module."""

    def setUp(self):
        self.user, self.c = _user("t8", roles.TREASURER, su=True)

    # -- Messaging --------------------------------------------------------
    def _sms_on(self):
        cfg = SiteConfig.get()
        cfg.sms_enabled = True
        cfg.sms_api_key, cfg.sms_partner_id, cfg.sms_shortcode = "k", "p", "s"
        cfg.save()
        return cfg

    def test_messaging_off_stops_texts_but_not_sign_in_codes(self):
        from unittest import mock
        from core.models import SmsLog
        from core.services.sms import send_sms
        self._sms_on()
        _set(messaging=modules.OFF)
        log = send_sms("0712345678", "Thank you for your gift")
        self.assertEqual(log.status, SmsLog.Status.DISABLED)
        self.assertIn("Messaging", log.response)
        with mock.patch("core.services.net.post_json", return_value=(200, "ok")) as post:
            log = send_sms("0712345678", "Your code is 123456", system=True)
        self.assertEqual(log.status, SmsLog.Status.SENT)
        post.assert_called_once()

    def test_messaging_read_only_also_stops_texts(self):
        from core.models import SmsLog
        from core.services.sms import send_sms
        self._sms_on()
        _set(messaging=modules.READONLY)
        self.assertEqual(send_sms("0712345678", "hi").status, SmsLog.Status.DISABLED)
        self.assertFalse(SiteConfig.get().sms_active)

    def test_messaging_on_by_default_changes_nothing(self):
        cfg = self._sms_on()
        self.assertTrue(cfg.sms_active)
        cfg.sms_enabled = False
        self.assertFalse(cfg.sms_active)

    def test_messaging_off_hides_sms_pages_and_buttons(self):
        _set(messaging=modules.OFF)
        self.assertEqual(self.c.get(reverse("member_sms")).status_code, 404)
        body = self.c.get(reverse("member_list")).content.decode()
        self.assertNotIn(reverse("member_sms"), body)
        body = self.c.get(reverse("settings")).content.decode()
        self.assertNotIn('data-tab="sms"', body)
        self.assertNotIn('data-tab="telegram"', body)
        # the fields stay on the form, so saving settings keeps them
        self.assertIn('name="sms_api_url"', body)

    def test_telegram_webhook_takes_updates_and_ignores_them(self):
        from unittest import mock
        cfg = SiteConfig.get()
        cfg.telegram_enabled, cfg.telegram_bot_token = True, "tok123"
        cfg.save()
        _set(messaging=modules.OFF)
        with mock.patch("core.services.telegram_bot.process_and_reply") as handle:
            r = Client().post("/api/telegram/webhook/tok123/", data="{}",
                              content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        handle.assert_not_called()
        from core.services.telegram_bot import send_message
        self.assertFalse(send_message("1", "hi")[0])

    # -- Rights and roles -------------------------------------------------
    def test_profile_editor_hides_and_keeps_rights_of_an_off_module(self):
        from accounts.models import Profile
        p = Profile.objects.create(name="Loans clerk",
                                   rights=["view_loans", "manage_loans", "record_giving"])
        _set(loans=modules.OFF)
        body = self.c.get(reverse("profile_edit", args=[p.pk])).content.decode()
        self.assertNotIn('name="right_manage_loans"', body)
        self.assertIn('name="right_record_giving"', body)
        self.c.post(reverse("profile_edit", args=[p.pk]),
                    {"name": "Loans clerk", "right_record_giving": "on"})
        p.refresh_from_db()
        self.assertEqual(set(p.rights), {"view_loans", "manage_loans", "record_giving"})

    def test_profile_editor_keeps_report_groups_of_an_off_module(self):
        from accounts.models import Profile
        p = Profile.objects.create(name="Narrow", rights=["view_reports"],
                                   report_groups=["giving", "loans"])
        _set(loans=modules.OFF)
        body = self.c.get(reverse("profile_edit", args=[p.pk])).content.decode()
        self.assertNotIn('name="report_group_loans"', body)
        self.c.post(reverse("profile_edit", args=[p.pk]),
                    {"name": "Narrow", "right_view_reports": "on",
                     "report_access": "some", "report_group_giving": "on"})
        p.refresh_from_db()
        self.assertEqual(p.report_groups, ["giving", "loans"])

    def test_leader_and_member_roles_cannot_be_granted_while_off(self):
        from accounts.forms import EditRoleForm, NewUserForm
        _set(leaders=modules.OFF, portal=modules.OFF)
        offered = [c for c, _ in NewUserForm().fields["role"].choices]
        self.assertNotIn(roles.LEADER, offered)
        self.assertNotIn(roles.MEMBER, offered)
        # someone who already holds it can keep it while other details change
        kept = [c for c, _ in EditRoleForm(current_role=roles.LEADER).fields["role"].choices]
        self.assertIn(roles.LEADER, kept)
        self.assertNotIn(roles.MEMBER, kept)

    def test_a_leader_sees_a_notice_when_their_module_is_off(self):
        _, c = _user("lead1", roles.LEADER)
        _set(budget=modules.OFF)          # Departmental leaders needs Budget
        r = c.get("/", follow=True)
        self.assertContains(r, 'id="navModuleOff"', status_code=404)
        self.assertNotContains(r, 'id="navLeaderRequests"', status_code=404)

    # -- Dashboards, notifications, inbox, landing page -------------------
    def test_notifications_about_an_off_module_hide_and_come_back(self):
        from core.models import Notification
        from core.services.notifications import notify, unread_count
        Notification.objects.create(recipient=self.user, message="Loan due",
                                    link=reverse("loan_dashboard"))
        Notification.objects.create(recipient=self.user, message="Expense",
                                    link=reverse("expense_list"))
        _set(loans=modules.OFF)
        self.assertEqual(unread_count(self.user), 1)
        body = self.c.get(reverse("notifications")).content.decode()
        self.assertNotIn("Loan due", body)
        self.c.post(reverse("notifications"))            # mark all read
        notify("GENERAL", "Another loan", link=reverse("loan_dashboard"),
               recipients=[self.user])
        self.assertFalse(Notification.objects.filter(message="Another loan").exists())
        _set()
        self.assertEqual(unread_count(self.user), 1)      # the loan notice is back

    def test_inbox_leaves_out_queues_of_an_off_module(self):
        from django.test import RequestFactory
        from core.services import inbox
        req = RequestFactory().get("/")
        req.user = self.user
        _set(leaders=modules.OFF)
        sources = inbox.build_inbox(req, count_only=True)
        self.assertFalse([s for s in sources if not modules.path_is_on(s.url)])

    def test_dashboard_attention_and_figures_drop_off_module_links(self):
        from core.services.dashboard import cards
        from cashbook.models import Accrual
        from departments.models import Department
        import datetime as dt
        d = Department.objects.create(name="Ops", fund_type="LOCAL", category="MINISTRY")
        Accrual.objects.create(department=d, description="Rent", amount=100,
                               date=dt.date.today(), recorded_by=self.user)
        _set(payables=modules.OFF)
        for card in cards():
            if card.get("link"):
                self.assertTrue(modules.path_is_on(card["link"]), card)
        rows = [{"url": reverse("accruals")}, {"url": reverse("expense_list")}]
        self.assertEqual(modules.links_on(rows), [rows[1]])

    def test_landing_page_in_an_off_module_falls_back(self):
        from core.models import UserPreference
        pref = UserPreference.get_for(self.user)
        pref.landing_page = "budget"
        pref.save()
        _set(budget=modules.OFF)
        r = self.c.get(reverse("after_login"))
        self.assertIn(r.status_code, (301, 302))
        self.assertNotIn("/budget/", r["Location"])

    # -- Assistant --------------------------------------------------------
    def test_assistant_does_not_answer_about_an_off_module(self):
        from core.services.assistant import _data_context, answer, suggestions_for
        _set(assets=modules.OFF, budget=modules.OFF)
        self.assertIn("switched off", answer("net book value of assets")["text"])
        self.assertIn("switched off", answer("budget vs actual")["text"])
        self.assertNotIn("Fixed assets net book value", _data_context())
        items = [i for g in suggestions_for(self.user) for i in g["items"]]
        self.assertFalse([i for i in items if "budget" in i.lower()])

    # -- Django admin -----------------------------------------------------
    def test_admin_forms_offer_no_add_button_into_an_off_module(self):
        self.user.is_staff = True
        self.user.save()
        _set(payables=modules.OFF, budget=modules.OFF, assets=modules.OFF)
        body = self.c.get("/admin/cashbook/expense/add/").content.decode()
        self.assertNotIn("/admin/vendors/vendor/add/", body)
        self.assertNotIn("/admin/cashbook/budgetline/add/", body)



class Phase1bAuditTests(TestCase):
    """Gaps found re-auditing phase 1b."""

    def test_a_member_sees_a_notice_when_the_portal_is_off(self):
        from benevolent.models_portal import MemberAccount
        from members.models import Member
        u, c = _user("pm1", roles.MEMBER)
        MemberAccount.objects.create(user=u, member=Member.objects.create(name="PM ONE"),
                                     status=MemberAccount.Status.ACTIVE)
        _set(portal=modules.OFF)
        r = c.get("/portal/", follow=True)
        self.assertContains(r, 'id="navModuleOff"', status_code=404)
        self.assertNotContains(r, 'id="navPortalGiving"', status_code=404)

    def test_a_campaign_sms_job_pauses_while_messaging_is_off(self):
        from unittest import mock
        from core.models_jobs import BackgroundJob as Job
        from core.services import jobs
        from departments.models import Department
        from giving.models import Campaign
        tr, _ = _user("t9", roles.TREASURER, su=True)
        dept = Department.objects.create(name="Harvest fund", fund_type="LOCAL",
                                         category="MINISTRY")
        campaign = Campaign.objects.create(name="Harvest", department=dept)
        job = Job.objects.create(kind=Job.Kind.CAMPAIGN_SMS, title="Harvest SMS",
                                 created_by=tr, status=Job.Status.RUNNING,
                                 params={"campaign_id": campaign.pk, "group": "all",
                                         "template": "hi",
                                         "recipients": [["0712345678", "hi"]] * 3})
        _set(messaging=modules.OFF)
        with mock.patch("core.services.sms.send_sms") as send:
            jobs._run_sms(job, None, lambda s: None)
        send.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(job.params["next"], 0)

    def test_designer_catalogue_and_insights_skip_an_off_module(self):
        from core.intelligence.engine import INSIGHT_MODULE, intelligence_registry
        tr, c = _user("t10", roles.TREASURER, su=True)
        _set(budget=modules.OFF)
        body = c.get(reverse("component_catalogue")).content.decode()
        self.assertNotIn("/reports/r/budget_vs_actual_v2/", body)
        keys = {m.key for m in intelligence_registry.all()}
        self.assertTrue(set(INSIGHT_MODULE) <= keys)

    def test_notifications_page_shows_older_notices_past_hidden_ones(self):
        from core.models import Notification
        u, c = _user("t11", roles.TREASURER, su=True)
        Notification.objects.create(recipient=u, message="Old expense notice",
                                    link=reverse("expense_list"))
        Notification.objects.bulk_create(
            [Notification(recipient=u, message=f"Loan {i}", link=reverse("loan_dashboard"))
             for i in range(105)])
        _set(loans=modules.OFF)
        body = c.get(reverse("notifications")).content.decode()
        self.assertIn("Old expense notice", body)
        self.assertNotIn("Loan 1", body)

    def test_campaign_sms_buttons_hide_with_their_panels(self):
        from django.template.loader import get_template
        src = get_template("giving/campaign_detail.html").template.source
        self.assertIn("met_reachable and mod.messaging", src)
        self.assertIn("behind_reachable and mod.messaging", src)


class PhaseOneWholeReviewTests(TestCase):
    """Bugs found reviewing phase 1 (1a and 1b) as a whole."""

    def test_gate_keeps_no_per_request_cache(self):
        """A cache keyed on the per-request ResolverMatch grew by one entry on
        every request while any module was off: a slow memory leak."""
        self.assertFalse(hasattr(modules.modules_for_match, "cache_info"))
        _set(loans=modules.OFF)
        _, c = _user("w1", roles.TREASURER, su=True)
        for _ in range(3):
            c.get(reverse("member_list"))
        self.assertFalse(hasattr(modules.modules_for_match, "cache_info"))

    def test_telegram_bot_refuses_benevolent_commands_when_it_is_off(self):
        from core.services.telegram_bot import handle_update
        cfg = SiteConfig.get()
        cfg.telegram_enabled = True
        cfg.save()
        import datetime as dt
        from django.utils import timezone
        from core.models import TelegramSession
        tr, _ = _user("w0", roles.TREASURER, su=True)
        TelegramSession.objects.create(
            chat_id="77", user=tr,
            authenticated_until=timezone.now() + dt.timedelta(hours=1))
        _set(benevolent=modules.OFF)
        for cmd in ("/member Grace", "/benevolent", "/case 4", "/arrears"):
            replies = handle_update({"message": {"chat": {"id": 77}, "text": cmd}})
            texts = " ".join(r.get("text", "") for r in replies)
            self.assertIn("switched off", texts, cmd)

    def test_copying_a_leader_does_not_grant_leader_while_it_is_off(self):
        tr, c = _user("w2", roles.TREASURER, su=True)
        src, _ = _user("w3", roles.LEADER)
        _set(leaders=modules.OFF)
        c.post(reverse("user_clone", args=[src.pk]), {"username": "w3copy"})
        copy = User.objects.get(username="w3copy")
        self.assertFalse(copy.groups.filter(name=roles.LEADER).exists())
