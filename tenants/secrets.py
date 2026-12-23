"""Encryption for control-database secrets (church database passwords and
church keys). Always the deployment key, whichever church is active."""
from core import fields as _fields


def _platform_fernet():
    from django.conf import settings
    material = getattr(settings, "ENCRYPTION_KEY", "") or settings.SECRET_KEY
    return _fields._fernet(material)


def encrypt(value):
    if value in (None, ""):
        return value
    token = _platform_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return _fields._PREFIX + token


def decrypt(value):
    if value in (None, "") or not value.startswith(_fields._PREFIX):
        return value
    try:
        return _platform_fernet().decrypt(
            value[len(_fields._PREFIX):].encode("ascii")).decode("utf-8")
    except Exception:  # noqa: BLE001 - wrong key: leave it as stored
        return value
