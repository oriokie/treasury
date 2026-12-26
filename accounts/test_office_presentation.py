"""The mid-login challenge and operator console must be independently usable."""
from django.template.loader import render_to_string
from django.test import SimpleTestCase


class SignInPresentationTests(SimpleTestCase):
    def test_challenge_identifies_the_church_in_both_session_states(self):
        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated):
                html = render_to_string("accounts/twofactor_verify.html", {
                    "CHURCH_NAME": "Example Church",
                    "user": {"is_authenticated": authenticated},
                    "method": "EMAIL",
                    "dest": "a***@example.test",
                })
                self.assertIn("Example Church", html)
                self.assertIn("a***@example.test", html)
                self.assertIn('autocomplete="one-time-code"', html)
                self.assertIn('value="resend"', html)

    def test_staff_login_is_identified_and_loads_local_styles(self):
        html = render_to_string("console/login.html", {"next": "/console/churches/"})
        self.assertIn("Treasury platform console", html)
        self.assertIn('name="next" value="/console/churches/"', html)
        self.assertIn('autocomplete="one-time-code"', html)
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertNotIn("fonts.gstatic.com", html)
