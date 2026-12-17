"""Installing the app on a phone, and receipt photos from the camera (G1)."""
import json
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.contrib.staticfiles import finders
from django.test import TestCase
from django.urls import reverse

from core.middleware import PortalConfinementMiddleware
from core.roles import MEMBER

TEMPLATES = Path(settings.BASE_DIR) / "templates"


def _allows(url):
    return PortalConfinementMiddleware(lambda r: None)._allowed(url)


class ManifestAndWorkerTests(TestCase):
    def test_manifest_is_public_and_points_at_real_icons(self):
        r = self.client.get(reverse("pwa_manifest"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/manifest+json")
        data = json.loads(r.content)
        self.assertEqual(data["display"], "standalone")
        self.assertEqual(data["start_url"], "/")
        sizes = {i["sizes"] for i in data["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)
        self.assertTrue(any(i.get("purpose") == "maskable" for i in data["icons"]))
        for icon in data["icons"]:
            rel = icon["src"].split(settings.STATIC_URL, 1)[1]
            self.assertTrue(finders.find(rel), f"missing icon {rel}")

    def test_manifest_uses_the_church_name(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.church_name = "Hillside Church"
        cfg.save()
        data = json.loads(self.client.get(reverse("pwa_manifest")).content)
        self.assertEqual(data["name"], "Hillside Church Treasury")

    def test_service_worker_never_caches_pages(self):
        r = self.client.get(reverse("pwa_sw"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", r["Content-Type"])
        self.assertEqual(r["Service-Worker-Allowed"], "/")
        js = r.content.decode()
        assets = json.loads(re.search(r"const ASSETS = (\[.*?\]);", js).group(1))
        # Only static files and the offline page are stored on the phone.
        for a in assets:
            self.assertTrue(a.startswith(settings.STATIC_URL) or a == reverse("pwa_offline"), a)
        # Pages are always fetched; only the offline page is a fallback.
        self.assertIn('req.mode === "navigate"', js)
        self.assertIn('if (req.method !== "GET") return;', js)

    def test_offline_page_is_public(self):
        r = self.client.get(reverse("pwa_offline"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "You're offline")

    def test_a_portal_only_member_can_fetch_all_three(self):
        u = User.objects.create_user("member1", password="pw-12345678")
        u.groups.add(Group.objects.get_or_create(name=MEMBER)[0])
        self.client.force_login(u)
        for name in ("pwa_manifest", "pwa_sw", "pwa_offline"):
            url = reverse(name)
            self.assertTrue(_allows(url), url)
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_pages_link_the_manifest_and_register_the_worker(self):
        u = User.objects.create_superuser("boss", password="pw-12345678")
        self.client.force_login(u)
        r = self.client.get("/")
        self.assertContains(r, 'rel="manifest" href="%s"' % reverse("pwa_manifest"))
        self.assertContains(r, 'name="theme-color"')
        self.assertContains(r, 'rel="apple-touch-icon"')
        self.assertContains(r, "serviceWorker.register")
        self.assertContains(r, "js/camera.js")
        # the login page too, so the app can be installed before signing in
        self.client.logout()
        self.assertContains(self.client.get(reverse("login")), 'rel="manifest"')


class CameraButtonTests(TestCase):
    RECEIPT_TEMPLATES = [
        "cashbook/missing_receipts.html", "cashbook/expense_detail.html",
        "leaders/_request_form.html", "leaders/expenses.html",
        "leaders/advance_detail.html", "benevolent/portal/documents.html",
        "benevolent/portal/request_new.html", "benevolent/portal/request_detail.html",
    ]

    def test_receipt_uploads_are_marked_for_the_camera(self):
        for t in self.RECEIPT_TEMPLATES:
            self.assertIn("data-camera", (TEMPLATES / t).read_text(), t)

    def test_no_box_forces_the_camera(self):
        """capture= on the real box hides the file picker on phones, so a saved
        PDF could not be chosen. The script adds a separate camera button."""
        for path in TEMPLATES.rglob("*.html"):
            self.assertNotRegex(path.read_text(), r'type="file"[^>]*capture=', str(path))

    def test_script_moves_the_photo_into_the_original_box(self):
        js = Path(finders.find("js/camera.js")).read_text()
        self.assertIn("(pointer: coarse)", js)
        self.assertIn('capture", "environment"', js)
        self.assertIn("input.files = dt.files", js)
        self.assertIn("input.multiple", js)
