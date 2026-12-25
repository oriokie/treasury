"""Uploaded files in a folder per church.

In single-church mode files stay exactly where they are today, directly under
MEDIA_ROOT. With a church selected they go under MEDIA_ROOT/churches/<code>/,
and that is also the only folder that church can open. Stored names stay
relative, so a church's files can move with it."""
import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.exceptions import SuspiciousFileOperation

from tenants import context


def _subdir():
    church = context.current()
    if church is None and context.multi_church():
        raise context.NoChurchSelected("Select a church before opening uploaded files.")
    return church.media_subdir if church is not None else ""


def church_media_root():
    """The folder the active church's files live in (MEDIA_ROOT with none)."""
    root = str(settings.MEDIA_ROOT)
    sub = _subdir()
    return os.path.join(root, sub) if sub else root


class ChurchFileSystemStorage(FileSystemStorage):

    @property
    def base_location(self):
        if self._location is not None:
            return self._location
        return church_media_root()

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    @property
    def base_url(self):
        if self._base_url is not None:
            return self._base_url if self._base_url.endswith("/") \
                else self._base_url + "/"
        url = settings.MEDIA_URL
        if not url.endswith("/"):
            url += "/"
        sub = _subdir()
        return f"{url}{sub}/" if sub else url


    def path(self, name):
        path = super().path(name)
        root = os.path.realpath(self.location)
        target = os.path.realpath(path)
        # FileSystemStorage.safe_join rejects lexical traversal, but a preexisting
        # symlink can still point out of a tenant's directory.
        if os.path.commonpath((root, target)) != root:
            raise SuspiciousFileOperation("Upload path leaves the church's media directory.")
        # The legacy church at MEDIA_ROOT must never read/write/list files
        # belonging to other churches, even through a stored FileField name.
        media_root = os.path.realpath(settings.MEDIA_ROOT)
        if self._location is None and root != os.path.normpath(os.path.join(media_root, _subdir())):
            raise SuspiciousFileOperation("The church's media folder is redirected by a symlink.")
        reserved = os.path.join(media_root, "churches")
        if (root == media_root and
                (os.path.commonpath((reserved, target)) == reserved
                 or os.path.commonpath((reserved, os.path.abspath(path))) == reserved)):
            raise SuspiciousFileOperation("The churches media directory is reserved.")
        return path

    def url(self, name):
        self.path(name)
        return super().url(name)

    def listdir(self, path):
        directories, files = super().listdir(path)
        if os.path.realpath(self.path(path)) == os.path.realpath(settings.MEDIA_ROOT):
            directories = [directory for directory in directories if directory != "churches"]
        return directories, files


def serve_church_media(request, path):
    """Development-only Django file serving, honoring the active tenant.

    The URL includes the storage's subdirectory, but an incoming URL must
    never be interpreted relative to the deployment-wide MEDIA_ROOT.
    """
    from django.core.files.storage import default_storage
    from django.http import Http404
    from django.views.static import serve

    subdir = _subdir()
    if subdir:
        prefix = subdir + "/"
        if not path.startswith(prefix):
            raise Http404
        path = path[len(prefix):]
    try:
        default_storage.path(path)
    except SuspiciousFileOperation:
        raise Http404 from None
    return serve(request, path, document_root=default_storage.location)
