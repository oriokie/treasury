"""The places an off-server backup can go.

Each destination can put a file, say how big it is there, get it back and
delete it. They are written on the standard library so nothing extra has to be
installed; only SFTP needs a package (paramiko, in requirements.txt).

Every failure is raised as OffsiteError with a sentence a treasurer can act on.
"""
import base64
import datetime as dt
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import logging
import posixpath
import re
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from django.conf import settings

from core.models_offsite import OffsiteBackup
from core.services.net import _contexts, _is_ssl_error

Kind = OffsiteBackup.Kind
TIMEOUT = 120                      # seconds without progress, not in total
S3_SINGLE_LIMIT = 5 * 1024 ** 3    # the largest file S3 takes in one request
GOOGLE_AUTH = "https://oauth2.googleapis.com"
GOOGLE_API = "https://www.googleapis.com"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/drive.file"
GOOGLE_CHUNK = 16 * 1024 * 1024    # must be a multiple of 256 KB


class OffsiteError(Exception):
    """Something went wrong at the destination; the message is for the user."""


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    help: str = ""
    placeholder: str = ""
    required: bool = True
    secret: bool = False
    multiline: bool = False


# --------------------------------------------------------------------------
# Network helpers
# --------------------------------------------------------------------------

def check_host(host, port):
    """Resolve ``host`` and return (first address, True if on a private
    network). On a server shared by several churches a private address would
    reach the platform's own internals, so it is refused there."""
    from tenants.context import multi_church
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise OffsiteError(f"The server name “{host}” could not be found. "
                           f"Check it for typing mistakes.")
    ips = [ipaddress.ip_address(f[4][0].split("%")[0]) for f in found]
    private = any(not ip.is_global for ip in ips)
    if private and multi_church():
        raise OffsiteError(f"“{host}” is a private address. Use a server that "
                           f"can be reached from the internet.")
    return str(ips[0]), private


