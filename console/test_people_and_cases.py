"""Resetting a church user's sign-in from the console, and support cases from
a church's own site to the console and back."""
import datetime as dt
import re
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from console import cases, people
from console.models import AuditEntry, CaseFile, PlatformSettings, StaffUser, SupportCase
from console.tests import PlatformCase, make_staff, staff_client
from tenants import context, licensing
from tenants.models import Licence


class TwoChurches(PlatformCase):
    """Grace (Mary, a treasurer, and Jane, an assistant) and Hope (Mary)."""

    def setUp(self):
        super().setUp()
        self.grace, _ = self.new_church()
        self.hope, _ = self.new_church("hope", "Hope SDA Church")
        with context.use(self.grace):
            self.mary = User.objects.get(email="mary@grace.example")
            self.jane = User.objects.create_user("jane", "jane.w@gmail.example", "Old-pass-123",
                                                 first_name="Jane", last_name="Wanjiru")
            self.jane.groups.set([Group.objects.get_or_create(name="Assistant")[0]])
        mail.outbox = []

    def user_url(self, user, church=None):
        return f"/console/churches/{(church or self.grace).code}/users/{user.pk}/"


class UserResetTests(TwoChurches):
    def test_find_a_user_in_any_church(self):
        r = self.console.get("/console/users/?q=mary")
        self.assertContains(r, "Grace SDA Church</a></td>")
        self.assertContains(r, "Hope SDA Church</a></td>")
        r = self.console.get("/console/users/?q=wanjiru+jane")
        self.assertContains(r, "ja***@gmail.example")
        self.assertNotContains(r, "jane.w@gmail.example")
        # part of an address finds nothing, so a search can't work one out
        self.assertContains(self.console.get("/console/users/?q=jane.w@gmail"), "Nobody matches")
        self.assertContains(self.console.get("/console/users/?q=jane.w@gmail.example"), "Wanjiru")
        self.assertContains(self.console.get("/console/users/?q=j"), "at least two letters")
        # a phone number, however it is written
        self.assertContains(self.console.get("/console/users/?q=%2B254712345678&church=hope"),
                            "Mary Atieno")
        self.assertContains(self.console.get("/console/churches/grace/"), "Jane Wanjiru")

    def test_a_phone_stored_with_spacing_is_found(self):
        from accounts.models import UserProfile
        for stored in ("+254 722 345 678", "0722-345-678", "(0722) 345.678"):
            with context.use(self.grace):
                UserProfile.objects.update_or_create(user=self.jane, defaults={"phone": stored})
            for typed in ("%2B254+722+345+678", "0722345678"):
                with self.subTest(stored=stored, typed=typed):
                    self.assertContains(self.console.get(f"/console/users/?q={typed}"), "Wanjiru")

    def test_a_superuser_who_runs_the_church_is_told(self):
        with context.use(self.grace):
            User.objects.create_superuser("admin1", "admin@grace.example", "Old-pass-123")
            User.objects.create_superuser("gone", "gone@grace.example", "Old-pass-123",
                                          is_active=False)
        self.console.post(self.user_url(self.jane), {
            "step": ["sign_out"], "reason": "Lost phone"}, follow=True)
        self.assertEqual({m.to[0] for m in mail.outbox}, {
            "jane.w@gmail.example", "mary@grace.example", "admin@grace.example"})

    def test_one_church_being_down_does_not_stop_the_search(self):
        real = people._search

        def broken(*a):
            if context.current().code == "hope":
                raise RuntimeError("down")
            return real(*a)
        with mock.patch.object(people, "_search", side_effect=broken):
            r = self.console.get("/console/users/?q=mary")
        self.assertContains(r, "Could not search Hope SDA Church")
        self.assertContains(r, "Grace SDA Church</a></td>")

    def test_a_reset_emails_a_link_and_tells_the_church(self):
        self.assertContains(self.console.get(self.user_url(self.jane)), "Reset their sign-in")
        r = self.console.post(self.user_url(self.jane), {"step": ["link"]}, follow=True)
        self.assertContains(r, "Give a reason")
        self.assertEqual(mail.outbox, [])
        r = self.console.post(self.user_url(self.jane), {
            "step": ["link"], "reason": "Called from the office"}, follow=True)
        self.assertContains(r, "Done: emailed them a link")
        link_mail = mail.outbox[0]
        self.assertEqual(link_mail.to, ["jane.w@gmail.example"])
        path = re.search(r"https://grace\.example\.test(/\S+)", link_mail.body).group(1)
        # the link goes to her alone: not to staff, the treasurers or either log
        self.assertNotContains(r, path)
        notices = mail.outbox[1:]
        self.assertEqual({m.to[0] for m in notices}, {"jane.w@gmail.example",
                                                      "mary@grace.example"})
        self.assertTrue(all(path not in m.body for m in notices))
        entry = AuditEntry.objects.using("control").get(action="user.reset")
        self.assertEqual(entry.church, self.grace)
        self.assertIn("jane", entry.detail)
        self.assertNotIn(path, entry.detail)
        r = self.church_client(self.grace, self.mary.username).get("/settings/support/")
        self.assertContains(r, "Treasury support (Edwin) emailed a link")
        # the old password works until she uses the link, which works once
        with context.use(self.grace):
            self.assertTrue(User.objects.get(pk=self.jane.pk).check_password("Old-pass-123"))
        c = self.church_client(self.grace)
        r = c.get(path, follow=True)
        c.post(r.redirect_chain[-1][0], {"new_password1": "Sabbath-offering-77",
                                         "new_password2": "Sabbath-offering-77"})
        with context.use(self.grace):
            self.assertTrue(User.objects.get(pk=self.jane.pk)
                            .check_password("Sabbath-offering-77"))

    def test_two_factor_lockout_and_sessions(self):
        from accounts.models import TwoFactor
        from axes.models import AccessAttempt
        browser = self.church_client(self.grace, "jane")
        with context.use(self.grace):
            TwoFactor.objects.create(user=self.jane, confirmed=True)
            AccessAttempt.objects.create(username="jane", ip_address="10.0.0.1",
                                         failures_since_start=5)
        r = self.console.get("/console/users/?show=locked")
        self.assertContains(r, "Locked out")
        self.assertNotContains(r, "Mary Atieno")
        r = self.console.post(self.user_url(self.jane), {
            "step": ["two_factor", "unlock", "sign_out"], "reason": "Lost phone"}, follow=True)
        self.assertContains(r, "turned off two-factor sign-in, cleared the wait after wrong "
                               "passwords and signed them out of 1 browser")
        with context.use(self.grace):
            self.assertFalse(TwoFactor.objects.exists())
            self.assertFalse(AccessAttempt.objects.exists())
        self.assertEqual(browser.get("/support/cases/").status_code, 302)
        self.assertContains(self.console.get("/console/users/?show=locked"),
                            "Nobody is locked out")

    def test_what_the_church_switched_off_stays_off(self):
        from accounts.models import UserProfile
        with context.use(self.grace):
            p = UserProfile.for_user(self.jane)
            p.locked, p.locked_reason = True, "Handing over"
            p.save()
        self.assertContains(self.console.get(self.user_url(self.jane)), "Handing over")
        r = self.console.post(self.user_url(self.jane), {"step": ["link"], "reason": "x"},
                              follow=True)
        self.assertContains(r, "Only the church can bring them back")
        self.assertEqual(mail.outbox, [])

    def test_nothing_changes_when_the_link_cannot_be_sent(self):
        from accounts.models import TwoFactor
        steps = {"step": ["link", "two_factor"], "reason": "Lost phone"}
        with context.use(self.grace):
            TwoFactor.objects.create(user=self.jane, confirmed=True)
        with mock.patch("tenants.letter.Letter.send", side_effect=OSError("down")):
            r = self.console.post(self.user_url(self.jane), steps, follow=True)
        self.assertContains(r, "could not be sent, so nothing was changed")
        with context.use(self.grace):
            User.objects.filter(pk=self.jane.pk).update(email="")
        r = self.console.post(self.user_url(self.jane), steps, follow=True)
        self.assertContains(r, "no email address on this account")
        with context.use(self.grace):
            self.assertTrue(TwoFactor.objects.exists())
        self.assertFalse(AuditEntry.objects.using("control").filter(action="user.reset").exists())

    def test_support_logins_are_not_users_to_reset(self):
        with context.use(self.grace):
            ghost = User.objects.create_user("treasury-support-edwin")
        self.assertEqual(self.console.get(self.user_url(ghost)).status_code, 404)
        self.assertContains(self.console.get("/console/users/?q=treasury-support"),
                            "Nobody matches")


