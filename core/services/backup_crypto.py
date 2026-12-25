"""Encryption for backup copies that leave the server.

A backup kept on another service has to open again on the day this server is
gone, so it cannot be locked with the server's own key (TREASURY_ENCRYPTION_KEY
lives in a file on that server). Each church has a *recovery key* instead: a
short code the treasurer saves somewhere else. A backup and its recovery key
are all that is needed to restore on a fresh installation.

Format (streamed, so a large backup never sits in memory):

    MAGIC | key id (8) | salt (16) | chunk | chunk | ...

Every chunk is up to CHUNK bytes sealed with AES-256-GCM under a key derived
from the recovery key and the salt. The nonce is the chunk's number plus a
"last chunk" flag, so chunks cannot be reordered, dropped or cut off the end
without the file being refused.
"""
import base64
import hashlib
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"TREASURYBK2\n"
CHUNK = 1024 * 1024
_TAG = 16
_HEADER = len(MAGIC) + 8 + 16


class BackupKeyError(ValueError):
    """The backup cannot be opened; the message is safe to show."""


def new_recovery_key():
    """160 random bits as eight groups of four letters and digits (base32)."""
    raw = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    return "-".join(raw[i:i + 4] for i in range(0, 32, 4))


def _key_bytes(recovery_key):
    text = "".join(c for c in (recovery_key or "").upper() if c.isalnum())
    # base32 has no 0, 1 or 8: read them as the letters they are mistaken for
    text = text.replace("0", "O").replace("1", "I").replace("8", "B")
    try:
        raw = base64.b32decode(text)
    except ValueError:
        raw = b""
    if len(raw) != 20:
        raise BackupKeyError(
            "That is not a complete recovery key. It has 32 letters and digits, "
            "in eight groups of four.")
    return raw


def _key_id(raw):
    return hashlib.sha256(b"treasury-backup-key-id" + raw).digest()[:8]


def _aead(raw, salt):
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                       info=b"treasury-offsite-backup-v2").derive(raw))


def _nonce(index, last):
    return index.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def open_private(path):
    """Open ``path`` for writing, readable by this user only. The temp folder
    is shared with every account on the server."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    return os.fdopen(fd, "wb")


def encrypt_local_backup(data):
    """Seal cron dumps regardless of the optional field-encryption setting.

    The legacy enc1 format is still recognised by backup.open_encrypted.
    Disabling encryption of *database fields* must not turn an advertised
    encrypted backup into an unprotected and unrestorable base64 file.
    """
    from core.fields import _fernet, _PREFIX
    token = _fernet().encrypt(base64.b64encode(data)).decode("ascii")
    return (_PREFIX + token).encode("ascii")


def atomic_private_write(path, data):
    """Publish a complete 0600 backup, never a partly written final file.

    Keep the temporary file on the destination filesystem so the final
    rename is atomic. A failed write leaves any previous copy untouched.
    """
    import tempfile
    folder = os.path.dirname(os.path.abspath(os.fspath(path)))
    fd, temporary = tempfile.mkstemp(prefix=".treasury-backup-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def is_encrypted_backup(path):
    with open(path, "rb") as fh:
        return fh.read(len(MAGIC)) == MAGIC


def encrypt_file(src, dst, recovery_key):
    raw, salt = _key_bytes(recovery_key), os.urandom(16)
    header = MAGIC + _key_id(raw) + salt
    aead = _aead(raw, salt)
    with open(src, "rb") as fin, open_private(dst) as out:
        out.write(header)
        index, chunk = 0, fin.read(CHUNK)
        while True:
            following = fin.read(CHUNK)
            last = not following
            out.write(aead.encrypt(_nonce(index, last), chunk, header))
            if last:
                return
            index, chunk = index + 1, following


def decrypt_file(src, dst, recovery_key):
    """Raises BackupKeyError if the key is wrong or the file is damaged. The
    output is only complete when this returns."""
    raw = _key_bytes(recovery_key)
    with open(src, "rb") as fin, open_private(dst) as out:
        header = fin.read(_HEADER)
        if len(header) != _HEADER or not header.startswith(MAGIC):
            raise BackupKeyError("That file is not an encrypted Treasury backup.")
        if header[len(MAGIC):len(MAGIC) + 8] != _key_id(raw):
            raise BackupKeyError("That recovery key does not belong to this backup.")
        aead = _aead(raw, header[-16:])
        index, chunk = 0, fin.read(CHUNK + _TAG)
        while True:
            following = fin.read(CHUNK + _TAG)
            last = not following
            try:
                out.write(aead.decrypt(_nonce(index, last), chunk, header))
            except InvalidTag:
                raise BackupKeyError(
                    "That backup file is damaged or incomplete, so it cannot be opened.")
            if last:
                return
            index, chunk = index + 1, following