def check_url(url):
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme not in ("https", "http") or not parts.hostname or port == -1:
        raise OffsiteError("The address must be a full web address starting with https://")
    _, private = check_host(parts.hostname, port or (443 if parts.scheme == "https" else 80))
    if parts.scheme == "http" and not private:
        raise OffsiteError("The address must start with https:// so the password "
                           "is not sent in the open.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the credentials to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


class _Progress:
    """A readable file that reports as it is read, so a long upload shows signs
    of life."""

    def __init__(self, fh, size, tick):
        self.fh, self.left, self.tick = fh, size, tick

    def read(self, n=-1):
        n = self.left if n is None or n < 0 else min(n, self.left)
        data = self.fh.read(n)
        self.left -= len(data)
        self.tick()
        return data


def http_call(method, url, headers=None, body=b"", size=None, out=None, tick=None):
    """One HTTPS request. ``body`` is bytes, or an open file of ``size`` bytes
    from its current position. A 2xx answer is written to ``out`` if given.
    Returns (status, headers, text); an HTTP error status is returned, not
    raised."""
    hdrs = {"User-Agent": "ChurchTreasury/1.0", **(headers or {})}
    tick = tick or (lambda: None)
    streaming = not isinstance(body, bytes)
    start = body.tell() if streaming else 0
    if method in ("PUT", "POST"):
        hdrs["Content-Length"] = str(size if streaming else len(body))
        hdrs.setdefault("Content-Type", "application/octet-stream")
    last = None
    for ctx in _contexts():
        data = None
        if method in ("PUT", "POST"):
            data = body
            if streaming:
                body.seek(start)
                data = _Progress(body, size, tick)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        opener = urllib.request.build_opener(
            _NoRedirect, urllib.request.HTTPSHandler(context=ctx))
        try:
            with opener.open(req, timeout=TIMEOUT) as resp:
                if out is None:
                    return resp.status, resp.headers, resp.read(2_000_000).decode("utf-8", "replace")
                while chunk := resp.read(256 * 1024):
                    out.write(chunk)
                    tick()
                return resp.status, resp.headers, ""
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read(200_000).decode("utf-8", "replace")
        except (OSError, http.client.HTTPException) as exc:
            last = exc
            if _is_ssl_error(exc):
                continue
            break
    host = urllib.parse.urlsplit(url).hostname
    reason = getattr(last, "reason", None) or last
    if last is not None and _is_ssl_error(last):
        raise OffsiteError(f"The security certificate of {host} could not be checked ({reason}).")
    raise OffsiteError(f"The connection to {host} failed ({reason}).")


def _join(folder, name):
    folder = (folder or "").strip().strip("/")
    return f"{folder}/{name}" if folder else name


# --------------------------------------------------------------------------
# Destinations
# --------------------------------------------------------------------------

class Destination:
    kind = ""
    blurb = ""
    fields = ()

    def __init__(self, options, tick=None):
        self.o = options
        self.tick = tick or (lambda: None)
        #: details found out while connecting (a host's key, a folder id) that
        #: the caller should save with the options
        self.learned = {}

    def opt(self, name):
        return (self.o.get(name) or "").strip()

    @property
    def place(self):
        return ""

    @classmethod
    def clean(cls, values):
        """Check typed values before they are saved. Raises OffsiteError."""
        for f in cls.fields:
            if f.required and not values.get(f.name):
                raise OffsiteError(f"Fill in “{f.label}”.")
        return values

    def put(self, path, name):
        raise NotImplementedError

    def size(self, remote_id):
        """Bytes stored there, or None if the service does not say."""
        raise NotImplementedError

    def get(self, remote_id, out):
        raise NotImplementedError

    def delete(self, remote_id):
        raise NotImplementedError

    def test(self):
        """Send a small file, read it back and delete it. Returns a sentence;
        raises OffsiteError if the copy could not be made or read."""
        import os
        import tempfile
        token = secrets.token_bytes(64)
        fd, path = tempfile.mkstemp()
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(token)
            remote = self.put(path, f"treasury-connection-test-{secrets.token_hex(4)}.txt")
        finally:
            os.unlink(path)
        back = io.BytesIO()
        try:
            self.get(remote, back)
        except OffsiteError as exc:
            raise OffsiteError(f"A test file was sent but could not be read back. {exc}")
        if back.getvalue() != token:
            raise OffsiteError("A test file was sent, but what came back was different.")
        try:
            self.delete(remote)
        except OffsiteError:
            return ("A test file was sent and read back. It could not be deleted, so old "
                    "copies will not be tidied away automatically.")
        return "A test file was sent, read back and deleted."


class S3Destination(Destination):
    kind = Kind.S3
    blurb = ("Amazon's storage, or any service that works the same way (Wasabi, "
             "Cloudflare R2, DigitalOcean Spaces, MinIO).")
    fields = (
        Field("bucket", "Bucket name", placeholder="my-church-backups"),
        Field("region", "Region", placeholder="eu-west-1",
              help="Shown next to the bucket in the Amazon console."),
        Field("access_key", "Access key ID"),
        Field("secret_key", "Secret access key", secret=True),
        Field("folder", "Folder in the bucket", required=False, placeholder="treasury"),
        Field("endpoint", "Service address", required=False,
              placeholder="https://s3.eu-central-1.wasabisys.com",
              help="Leave blank for Amazon. For a similar service, its S3 address."),
    )

    @classmethod
    def clean(cls, values):
        values = super().clean(values)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-_]{2,62}", values["bucket"]):
            raise OffsiteError("That bucket name is not valid. Enter the name only, "
                               "not a web address.")
        if not re.fullmatch(r"[a-z0-9\-]{2,40}", values["region"]):
            raise OffsiteError("That region is not valid. It looks like eu-west-1.")
        if values.get("endpoint") and "://" not in values["endpoint"]:
            values["endpoint"] = "https://" + values["endpoint"]
        return values

    @property
    def region(self):
        return self.opt("region")

    @property
    def base(self):
        return (self.opt("endpoint") or f"https://s3.{self.region}.amazonaws.com").rstrip("/")

    @property
    def place(self):
        # with the service's address, so that two services holding a bucket of
        # the same name are never taken for one place
        where = _join(self.opt("bucket"), self.opt("folder").strip("/")).rstrip("/")
        host = urllib.parse.urlsplit(self.opt("endpoint")).netloc
        return f"{host}/{where}" if host else where

    def _call(self, method, key, query="", body=b"", size=None, sha=None, out=None):
        check_url(self.base)
        host = urllib.parse.urlsplit(self.base).netloc
        path = "/" + urllib.parse.quote(f"{self.opt('bucket')}/{key}", safe="/-_.~")
        now = dt.datetime.now(dt.timezone.utc)
        stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
        sha = sha or hashlib.sha256(body).hexdigest()
        signed = "host;x-amz-content-sha256;x-amz-date"
        canonical = "\n".join([method, path, query, f"host:{host}",
                               f"x-amz-content-sha256:{sha}", f"x-amz-date:{stamp}",
                               "", signed, sha])
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope,
                             hashlib.sha256(canonical.encode()).hexdigest()])
        k = ("AWS4" + self.opt("secret_key")).encode()
        for part in (day, self.region, "s3", "aws4_request"):
            k = hmac.new(k, part.encode(), hashlib.sha256).digest()
        sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        headers = {
            "x-amz-date": stamp, "x-amz-content-sha256": sha,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={self.opt('access_key')}/{scope}, "
                             f"SignedHeaders={signed}, Signature={sig}"}
        return http_call(method, self.base + path + (f"?{query}" if query else ""),
                         headers, body, size=size, out=out, tick=self.tick)

    def _fail(self, status, text, doing):
        m = re.search(r"<Code>([^<]+)</Code>", text or "")
        code = m.group(1) if m else ""
        said = {
            "InvalidAccessKeyId": "The access key ID was not recognised.",
            "SignatureDoesNotMatch": "The secret key does not match the access key ID.",
            "InvalidBucketName": "That bucket name is not valid.",
            "NoSuchBucket": "There is no bucket with that name.",
            "AccessDenied": "The key is not allowed to do this. It needs permission to "
                            "read, write and delete files in this bucket.",
            "RequestTimeTooSkewed": "This server's clock is wrong, so the request was refused.",
        }.get(code)
        if not said and (status in (301, 307) or code in (
                "AuthorizationHeaderMalformed", "PermanentRedirect", "IllegalLocationConstraintException")):
            said = "The bucket is in a different region from the one entered."
        raise OffsiteError(f"{doing} failed. " + (said or f"The service answered {code or 'HTTP'} {status}."))

    @staticmethod
    def _split(remote_id):
        key, _, version = remote_id.partition("\n")
        return key, version

    def put(self, path, name):
        key = _join(self.opt("folder"), name)
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while chunk := fh.read(1024 * 1024):
                digest.update(chunk)
            size = fh.tell()
            if size > S3_SINGLE_LIMIT:
                raise OffsiteError("The backup is over 5 GB, more than this service takes in "
                                   "one file. Leave uploaded files out, or use another destination.")
            fh.seek(0)
            status, headers, text = self._call("PUT", key, body=fh, size=size,
                                               sha=digest.hexdigest())
        if status not in (200, 201):
            self._fail(status, text, "Sending the file")
        # With versioning on (always, at Backblaze) a plain delete only hides
        # the file and it goes on taking up paid space; the version deletes it.
        version = headers.get("x-amz-version-id") or ""
        return key + (f"\n{version}" if version and version != "null" else "")

    def size(self, remote_id):
        key, _ = self._split(remote_id)
        status, headers, text = self._call("HEAD", key)
        if status != 200:
            self._fail(status, text, "Checking the file")
        length = headers.get("Content-Length")
        return int(length) if length else None

    def get(self, remote_id, out):
        key, _ = self._split(remote_id)
        status, _h, text = self._call("GET", key, out=out)
        if status != 200:
            self._fail(status, text, "Reading the file back")

    def delete(self, remote_id):
        key, version = self._split(remote_id)
        query = "versionId=" + urllib.parse.quote(version, safe="-_.~") if version else ""
        status, _h, text = self._call("DELETE", key, query=query)
        if query and status in (400, 403):    # may delete files but not versions
            status, _h, text = self._call("DELETE", key)
        if status not in (200, 202, 204, 404):
            self._fail(status, text, "Deleting the file")