class CaseTests(TwoChurches):
    def setUp(self):
        super().setUp()
        ps = PlatformSettings.get()
        ps.alert_email = "help@example.test"
        ps.save(using="control")
        self.jane_c = self.church_client(self.grace, "jane")
        self.mary_c = self.church_client(self.grace, self.mary.username)

    def raise_case(self, client=None, **kw):
        data = {"subject": "Statement won't import", "body": "It says <b>bad row</b>",
                "category": "problem", "page": "/statements/upload/"}
        data.update(kw)
        r = (client or self.jane_c).post("/support/cases/new/", data)
        self.assertEqual(r.status_code, 302, r.content[:500])
        return SupportCase.objects.using("control").order_by("-pk").first()

    def test_a_case_from_the_church_and_back(self):
        self.assertContains(self.jane_c.get("/support/cases/"), "No cases yet")
        case = self.raise_case(priority="urgent", files=[
            SimpleUploadedFile("screen.png", b"\x89PNG123")])
        self.assertEqual((case.church, case.raised_by, case.raised_by_email, case.priority),
                         (self.grace, "Jane Wanjiru", "jane.w@gmail.example", "urgent"))
        self.assertEqual(mail.outbox[-1].to, ["help@example.test"])
        self.assertIn("URGENT", mail.outbox[-1].subject)
        self.assertIn(f"/console/cases/{case.pk}/", mail.outbox[-1].body)
        r = self.console.get("/console/cases/")
        self.assertContains(r, "Statement won&#x27;t import")
        self.assertContains(self.console.get("/console/"), "1 support case needs a reply")
        url = f"/console/cases/{case.pk}/"
        r = self.console.get(url)
        self.assertContains(r, "&lt;b&gt;bad row&lt;/b&gt;")
        f = CaseFile.objects.using("control").get()
        r = self.console.get(f"/console/cases/files/{f.pk}/")
        self.assertEqual((r.content, r["Content-Type"]), (b"\x89PNG123", "image/png"))
        # an internal note, with a file, is never shown to the church
        self.console.post(url, {"action": "note", "body": "Their export is odd", "files": [
            SimpleUploadedFile("notes.txt", b"private")]})
        case.refresh_from_db(using="control")
        self.assertEqual(case.status, SupportCase.OPEN)
        private = CaseFile.objects.using("control").get(name="notes.txt")
        self.assertEqual(self.mary_c.get(f"/support/cases/files/{private.pk}/").status_code, 404)
        self.console.post(url, {"action": "reply", "body": "Export it as CSV"})
        case.refresh_from_db(using="control")
        self.assertEqual((case.status, case.assigned_to, case.waiting_since),
                         (SupportCase.WAITING, self.staff, None))
        self.assertEqual(mail.outbox[-1].to, ["jane.w@gmail.example"])
        self.assertIn(f"https://grace.example.test/support/cases/{case.pk}/",
                      mail.outbox[-1].body)
        self.assertContains(self.jane_c.get("/support/cases/"), "New reply")
        r = self.jane_c.get(f"/support/cases/{case.pk}/")
        self.assertContains(r, "Export it as CSV")
        self.assertNotContains(r, "Their export is odd")
        self.assertNotContains(r, "notes.txt")
        self.assertNotContains(self.jane_c.get("/support/cases/"), "New reply")
        self.assertEqual(self.jane_c.get(f"/support/cases/files/{f.pk}/").status_code, 200)
        # solved by the church, then it comes back
        self.jane_c.post(f"/support/cases/{case.pk}/", {"action": "solve"})
        case.refresh_from_db(using="control")
        self.assertEqual(case.status, SupportCase.SOLVED)
        self.jane_c.post(f"/support/cases/{case.pk}/", {"body": "Still the same"})
        case.refresh_from_db(using="control")
        self.assertEqual((case.status, case.solved_at), (SupportCase.OPEN, None))
        self.assertIsNotNone(case.waiting_since)

    def test_who_in_a_church_sees_a_case(self):
        case = self.raise_case(self.mary_c)
        url = f"/support/cases/{case.pk}/"
        self.assertEqual(self.jane_c.get(url).status_code, 404)
        self.assertEqual(self.jane_c.post(url, {"body": "x"}).status_code, 404)
        other = self.raise_case()
        self.assertEqual(self.mary_c.get(f"/support/cases/{other.pk}/").status_code, 200)
        # Hope's treasurer, with the same user number, sees nothing of Grace's
        with context.use(self.hope):
            hope_mary = User.objects.get(email="mary@hope.example")
        self.assertEqual(hope_mary.pk, self.mary.pk)
        hope_c = self.church_client(self.hope, hope_mary.username)
        self.assertEqual(hope_c.get(url).status_code, 404)
        self.assertContains(hope_c.get("/support/cases/"), "No cases yet")
        self.assertEqual(self.church_client(self.grace).get(url).status_code, 302)

    def test_bad_files_and_empty_cases_are_refused(self):
        def post(**kw):
            data = {"subject": "Help", "body": "Kept text"}
            data.update(kw)
            return self.jane_c.post("/support/cases/new/", data)
        r = post(files=[SimpleUploadedFile("page.html", b"<script>")])
        self.assertContains(r, "attach a picture", status_code=400)
        self.assertContains(r, "Kept text", status_code=400)
        with mock.patch.object(cases, "MAX_FILE_BYTES", 3):
            self.assertEqual(post(files=[SimpleUploadedFile("a.png", b"1234")]).status_code, 400)
        self.assertEqual(post(files=[SimpleUploadedFile(f"{i}.png", b"1")
                                     for i in range(4)]).status_code, 400)
        self.assertEqual(post(subject=" ").status_code, 400)
        self.assertEqual(post(body=" ").status_code, 400)
        self.assertFalse(SupportCase.objects.using("control").exists())
        with mock.patch.object(cases, "MAX_CASES_A_DAY", 0):
            self.assertContains(post(), "many cases today", status_code=400)

    def test_a_church_whose_licence_ended_can_still_ask(self):
        Licence.objects.using("control").filter(church=self.grace).update(
            starts_on=timezone.localdate() - dt.timedelta(days=900),
            ends_on=timezone.localdate() - dt.timedelta(days=500))
        licensing.clear()
        self.assertContains(self.mary_c.get("/"), "Ask Treasury support for help",
                            status_code=402)
        self.assertEqual(self.mary_c.get("/support/cases/").status_code, 200)
        self.raise_case(self.mary_c)

    def test_late_and_urgent_cases_come_first(self):
        old, new, urgent = (self.raise_case(subject=s) for s in ("Old", "New", "Urgent"))
        now = timezone.now()
        qs = SupportCase.objects.using("control")
        qs.filter(pk=old.pk).update(waiting_since=now - dt.timedelta(hours=30))
        qs.filter(pk=urgent.pk).update(waiting_since=now - dt.timedelta(hours=5),
                                       priority="urgent")
        self.assertEqual(cases.counts(), {"open": 3, "late": 2, "urgent": 1})
        r = self.console.get("/console/cases/").content.decode()
        self.assertLess(r.index("<b>Urgent</b>"), r.index("<b>Old</b>"))
        self.assertLess(r.index("<b>Old</b>"), r.index("<b>New</b>"))
        self.assertNotContains(self.console.get("/console/cases/?view=late"), "<b>New</b>")
        for q in (f"c-{new.pk}", "New", "grace", "wanjiru"):
            self.assertContains(self.console.get(f"/console/cases/?q={q}"), "<b>New</b>")

    def test_a_support_visit_and_a_reset_show_in_the_case(self):
        case = self.raise_case()
        r = self.console.post("/console/churches/grace/do/support/", {
            "mode": "view", "reason": "Case", "case": case.pk})
        c = self.church_client(self.grace)
        c.get(r["Location"].replace("https://grace.example.test", ""))
        r = c.get(f"/support/cases/{case.pk}/")
        self.assertContains(r, "Opened your church, view only.")
        # support can't write as the church, nor mark its replies as seen
        SupportCase.objects.using("control").update(church_unread=True)
        c.get(f"/support/cases/{case.pk}/")
        c.post(f"/support/cases/{case.pk}/", {"body": "As the church"})
        self.assertEqual(case.messages.using("control").filter(kind="church").count(), 1)
        case.refresh_from_db(using="control")
        self.assertTrue(case.church_unread)
        self.console.post(self.user_url(self.jane) + f"?case={case.pk}", {
            "case": case.pk, "step": ["link"], "reason": "Asked"})
        self.assertContains(self.jane_c.get(f"/support/cases/{case.pk}/"),
                            "Reset the sign-in of jane")
        # a case of another church is not touched
        self.console.post("/console/churches/hope/do/support/", {
            "mode": "view", "reason": "Case", "case": case.pk})
        self.assertEqual(case.messages.using("control").filter(kind="event").count(), 2)

    def test_staff_log_a_call_and_pass_it_on(self):
        anne = make_staff("anne", owner=False, email="anne@example.test")
        r = self.console.post("/console/cases/new/", {
            "church": "grace", "user": self.jane.pk, "raised_by": "typed over",
            "subject": "Called about a fund", "body": "Wants to rename it"})
        case = SupportCase.objects.using("control").get()
        self.assertRedirects(r, f"/console/cases/{case.pk}/", fetch_redirect_response=False)
        self.assertEqual((case.raised_by, case.raised_by_email, case.logged_by),
                         ("Jane Wanjiru", "jane.w@gmail.example", "edwin"))
        self.assertContains(self.jane_c.get("/support/cases/"), "Called about a fund")
        self.console.post(f"/console/cases/{case.pk}/", {
            "action": "details", "assigned_to": anne.pk, "priority": "urgent",
            "category": "figures"})
        mail.outbox = []
        self.jane_c.post(f"/support/cases/{case.pk}/", {"body": "Any news?"})
        self.assertEqual(mail.outbox[-1].to, ["anne@example.test"])
        self.assertContains(staff_client(anne).get("/console/cases/?view=mine"),
                            "Called about a fund")

    def test_a_failed_reply_keeps_what_was_typed(self):
        case = self.raise_case()
        r = self.console.post(f"/console/cases/{case.pk}/", {
            "action": "reply", "body": "A long answer",
            "files": [SimpleUploadedFile("x.exe", b"MZ")]})
        self.assertContains(r, "A long answer", status_code=400)
        self.assertEqual(case.messages.using("control").count(), 1)

    def test_a_training_copy_has_no_cases(self):
        self.grace.is_training = True
        self.grace.parent = self.hope
        self.grace.save(using="control")
        from tenants import lookup
        lookup.clear()
        self.assertEqual(self.jane_c.get("/support/cases/").status_code, 404)

    def test_deleting_a_churchs_data_deletes_its_cases(self):
        self.raise_case()
        self.grace.status = self.grace.ARCHIVED
        self.grace.save(using="control")
        self.console.post("/console/churches/grace/do/erase/", {
            "confirm": "grace", "reason": "Asked to leave"})
        self.assertFalse(SupportCase.objects.using("control").exists())

    @override_settings(TREASURY_MULTI_CHURCH=False)
    def test_nothing_shows_in_single_church_mode(self):
        self.assertFalse(cases.available(self.grace))


