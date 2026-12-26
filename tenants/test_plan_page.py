"""What the Plan and billing page tells a church, state by state."""
import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from billing.models import Invoice
from tenants import licensing, plan_page
from tenants.test_licensing import info

END = dt.date(2027, 3, 10)


def at(days):
    return END + dt.timedelta(days=days)


def paid(**kw):
    base = dict(starts_on=at(-364), ends_on=END, price=Decimal("25000"))
    base.update(kw)
    return info(**base)


def says(lic, today):
    state = lic.state(today)
    return plan_page.badge(lic, state, today), plan_page.summary(lic, state)


class PlanInWordsTests(SimpleTestCase):
    def test_the_badge_and_sentence_for_every_state(self):
        lic = paid()
        for today, badge, words in (
                (at(-200), ("Active", "green"), "KES 25,000 a year. Paid until 10 Mar 2027."),
                (at(-5), ("Ends in 5 days", "amber"), "The next year starts on 11 Mar 2027"),
                (at(-1), ("Ends tomorrow", "amber"), "loses nothing"),
                (at(0), ("Ends today", "amber"), "loses nothing"),
                (at(1), ("Grace period", "amber"), "Everything works until 24 Mar 2027"),
                (at(15), ("Read-only", "red"), "nothing can be added or changed"),
                (at(91), ("Licence ended", "red"), "Your records are safe"),
        ):
            with self.subTest(today=today):
                got, sentence = says(lic, today)
                self.assertEqual(got, badge)
                self.assertIn(words, sentence)

    def test_a_trial_a_hand_extension_and_no_end_date(self):
        trial = paid(term="trial", starts_on=at(-29))
        got, sentence = says(trial, at(-5))
        self.assertEqual(got, ("Trial", "amber"))
        self.assertIn("Your trial runs until 10 Mar 2027", sentence)
        # the paid term, not the extension, is where the next one counts from
        got, sentence = says(paid(extended_until=at(10)), at(2))
        self.assertIn("Extended until 20 Mar 2027. The next year counts from 11 Mar 2027",
                      sentence)
        got, sentence = says(info(), END)
        self.assertEqual(got, ("Active", "green"))
        self.assertIn("nothing to renew", sentence)

    def test_a_licence_file_that_could_not_be_checked(self):
        bad = info(source="file", problem="The signature does not match.")
        self.assertIn("could not be checked", says(bad, END)[1])
        self.assertEqual(plan_page.timeline(bad, END), [])

    def test_when_the_next_invoice_comes(self):
        lic = paid()
        self.assertIn("8 Feb 2027, 30 days before",
                      plan_page.renewal_notice(lic, licensing.ACTIVE, 30, at(-200)))
        self.assertEqual(plan_page.renewal_notice(lic, licensing.ACTIVE, 60, at(-40)), "")
        self.assertEqual(plan_page.renewal_notice(lic, licensing.GRACE, 30, at(3)), "")
        self.assertNotIn("invoice", plan_page.renewal_notice(info(), licensing.ACTIVE, 30, END))


class TimelineTests(SimpleTestCase):
    def test_the_line_follows_the_licence(self):
        lic = paid()
        for today, now in ((at(-200), "full"), (at(0), "full"), (at(1), "grace"),
                           (at(14), "grace"), (at(15), "readonly"), (at(90), "readonly"),
                           (at(91), "closed")):
            with self.subTest(today=today):
                line = plan_page.timeline(lic, today)
                self.assertEqual([t["key"] for t in line],
                                 ["full", "grace", "readonly", "closed"])
                here = [t["key"] for t in line if t["status"] == "now"]
                self.assertEqual(here, [now])
                self.assertTrue(all(t["filled"] == 100 for t in line if t["status"] == "done"))
                self.assertTrue(all(t["filled"] == 0 for t in line if t["status"] == "next"))
        half = plan_page.timeline(lic, at(-182))[0]
        self.assertEqual(half["filled"], 50)
        self.assertEqual(half["when"], "until 10 Mar 2027")

    def test_no_grace_days_and_no_end_date(self):
        line = plan_page.timeline(paid(grace_days=0), at(1))
        self.assertEqual([t["key"] for t in line], ["full", "readonly", "closed"])
        self.assertEqual(line[1]["status"], "now")
        self.assertEqual(plan_page.timeline(info(), END), [])


class BillTests(SimpleTestCase):
    def _invoice(self, pk, status=Invoice.SENT, due=0, total="25000", left=None):
        """A stand-in with an invoice's own words, so no database is needed."""
        return SimpleNamespace(
            pk=pk, status=status, due_date=at(due), issue_date=at(due - 14),
            total=Decimal(total), balance=Decimal(total if left is None else left),
            kind=Invoice.RENEWAL,
            is_overdue=lambda today: at(due) < today and Decimal(left or total) > 0,
            **{k: getattr(Invoice, k) for k in ("RENEWAL", "CHANGE", "SENT", "PART_PAID",
                                                "PAID", "VOID")})

    def test_the_invoice_due_first_comes_first(self):
        later, first = self._invoice(1, due=9), self._invoice(2, due=2)
        paid_, void = (self._invoice(3, Invoice.PAID, left="0"),
                       self._invoice(4, Invoice.VOID, left="0"))
        self.assertEqual([i.pk for i in plan_page.payable([later, paid_, first, void])], [2, 1])

    def test_what_an_invoice_says(self):
        b = plan_page.bill(self._invoice(1, due=5), END)
        self.assertEqual((b["title"], b["when"], b["left"], b["of"], b["label"]),
                         ("Renewal", "due 15 Mar 2027", "25,000", "", "To pay"))
        b = plan_page.bill(self._invoice(1, Invoice.PART_PAID, due=5, left="10000.50"), END)
        self.assertEqual((b["left"], b["of"], b["label"]), ("10,000.50", "25,000", "Part paid"))
        b = plan_page.bill(self._invoice(1, due=-5), END)
        self.assertEqual((b["when"], b["label"], b["tone"]),
                         ("was due 5 Mar 2027", "Overdue", "red"))
        self.assertEqual(plan_page.bill(self._invoice(1, Invoice.PAID, left="0"), END)["label"],
                         "Paid")

    def test_due_payment_and_invoice_list_have_independent_phone_labels(self):
        from django.template.loader import render_to_string

        due = plan_page.bill(self._invoice(12), END)
        due["pay"] = True
        html = render_to_string("tenants/licence_billing.html", {
            "due": due, "bills": [due], "mpesa_on": True,
            "user": SimpleNamespace(is_authenticated=True, username="treasurer"),
        })
        for name in ("due-phone-12", "phone-12"):
            self.assertEqual(html.count(f'id="{name}"'), 1)
            self.assertEqual(html.count(f'for="{name}"'), 1)