class B2Destination(S3Destination):
    kind = Kind.B2
    blurb = "Low-cost storage made for backups."
    fields = (
        Field("bucket", "Bucket name", placeholder="my-church-backups"),
        Field("endpoint", "Endpoint", placeholder="s3.eu-central-003.backblazeb2.com",
              help="Shown under the bucket's name on Backblaze's Buckets page."),
        Field("access_key", "keyID",
              help="From an application key made for this bucket. The account's master key "
                   "does not work here."),
        Field("secret_key", "applicationKey", secret=True,
              help="Backblaze shows this once, when the key is made."),
        Field("folder", "Folder in the bucket", required=False, placeholder="treasury"),
    )

    @classmethod
    def clean(cls, values):
        host = re.sub(r"^https?://", "", (values.get("endpoint") or "").strip().lower()).strip("/")
        m = re.fullmatch(r"s3\.([a-z0-9\-]+)\.backblazeb2\.com", host)
        if host and not m:
            raise OffsiteError("That endpoint is not a Backblaze one. It looks like "
                               "s3.eu-central-003.backblazeb2.com.")
        values["endpoint"] = f"https://{host}" if host else ""
        values["region"] = m.group(1) if m else ""
        if not values["endpoint"]:
            raise OffsiteError("Fill in “Endpoint”.")
        return super().clean(values)


