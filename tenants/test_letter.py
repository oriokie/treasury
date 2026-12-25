"""Emails to churches: the styled copy and the plain one say the same."""
from django.core import mail
from django.test import SimpleTestCase

from tenants.letter import Button, Facts, Letter, Quote


class LetterTests(SimpleTestCase):
    def letter(self):
        return Letter("KES 25,000.00, due on 4 Jan 2027", "Dear Grace <b>Church</b>", [
            "The invoice is attached.",
            Facts([("Pay Bill", "123456"), ("SWIFT", "")]),
            Quote("Line one\nLine <two>"),
            Button("See and pay it", "https://grace.example.org/settings/plan/?a=1&b=2",
                   "for treasurers")], sender="Treasury Ltd", footer="Questions? Ask us.")

    def test_the_plain_copy_has_everything(self):
        self.assertEqual(self.letter().text(), (
            "Dear Grace <b>Church</b>,\n\nThe invoice is attached.\n\nPay Bill: 123456\n\n"
            "Line one\nLine <two>\n\nSee and pay it (for treasurers):\n"
            "https://grace.example.org/settings/plan/?a=1&b=2\n\nQuestions? Ask us.\n\n"
            "Treasury Ltd\n"))

    def test_the_styled_copy_escapes_what_people_typed(self):
        html = self.letter().html()
        self.assertIn("Dear Grace &lt;b&gt;Church&lt;/b&gt;,", html)
        self.assertIn("Line one<br>Line &lt;two&gt;", html)
        self.assertIn('href="https://grace.example.org/settings/plan/?a=1&amp;b=2"', html)
        self.assertIn("For treasurers. Or open https://grace", html)
        self.assertNotIn("SWIFT", html)

    def test_both_copies_go_with_the_attachments(self):
        mail.outbox = []
        sent = self.letter().send("Invoice\nINV-1", ["a@example.org", ""],
                                  attachments=[("INV-1.pdf", b"%PDF", "application/pdf")],
                                  reply_to=["billing@example.org"])
        self.assertEqual(sent, 1)
        m = mail.outbox[0]
        self.assertEqual((m.subject, m.to, m.reply_to),
                         ("Invoice INV-1", ["a@example.org"], ["billing@example.org"]))
        self.assertEqual(m.alternatives[0][1], "text/html")
        self.assertEqual(m.attachments[0][0], "INV-1.pdf")
        self.assertEqual(self.letter().send("Nobody", []), 0)
        self.assertEqual(len(mail.outbox), 1)
