"""Recovery pages must work when static files, JS or context processors fail."""
from django.template.loader import render_to_string
from django.test import SimpleTestCase


class RecoveryTests(SimpleTestCase):
    def test_pages_are_standalone(self):
        for page in ("403", "404", "500", "offline"):
            with self.subTest(page=page):
                html = render_to_string(f"{page}.html")
                self.assertIn("<main>", html)
                self.assertEqual(html.count("<h1 "), 1)
                self.assertNotIn("<link", html)
                self.assertNotIn("<script", html)
                if page == "offline":
                    self.assertIn("Try again", html)
                    self.assertIn("location.reload()", html)
                else:
                    self.assertIn(f"Error {page}", html)
                    self.assertIn('href="/"', html)
                    self.assertNotIn("reload", html)

    def test_unknown_outcomes_do_not_promise_a_write_or_automatic_notification(self):
        html = render_to_string("500.html")
        self.assertIn("check the register", html)
        self.assertNotIn("has been notified", html)