class SFTPDestination(Destination):
    kind = Kind.SFTP
    blurb = "A server you or a friend runs, a storage box or an office NAS."
    fields = (
        Field("host", "Server", placeholder="backup.example.org"),
        Field("port", "Port", required=False, placeholder="22"),
        Field("username", "User name"),
        Field("password", "Password", required=False, secret=True,
              help="Give a password or a private key."),
        Field("private_key", "Private key", required=False, secret=True, multiline=True,
              help="The whole key, including its BEGIN and END lines, with no passphrase."),
        Field("folder", "Folder", required=False, placeholder="treasury-backups",
              help="Made if it does not exist. Starts from the user's home folder unless it "
                   "begins with /."),
    )

    @classmethod
    def clean(cls, values):
        values = super().clean(values)
        if not re.fullmatch(r"[A-Za-z0-9.\-:_]+", values["host"]):
            raise OffsiteError("Enter the server's name or address only, such as backup.example.org.")
        port = values.get("port") or "22"
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise OffsiteError("The port must be a number, normally 22.")
        values["port"] = port
        if not values.get("password") and not values.get("private_key"):
            raise OffsiteError("Give a password or a private key.")
        if values.get("private_key"):
            cls._load_key(values["private_key"])
        return values

    @staticmethod
    def _paramiko():
        try:
            import paramiko
        except ImportError:
            raise OffsiteError("The server is missing the “paramiko” package. Run the app's "
                               "update again, or pip install -r requirements.txt.")
        # it logs every connection at INFO
        logging.getLogger("paramiko").setLevel(logging.WARNING)
        return paramiko

    @classmethod
    def _load_key(cls, text):
        paramiko = cls._paramiko()
        text = text.replace("\r\n", "\n").strip() + "\n"
        for kind in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
            try:
                return kind.from_private_key(io.StringIO(text))
            except paramiko.PasswordRequiredException:
                raise OffsiteError("The private key has a passphrase. Use a key without one.")
            except (paramiko.SSHException, ValueError, IndexError):
                continue
        raise OffsiteError("The private key could not be read. Paste all of it, including "
                           "its BEGIN and END lines.")

    @property
    def place(self):
        folder = self.opt("folder")
        port = self.opt("port")
        return f"{self.opt('username')}@{self.opt('host')}" + (
            f" port {port}" if port not in ("", "22") else "") + (f":{folder}" if folder else "")

    def _session(self):
        """An open (client, sftp) pair. The server's identity is remembered the
        first time and must be the same ever after."""
        paramiko = self._paramiko()
        host, port = self.opt("host"), int(self.opt("port") or 22)
        address, _ = check_host(host, port)
        client = paramiko.SSHClient()
        name = host if port == 22 else f"[{host}]:{port}"
        known = self.opt("host_key")
        if known:
            kind, _, data = known.partition(" ")
            client.get_host_keys().add(
                name, kind, paramiko.PKey.from_type_string(kind, base64.b64decode(data)))
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        else:
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        key = self._load_key(self.o["private_key"]) if self.opt("private_key") else None
        try:
            sock = socket.create_connection((address, port), timeout=30)
            client.connect(host, port=port, username=self.opt("username"),
                           password=self.o.get("password") or None, pkey=key, sock=sock,
                           look_for_keys=False, allow_agent=False, timeout=30,
                           banner_timeout=30, auth_timeout=30)
            sftp = client.open_sftp()
            sftp.get_channel().settimeout(TIMEOUT)
        except paramiko.AuthenticationException:
            client.close()
            raise OffsiteError("The server refused the user name with that password or key.")
        except paramiko.BadHostKeyException:
            client.close()
            raise OffsiteError(
                "The server's identity has changed since it was set up. If it was reinstalled "
                "or replaced, press “Forget this server's identity” and test again. If not, "
                "do not go on: something else may be answering in its place.")
        except (paramiko.SSHException, OSError, EOFError) as exc:
            client.close()
            raise OffsiteError(f"Could not connect to {host} on port {port} ({exc}).")
        if not known:
            hk = client.get_transport().get_remote_server_key()
            self.learned["host_key"] = f"{hk.get_name()} {hk.get_base64()}"
            self.o["host_key"] = self.learned["host_key"]
        return client, sftp

    def _do(self, doing, work):
        paramiko = self._paramiko()
        client, sftp = self._session()
        try:
            return work(sftp)
        except PermissionError:
            raise OffsiteError(f"{doing} failed. The user may not write in that folder.")
        except FileNotFoundError:
            raise OffsiteError(f"{doing} failed. The file or folder is not there.")
        except (paramiko.SSHException, OSError, EOFError) as exc:
            raise OffsiteError(f"{doing} failed ({exc}).")
        finally:
            client.close()

    def _make_folder(self, sftp):
        folder = self.opt("folder")
        path = "/" if folder.startswith("/") else ""
        for part in filter(None, folder.split("/")):
            path = posixpath.join(path, part)
            try:
                sftp.stat(path)
            except FileNotFoundError:
                sftp.mkdir(path)
        return path

    def put(self, path, name):
        def work(sftp):
            target = posixpath.join(self._make_folder(sftp), name)
            part = target + ".part"
            sftp.put(path, part, callback=lambda *_: self.tick(), confirm=True)
            sftp.rename(part, target)      # a half-sent file never has the real name
            return target
        return self._do("Sending the file", work)

    def size(self, remote_id):
        return self._do("Checking the file", lambda s: s.stat(remote_id).st_size)

    def get(self, remote_id, out):
        self._do("Reading the file back",
                 lambda s: s.getfo(remote_id, out, callback=lambda *_: self.tick()))

    def delete(self, remote_id):
        def work(sftp):
            try:
                sftp.remove(remote_id)
            except FileNotFoundError:
                pass
        self._do("Deleting the file", work)