class StaffChangesTests(PlatformCase):
    def test_owners_edit_staff(self):
        anne = make_staff("anne", owner=False)

        def post(who, **kw):
            self.console.post("/console/staff/", {"id": who.pk, **kw})
            who.refresh_from_db(using="control")
        post(anne, action="edited", full_name="Anne K", email="anne@example.test")
        self.assertEqual((anne.full_name, anne.email), ("Anne K", "anne@example.test"))
        post(anne, action="promote")
        self.assertTrue(anne.is_owner)
        post(anne, action="demote")
        post(self.staff, action="demote")
        self.assertEqual((anne.is_owner, self.staff.is_owner), (False, True))
        browser = staff_client(anne)
        post(anne, action="password", password="short")
        self.assertFalse(anne.check_password("short"))
        post(anne, action="password", password="Another-long-pass-7")
        self.assertTrue(anne.check_password("Another-long-pass-7"))
        self.assertEqual(browser.get("/console/").status_code, 302)
        self.assertEqual(StaffUser.objects.using("control").count(), 2)


class CantSignInTests(TwoChurches):
    URL = "/support/cant-sign-in/"

    def ask(self, client=None, wait=10, **kw):
        c = client or self.church_client(self.grace)
        c.get(self.URL)
        with context.use(self.grace):
            s = c.session
            s["cant_sign_in_started"] -= wait
            s.save()
        data = {"name": "Jane Wanjiru", "username": "jane", "problem": "password",
                "email": "jane.w@gmail.example"}
        data.update(kw)
        return c.post(self.URL, data, follow=True)

    def cases(self):
        return SupportCase.objects.using("control").order_by("-pk")

    def note(self, case):
        return case.messages.using("control").get(kind="note").body

    def test_a_locked_out_user_asks_and_is_helped(self):
        self.assertContains(self.church_client(self.grace).get("/accounts/login/"), self.URL)
        self.assertContains(self.ask(), "Sent to Treasury support")
        case = self.cases().get()
        self.assertEqual((case.church, case.church_user_id, case.category, case.from_signin),
                         (self.grace, self.jane.pk, "signin", True))
        self.assertIn("is the one on the account", self.note(case))
        url = f"/console/cases/{case.pk}/"
        self.assertContains(self.console.get(url), "Not signed in")
        self.assertContains(self.console.get(self.user_url(self.jane) + f"?case={case.pk}"),
                            "check that it is really them")
        mail.outbox = []
        self.console.post(url, {"action": "reply", "body": "A link is on its way"})
        self.assertEqual(mail.outbox[-1].to, ["jane.w@gmail.example"])
        self.assertIn(self.URL, mail.outbox[-1].body)
        self.assertNotIn("/support/cases/", mail.outbox[-1].body)
        # the treasurer sees the case, but not the note about who it may be
        r = self.church_client(self.grace, self.mary.username).get(f"/support/cases/{case.pk}/")
        self.assertContains(r, "someone not signed in")
        self.assertNotContains(r, "This looks like the login")

    def test_a_stranger_learns_nothing(self):
        known = self.ask(email="stranger@evil.example")
        unknown = self.ask(username="nobody", email="stranger@evil.example")
        self.assertEqual([m.message for m in known.context["messages"]],
                         [m.message for m in unknown.context["messages"]])
        self.assertEqual(known.redirect_chain, unknown.redirect_chain)
        second, first = self.cases()
        self.assertIn("NOT the one on the account", self.note(first))
        self.assertIsNone(second.church_user_id)
        self.assertContains(self.console.get(f"/console/cases/{second.pk}/"), "Find their login")
        # nor from the emailed answers
        bodies = []
        for case in (first, second):
            mail.outbox = []
            self.console.post(f"/console/cases/{case.pk}/", {"action": "reply", "body": "Hello"})
            bodies.append(mail.outbox[-1].body.replace(case.number, "C"))
        self.assertEqual(*bodies)
        # and a reset still goes to the address on the account
        mail.outbox = []
        self.console.post(self.user_url(self.jane), {
            "step": ["link"], "reason": "Asked", "case": first.pk})
        self.assertNotIn("stranger@evil.example", {a for m in mail.outbox for a in m.to})

    def test_the_password_just_accepted_is_noted(self):
        c = self.church_client(self.grace)
        c.get(self.URL)
        with context.use(self.grace):
            s = c.session
            s["2fa_pending_user_id"] = self.jane.pk
            s.save()
        self.ask(c, username="", email="", phone="0722 345 678", problem="code")
        case = self.cases().get()
        self.assertEqual(case.church_user_id, self.jane.pk)
        self.assertIn("password correctly in this browser", self.note(case))
        r = self.console.post(f"/console/cases/{case.pk}/", {"action": "reply", "body": "Hi"},
                              follow=True)
        self.assertContains(r, "let them know yourself")

    def test_what_is_missing_is_asked_for(self):
        for kw, text in (({"name": " "}, "Write your name"),
                         ({"problem": "x"}, "Choose what happens"),
                         ({"email": ""}, "Give an email address or a phone"),
                         ({"email": "jane@"}, "look right"),
                         ({"wait": 0}, "send it again")):
            with self.subTest(text):
                r = self.ask(**kw)
                self.assertContains(r, text, status_code=400)
                self.assertContains(r, 'value="jane"', status_code=400)
        self.assertFalse(self.cases().exists())

    def test_robots_and_floods(self):
        self.assertContains(self.ask(website="http://spam"), "Sent to Treasury support")
        self.assertFalse(self.cases().exists())
        c = self.church_client(self.grace)
        for _ in range(3):
            self.ask(c)
        self.assertContains(self.ask(c), "a few times today", status_code=400)
        with mock.patch.object(cases, "MAX_SIGNIN_CASES_A_DAY", 3), \
                mock.patch.object(cases, "MAX_CASES_A_DAY", 1):
            self.assertContains(self.ask(), "closed until tomorrow", status_code=400)
            # a full sign-in page doesn't stop the church's signed-in users
            r = self.church_client(self.grace, "jane").post("/support/cases/new/", {
                "subject": "Help", "body": "Please"})
            self.assertEqual(r.status_code, 302)

    def test_where_the_form_is(self):
        r = self.church_client(self.grace, "jane").get(self.URL)
        self.assertRedirects(r, "/support/cases/new/", fetch_redirect_response=False)
        lic = Licence.objects.using("control").filter(church=self.grace)
        lic.update(starts_on=timezone.localdate() - dt.timedelta(days=900),
                   ends_on=timezone.localdate() - dt.timedelta(days=500))
        licensing.clear()
        self.assertEqual(self.church_client(self.grace).get(self.URL).status_code, 200)
        with override_settings(TREASURY_MULTI_CHURCH=False):
            self.assertEqual(self.client.get(self.URL).status_code, 404)
            self.assertNotContains(self.client.get("/accounts/login/"), "cant-sign-in")
