"""File storage must enforce the same tenant boundary as the database."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import RequestFactory, SimpleTestCase

from tenants.context import NoChurchSelected
from tenants.storage import ChurchFileSystemStorage, serve_church_media


class TenantMediaBoundaryTests(SimpleTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings_override = self.settings(MEDIA_ROOT=self.root, MEDIA_URL="/media/")
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.alpha = SimpleNamespace(media_subdir="churches/alpha")
        self.beta = SimpleNamespace(media_subdir="churches/beta")
        self.legacy = SimpleNamespace(media_subdir="")
        self.storage = ChurchFileSystemStorage()
        (self.root / "churches" / "alpha").mkdir(parents=True)
        (self.root / "churches" / "beta").mkdir(parents=True)
        (self.root / "churches" / "alpha" / "a.txt").write_text("alpha file")
        (self.root / "churches" / "beta" / "b.txt").write_text("beta file")
        (self.root / "root.txt").write_text("legacy file")

    def test_legacy_storage_cannot_open_other_churches_subtree(self):
        with patch("tenants.context.current", return_value=self.legacy):
            for path in ("churches/beta/b.txt", "./churches/beta/b.txt",
                         "x/../churches/beta/b.txt"):
                with self.subTest(path=path), self.assertRaises(SuspiciousFileOperation):
                    self.storage.open(path)
            with self.assertRaises(SuspiciousFileOperation):
                self.storage.save("churches/beta/hidden.txt", ContentFile(b"bad"))
            directories, files = self.storage.listdir("")
            self.assertNotIn("churches", directories)
            self.assertIn("root.txt", files)
            self.assertEqual(self.storage.open("root.txt").read(), b"legacy file")

    def test_church_storage_cannot_traverse_symlinks(self):
        (self.root / "churches" / "alpha" / "link").symlink_to(
            self.root / "churches" / "beta", target_is_directory=True)
        with patch("tenants.context.current", return_value=self.alpha):
            with self.assertRaises(SuspiciousFileOperation):
                self.storage.open("link/b.txt")
            self.assertEqual(self.storage.open("a.txt").read(), b"alpha file")

    def test_multi_church_storage_without_selection_fails_closed(self):
        with patch("tenants.context.current", return_value=None), \
                patch("tenants.context.multi_church", return_value=True):
            with self.assertRaises(NoChurchSelected):
                self.storage.open("root.txt")

    def test_debug_download_checks_church_prefix(self):
        request = RequestFactory().get("/media/churches/alpha/a.txt")
        with patch("tenants.context.current", return_value=self.alpha):
            response = serve_church_media(request, "churches/alpha/a.txt")
            self.assertEqual(b"".join(response.streaming_content), b"alpha file")
            response.close()
            for wrong_path in ("churches/beta/b.txt", "root.txt",
                               "churches/alpha/../beta/b.txt"):
                with self.subTest(wrong_path=wrong_path), self.assertRaises(Http404):
                    serve_church_media(request, wrong_path)
        with patch("tenants.context.current", return_value=self.legacy):
            with self.assertRaises(Http404):
                serve_church_media(request, "churches/beta/b.txt")