class WebDAVDestination(Destination):
    kind = Kind.WEBDAV
    blurb = "Your own cloud, or any storage with a WebDAV address."
    fields = (
        Field("url", "Folder address",
              placeholder="https://cloud.example.org/remote.php/dav/files/treasury/backups/",
              help="In Nextcloud: Files, then Files settings, then WebDAV. Add the folder's "
                   "name at the end."),
        Field("username", "User name", required=False),
        Field("password", "Password", required=False, secret=True,
              help="In Nextcloud, make an app password under Settings, Security."),
    )

    @classmethod
    def clean(cls, values):
        values = super().clean(values)
        if not values["url"].lower().startswith(("https://", "http://")):
            raise OffsiteError("The address must be a full web address starting with https://")
        return values

    @property
    def place(self):
        parts = urllib.parse.urlsplit(self.opt("url"))
        return (parts.netloc.rpartition("@")[2] + parts.path).rstrip("/")

    def _call(self, method, url, **kw):
        check_url(url)
        headers = {}
        if self.opt("username"):
            pair = f"{self.opt('username')}:{self.o.get('password') or ''}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode("ascii")
        return http_call(method, url, headers, tick=self.tick, **kw)

    def _fail(self, status, doing):
        said = {401: "The user name or password was refused.",
                403: "This user may not do that in this folder.",
                404: "The folder is not there.", 409: "The folder is not there.",
                507: "The storage is full."}.get(status)
        if 300 <= status < 400:
            said = "The address points somewhere else. Use the storage's final address."
        raise OffsiteError(f"{doing} failed. " + (said or f"The server answered HTTP {status}."))

    def put(self, path, name):
        import os
        base = self.opt("url").rstrip("/") + "/"
        url, size = base + urllib.parse.quote(name), os.path.getsize(path)
        with open(path, "rb") as fh:
            status, _h, _t = self._call("PUT", url, body=fh, size=size)
            if status in (404, 409):           # the folder may not exist yet
                self._call("MKCOL", base)
                fh.seek(0)
                status, _h, _t = self._call("PUT", url, body=fh, size=size)
        if not 200 <= status < 300:
            self._fail(status, "Sending the file")
        return url

    def size(self, remote_id):
        status, headers, _t = self._call("HEAD", remote_id)
        length = headers.get("Content-Length")
        return int(length) if status == 200 and length else None

    def get(self, remote_id, out):
        status, _h, _t = self._call("GET", remote_id, out=out)
        if status != 200:
            self._fail(status, "Reading the file back")

    def delete(self, remote_id):
        status, _h, _t = self._call("DELETE", remote_id)
        if status not in (200, 202, 204, 404):
            self._fail(status, "Deleting the file")


