"""The on-screen report, printout and download menu share one reporting period."""
from django.template.loader import render_to_string
from django.test import SimpleTestCase


class ReportPresentationTests(SimpleTestCase):
    def test_downloads_keep_period_and_custom_formats(self):
        html = render_to_string("reports/_exports.html", {
            "can": {"export_reports": True},
            "report": {"export_labels": {"detail": "Detailed workbook"}},
            "querystring": "start=2026-08-01&end=2026-08-31",
        })
        for fmt in ("csv", "xlsx", "pdf", "docx", "detail"):
            with self.subTest(fmt=fmt):
                self.assertIn(f"start=2026-08-01&amp;end=2026-08-31&export={fmt}", html)

    def test_print_stays_available_without_download_rights(self):
        html = render_to_string("reports/_exports.html", {
            "can": {"export_reports": False},
            "report": {"export_labels": {"detail": "Detailed workbook"}},
        })
        self.assertNotIn("export=", html)
        self.assertIn("window.print()", html)

    def test_signatures_in_print_body_and_one_letterhead(self):
        for template, approved in (
            ("board_report", True),
            ("board_report", False),
            ("remittance_batch", True),
        ):
            with self.subTest(template=template, signatures=approved):
                html = render_to_string(f"reports/{template}.html", {
                    "user": {"is_authenticated": True, "username": "office"},
                    "bvis": {"signatures": approved},
                    "batch": {"batch_number": "R-101"},
                    "SITE_NAME": "Treasury",
                })
                title = html.split("<title>", 1)[1].split("</title>", 1)[0]
                self.assertNotIn("<div", title)
                body = html.split("<body", 1)[1]
                self.assertEqual(body.count('class="print-head"'), 1)
                self.assertEqual(body.count('class="print-sign"'), int(approved))
