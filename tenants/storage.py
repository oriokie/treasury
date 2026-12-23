"""Uploaded files in a folder per church.

In single-church mode files stay exactly where they are today, directly under
MEDIA_ROOT. With a church selected they go under MEDIA_ROOT/churches/<code>/,
and that is also the only folder that church can open. Stored names stay
relative, so a church's files can move with it."""
import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage

from tenants import context


def _subdir():
    church = context.current()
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