def google_client(options):
    """(client id, secret): the platform's own if the server has one, else what
    this church typed."""
    cid = getattr(settings, "GOOGLE_BACKUP_CLIENT_ID", "")
    if cid:
        return cid, getattr(settings, "GOOGLE_BACKUP_CLIENT_SECRET", "")
    return (options.get("client_id") or "").strip(), (options.get("client_secret") or "").strip()


class GoogleDriveDestination(Destination):
    """Google Drive, signed in with a code typed at google.com/device.

    That sign-in needs no return address, so one Google client serves every
    church whatever its web address. The permission asked for (drive.file) only
    reaches files this app made; it cannot see the rest of the Drive.
    """
    kind = Kind.GDRIVE
    blurb = "The church's own Google account. Free up to the account's storage."
    fields = (
        Field("client_id", "Google client ID",
              placeholder="1234567890-abc.apps.googleusercontent.com"),
        Field("client_secret", "Google client secret", secret=True),
    )

    @classmethod
    def clean(cls, values):
        if getattr(settings, "GOOGLE_BACKUP_CLIENT_ID", ""):
            return values
        return super().clean(values)

    @property
    def place(self):
        return self.opt("email") or "Google Drive"

    @staticmethod
    def _form(path, fields):
        status, _h, text = http_call(
            "POST", GOOGLE_AUTH + path, {"Content-Type": "application/x-www-form-urlencoded"},
            urllib.parse.urlencode(fields).encode())
        try:
            data = json.loads(text)
        except ValueError:
            data = {}
        return status, data if isinstance(data, dict) else {}

    def start_sign_in(self):
        """Ask Google for a code. Returns what the page shows and polls with."""
        cid, _ = google_client(self.o)
        status, data = self._form("/device/code", {"client_id": cid, "scope": GOOGLE_SCOPE})
        if status != 200 or not data.get("device_code"):
            if data.get("error") in ("invalid_client", "unauthorized_client"):
                raise OffsiteError("Google did not accept the client ID. It must be of the type "
                                   "“TVs and Limited Input devices”.")
            raise OffsiteError(f"Google did not give a sign-in code ({data.get('error') or status}).")
        return {"device_code": data["device_code"], "user_code": data["user_code"],
                "url": data.get("verification_url") or "https://www.google.com/device",
                "interval": max(5, int(data.get("interval") or 5)),
                "expires": dt.datetime.now(dt.timezone.utc).timestamp()
                + int(data.get("expires_in") or 1800)}

    def finish_sign_in(self, pending):
        """True once the person has approved (the details are in ``learned``),
        False while waiting."""
        cid, secret = google_client(self.o)
        _status, data = self._form("/token", {
            "client_id": cid, "client_secret": secret, "device_code": pending["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        error = data.get("error")
        if error in ("authorization_pending", "slow_down"):
            return False
        if error:
            raise OffsiteError({
                "access_denied": "The request was turned down at Google.",
                "expired_token": "The code ran out. Press Connect to get a new one.",
                "invalid_grant": "The code ran out. Press Connect to get a new one.",
                "invalid_client": "Google did not accept the client secret.",
                "admin_policy_enforced": "This Google account's administrator does not allow it.",
            }.get(error, f"Google answered: {error}."))
        if GOOGLE_SCOPE not in (data.get("scope") or GOOGLE_SCOPE).split():
            raise OffsiteError("The Drive permission was not ticked at Google. Press Connect and "
                               "allow it.")
        if not data.get("refresh_token"):
            raise OffsiteError("Google did not give lasting access. Press Connect to try again.")
        self.o["refresh_token"] = data["refresh_token"]
        self._token = data.get("access_token")
        _s, about = self._api("GET", "/drive/v3/about?fields=user(emailAddress)")
        self.learned.update(refresh_token=data["refresh_token"], folder_id="",
                            email=(about.get("user") or {}).get("emailAddress") or "")
        self.o.update(self.learned)
        return True

    def disconnect(self):
        if self.opt("refresh_token"):
            self._form("/revoke", {"token": self.opt("refresh_token")})

    def _access(self):
        if getattr(self, "_token", None):
            return self._token
        if not self.opt("refresh_token"):
            raise OffsiteError("Google Drive is not connected yet. Press Connect.")
        cid, secret = google_client(self.o)
        status, data = self._form("/token", {
            "client_id": cid, "client_secret": secret, "grant_type": "refresh_token",
            "refresh_token": self.opt("refresh_token")})
        if data.get("error") == "invalid_grant":
            raise OffsiteError("Google has ended this app's access. Press Connect to sign in again. "
                               "If this happens every week, the Google project is still in “Testing”: "
                               "publish it.")
        if status != 200 or not data.get("access_token"):
            raise OffsiteError(f"Google did not renew the sign-in ({data.get('error') or status}).")
        self._token = data["access_token"]
        return self._token

    def _fail(self, status, text):
        try:
            err = json.loads(text)["error"]
            reason = (err.get("errors") or [{}])[0].get("reason") or err.get("status") or ""
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            reason = ""
        said = {"storageQuotaExceeded": "The Google account is out of storage.",
                "accessNotConfigured": "The Google Drive API is not switched on in the Google project.",
                "notFound": "The file is no longer in Google Drive."}.get(reason)
        raise OffsiteError(said or f"Google Drive answered {reason or 'HTTP'} {status}.")

    def _raw(self, method, url, headers=None, body=b"", out=None, ok=(200, 201)):
        status, hdrs, text = http_call(
            method, url, {"Authorization": f"Bearer {self._access()}", **(headers or {})},
            body, out=out, tick=self.tick)
        if status not in ok:
            self._fail(status, text)
        return status, hdrs, text

    def _api(self, method, path, payload=None, ok=(200, 201)):
        body = json.dumps(payload).encode() if payload is not None else b""
        status, _h, text = self._raw(method, GOOGLE_API + path,
                                     {"Content-Type": "application/json"}, body, ok=ok)
        return status, json.loads(text) if text.strip().startswith("{") else {}

    def _folder(self):
        """This app's folder in the Drive, made the first time and again if it
        was deleted. The person can rename or move it freely."""
        fid = self.opt("folder_id")
        if fid:
            status, info = self._api("GET", f"/drive/v3/files/{fid}?fields=trashed", ok=(200, 404))
            if status == 200 and not info.get("trashed"):
                return fid
        from core.models import SiteConfig
        _s, info = self._api("POST", "/drive/v3/files?fields=id", {
            "name": f"Treasury backups – {SiteConfig.get().church_name}",
            "mimeType": "application/vnd.google-apps.folder"})
        self.learned["folder_id"] = self.o["folder_id"] = info["id"]
        return info["id"]

    def put(self, path, name):
        import os
        size = os.path.getsize(path)
        meta = json.dumps({"name": name, "parents": [self._folder()]}).encode()
        _s, headers, _t = self._raw(
            "POST", GOOGLE_API + "/upload/drive/v3/files?uploadType=resumable&fields=id",
            {"Content-Type": "application/json; charset=UTF-8",
             "X-Upload-Content-Length": str(size)}, meta)
        session = headers.get("Location")
        if not session:
            raise OffsiteError("Google Drive did not start the upload.")
        sent = 0
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(GOOGLE_CHUNK)
                status, _h, text = self._raw(
                    "PUT", session,
                    {"Content-Range": f"bytes {sent}-{sent + len(chunk) - 1}/{size}"},
                    chunk, ok=(200, 201, 308))
                sent += len(chunk)
                if status != 308:
                    return json.loads(text)["id"]
                if sent >= size:
                    raise OffsiteError("Google Drive did not finish the upload.")

    def size(self, remote_id):
        _s, info = self._api("GET", f"/drive/v3/files/{remote_id}?fields=size,trashed")
        return int(info["size"]) if info.get("size") else None

    def get(self, remote_id, out):
        self._raw("GET", f"{GOOGLE_API}/drive/v3/files/{remote_id}?alt=media", out=out)

    def delete(self, remote_id):
        self._api("DELETE", f"/drive/v3/files/{remote_id}", ok=(200, 204, 404))


DESTINATIONS = {d.kind: d for d in (GoogleDriveDestination, B2Destination, S3Destination,
                                    SFTPDestination, WebDAVDestination)}


def destination(cfg, tick=None):
    """The chosen destination, ready to use."""
    if cfg.unreadable:
        raise OffsiteError("The saved backup details cannot be read on this server, because its "
                           "encryption key has changed. Enter them again.")
    if cfg.kind not in DESTINATIONS:
        raise OffsiteError("Choose where the backups should go first.")
    return DESTINATIONS[cfg.kind](cfg.options(), tick)
