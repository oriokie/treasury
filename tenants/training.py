"""Training databases (SaaS plan, phase 3).

A training church is a normal church entry marked ``is_training`` and linked
to the real church it copies (``parent``). Resetting it copies the parent's
live database into it and then scrambles it, so staff can practise on
realistic figures without real names, phone numbers or ID numbers, and with
every stored password and key removed. Nothing is ever sent from a training
database (see core.services.sms, whatsapp, telegram_bot and tenants.apps).

Uploaded files (receipts, statements, case papers) are not copied: they hold
real names that cannot be scrambled.
"""
import hashlib
import logging
import os
import re
import subprocess
import tempfile

from django.db import connection, transaction

from tenants import context

logger = logging.getLogger(__name__)

FIRST = ["Achieng", "Baraka", "Chebet", "Daudi", "Esther", "Faith", "Gideon",
         "Halima", "Imani", "Jabari", "Kamau", "Lydia", "Moraa", "Njeri",
         "Otieno", "Pendo", "Rehema", "Samuel", "Tumaini", "Wanjiru", "Zawadi",
         "Kibet", "Nafula", "Mwangi", "Akinyi", "Juma", "Atieno", "Kiprono"]
LAST = ["Ochieng", "Wafula", "Kariuki", "Mutua", "Njoroge", "Odhiambo",
        "Kiptoo", "Wambui", "Omondi", "Kilonzo", "Muthoni", "Barasa", "Nyaga",
        "Chege", "Owino", "Korir", "Maina", "Atieno", "Mwende", "Rotich"]

# (app_label.Model, field) -> kind. Every field that holds a person's name,
# phone, email, ID or bank number, date of birth or address.
PII = {
    "members.Member": {"name": "name", "phone": "phone", "email": "email"},
    "members.MemberAlias": {"name": "name"},
    "members.MemberMergeLog": {"absorb_name": "name", "absorb_phone": "phone"},
    "members.Household": {"name": "household"},
    "giving.Transaction": {"payer_name": "name", "payer_phone": "phone"},
    "giving.CampaignMember": {"name": "name", "phone": "phone"},
    "giving.ContributionAttempt": {"giver_name": "name", "phone": "phone"},
    "statements.StatementLine": {"payer_name": "name", "payer_phone": "phone"},
    "statements.BankAccount": {"account_number": "account"},
    "cashbook.StaffAdvance": {"staff_name": "name"},
    "cashbook.Expense": {"claimant": "name"},
    "cashbook.Claimant": {"name": "name", "phone": "phone"},
    "cashbook.ClaimantAlias": {"name": "name"},
    "cashbook.FundRequest": {"phone": "phone"},
    "departments.DevelopmentGroup": {"leader_name": "name", "leader_email": "email"},
    "departments.FundLeader": {"name": "name", "phone": "phone", "email": "email"},
    "vendors.Vendor": {"tax_pin": "id", "phone": "phone", "email": "email"},
    "vendors.VendorContact": {"name": "name", "phone": "phone", "email": "email"},
    "vendors.VendorBankAccount": {"account_name": "name", "account_number": "account"},
    "envelopes.Envelope": {"contributor_name": "name"},
    "envelopes.CountWitness": {"name": "name"},
    "envelopes.EnvelopeBatchRow": {"contributor_name": "name", "phone": "phone"},
    "assets.Acquisition": {"donor_name": "name"},
    "assets.AssetAssignment": {"holder_name": "name"},
    "pledges.PledgeMatchAlias": {"phone": "phone"},
    "loans.Lender": {"name": "name", "phone": "phone", "email": "email",
                     "national_id": "id", "address": "address"},
    "benevolent.SchemeMembership": {"email": "email", "date_of_birth": "dob",
                                    "household_name": "household"},
    "benevolent.SchemeDependant": {"name": "name", "phone": "phone",
                                   "date_of_birth": "dob"},
    "benevolent.BenevolentContribution": {"payer_name": "name"},
    "benevolent.BenevolentCase": {"beneficiary_name": "name"},
    "benevolent.BenevolentPayout": {"payee_name": "name"},
    "benevolent.SchemeNominee": {"name": "name", "phone": "phone", "national_id": "id"},
    "benevolent.BenevolentApplication": {"full_name": "name", "phone": "phone",
                                         "email": "email", "date_of_birth": "dob",
                                         "national_id": "id"},
    "benevolent.ApplicationDependant": {"full_name": "name", "phone": "phone",
                                        "date_of_birth": "dob"},
    "benevolent.MemberAccount": {"contact_phone": "phone", "contact_email": "email"},
    "benevolent.PortalRequest": {"deceased_name": "name"},
    "accounts.UserProfile": {"phone": "phone"},
}

# Free text where a payer's phone, ID or account number can appear.
FREE_TEXT = {
    "giving.Transaction", "statements.StatementLine", "giving.ContributionAttempt",
    "envelopes.EnvelopeBatchRow", "benevolent.BenevolentContribution",
}
FREE_TEXT_FIELDS = ("narration", "description", "details", "raw", "raw_text",
                    "reference_text", "notes", "memo", "particulars")
_DIGITS = re.compile(r"\d{6,}")

# Rows that are messages, codes, sessions or logs: dropped, never scrambled.
DROP = ["core.SmsLog", "core.TelegramSession", "core.TelegramProfile",
        "core.Notification", "benevolent.BenevolentNotification",
        "accounts.TwoFactor", "benevolent.PortalClaimCode",
        "sessions.Session", "axes.AccessAttempt", "axes.AccessLog",
        "axes.AccessFailureLog"]


def _h(*parts):
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest(), 16)


def fake(kind, label, pk, field="", original=None):
    """A stable made-up value for one field of one row."""
    import datetime as dt
    n = _h(label, pk, field)
    first, last = FIRST[n % len(FIRST)], LAST[(n // 97) % len(LAST)]
    if kind == "name":
        return f"{first} {last}"
    if kind == "household":
        return f"{last} household"
    if kind == "phone":
        return "2547" + f"{n % 10**8:08d}"
    if kind == "email":
        return f"{first}.{last}.{pk}@example.org".lower()
    if kind == "id":
        return f"T{n % 10**7:07d}"
    if kind == "account":
        return f"000{n % 10**9:09d}"
    if kind == "address":
        return f"P.O. Box {n % 9000 + 100}, Nairobi"
    if kind == "dob":
        if not original:
            return original
        return dt.date(original.year, 1 + n % 12, 1 + n % 28)
    raise ValueError(kind)


def _name_key(value):
    from members.models import name_key
    return name_key(value)


def scramble():
    """Scramble the active church's database in place. Refuses to run on
    anything but a training church, whatever the caller thinks it is doing."""
    from django.apps import apps
    if not context.is_training():
        raise RuntimeError("Scrambling runs only on a training church.")
    counts = {}
    renamed = {}          # real name (upper case) -> the made-up one
    with transaction.atomic():
        for label in DROP:
            try:
                model = apps.get_model(label)
            except LookupError:
                continue
            counts[label] = model._base_manager.all().delete()[0]
        # audit history keeps old copies of every name: training needs none
        for model in apps.get_models():
            if model.__name__.startswith("Historical"):
                model._base_manager.all().delete()
            elif "offsite" in model.__name__.lower() and model._meta.app_label == "core":
                model._base_manager.all().delete()
        for label, fields in PII.items():
            try:
                model = apps.get_model(label)
            except LookupError:
                continue
            names = [f.name for f in model._meta.concrete_fields]
            fields = {f: k for f, k in fields.items() if f in names}
            has_key = "name_key" in names and "name" in fields
            text_fields = [f for f in FREE_TEXT_FIELDS if label in FREE_TEXT and f in names]
            if not fields:
                continue
            n = 0
            for row in model._base_manager.all().iterator():
                changes = {}
                for field, kind in fields.items():
                    old = getattr(row, field)
                    if old in (None, ""):
                        continue
                    changes[field] = fake(kind, label, row.pk, field, old)
                    if isinstance(old, str) and old.isupper() and kind in ("name", "household"):
                        changes[field] = changes[field].upper()   # the app's own casing
                    if kind in ("name", "household") and isinstance(old, str) \
                            and len(old.strip()) >= 4:
                        renamed.setdefault(old.strip().upper(), changes[field])
                    if kind == "name" and label.endswith("Alias"):
                        # alias name keys are unique: keep each one apart
                        changes[field] = f"{changes[field]} {row.pk}"
                for tf in text_fields:
                    text = getattr(row, tf) or ""
                    for field, kind in fields.items():
                        old = getattr(row, field)
                        if kind == "name" and old and old in text:
                            text = text.replace(old, changes.get(field, ""))
                    changes[tf] = _DIGITS.sub(lambda m: "X" * len(m.group(0)), text)
                if has_key and "name" in changes:
                    changes["name_key"] = _name_key(changes["name"])
                if changes:
                    model._base_manager.filter(pk=row.pk).update(**changes)
                    n += 1
            counts[label] = n
        counts["portal member logins"] = _scramble_member_logins(renamed)
        counts["names elsewhere"] = _replace_everywhere(renamed)
        _clear_settings()
        _stop_queued_work()
    return counts


def _scramble_member_logins(renamed):
    """Self-service portal logins belong to members: their names, emails and
    usernames (often a phone number) are made up too. Office staff keep their
    own logins, so they can sign in to practise."""
    from django.contrib.auth.models import User
    from core import roles
    n = 0
    for u in User.objects.filter(groups__name=roles.MEMBER, is_staff=False,
                                 is_superuser=False).distinct():
        real = f"{u.first_name} {u.last_name}".strip()
        new = fake("name", "auth.User", u.pk)
        first, _, last = new.partition(" ")
        if len(real) >= 4:
            renamed.setdefault(real.upper(), new)
        User.objects.filter(pk=u.pk).update(
            first_name=first, last_name=last, username=f"member-{u.pk}",
            email=fake("email", "auth.User", u.pk))
        n += 1
    return n


_PHONE = re.compile(r"(?<!\d)(?:\+?254|0)[17]\d{8}(?!\d)")


def _replace_everywhere(renamed):
    """A real name also turns up copied into other text: journal memos, raw
    bank narrations, case and membership summaries, an expense's claimant.
    Every text column of every table gets each real name replaced by the
    same made-up one, and every phone number masked."""
    import json
    from django.apps import apps
    from django.db import models as m
    names = sorted((n for n in renamed if n), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(n) for n in names), re.I) if names else None

    def fix(text):
        if not text:
            return text
        new = text
        if pattern is not None:
            def swap(match):
                fake_name = renamed[match.group(0).upper()]
                return fake_name.upper() if match.group(0).isupper() else fake_name
            new = pattern.sub(swap, new)
        return _PHONE.sub(lambda mm: mm.group(0)[:-6] + "XXXXXX", new)

    changed = 0
    skip_apps = {"tenants", "contenttypes", "auth", "sessions", "admin", "axes"}
    for model in apps.get_models():
        meta = model._meta
        if meta.proxy or not meta.managed or meta.app_label in skip_apps \
                or model.__name__.startswith("Historical"):
            continue
        text = [f for f in meta.concrete_fields
                if isinstance(f, (m.CharField, m.TextField)) and not f.choices
                and not isinstance(f, (m.SlugField, m.URLField))
                and not f.primary_key and not f.unique]
        jsons = [f for f in meta.concrete_fields if isinstance(f, m.JSONField)]
        if not text and not jsons:
            continue
        cols = [f.attname for f in text + jsons]
        for row in model._base_manager.values("pk", *cols).iterator():
            upd = {}
            for f in text:
                v = row[f.attname]
                if isinstance(v, str) and v:
                    nv = fix(v)
                    if nv != v:
                        upd[f.attname] = nv[:f.max_length] if f.max_length else nv
            for f in jsons:
                v = row[f.attname]
                if v in (None, "", [], {}):
                    continue
                raw = json.dumps(v, ensure_ascii=False)
                nraw = fix(raw)
                if nraw != raw:
                    try:
                        upd[f.attname] = json.loads(nraw)
                    except ValueError:
                        pass
            if upd:
                model._base_manager.filter(pk=row["pk"]).update(**upd)
                changed += 1
    return changed


def _clear_settings():
    """Every stored password, key and token goes; channels and two-factor go
    off. The church name says it is a training copy."""
    from core.fields import EncryptedCharField
    from core.models import SiteConfig
    cfg = SiteConfig.get()
    for f in SiteConfig._meta.concrete_fields:
        if isinstance(f, EncryptedCharField):
            setattr(cfg, f.attname, "")
    for name in ("sms_enabled", "whatsapp_enabled", "telegram_enabled",
                 "telegram_run_in_app", "offsite_backup_enabled",
                 "require_2fa_for_treasurers"):
        if hasattr(cfg, name):
            setattr(cfg, name, False)
    for name in ("email_host", "email_host_user", "email_from", "backup_email",
                 "error_alert_phone", "queue_inquiry_phone", "bank_feed_username",
                 "telegram_pin", "offsite_backup_url", "offsite_backup_user"):
        if hasattr(cfg, name):
            setattr(cfg, name, "")
    if cfg.church_name and not cfg.church_name.startswith("TRAINING"):
        cfg.church_name = f"TRAINING: {cfg.church_name}"[:120]
    cfg.save()


def _stop_queued_work():
    """Jobs copied while queued (an SMS campaign half sent) must not run."""
    from django.apps import apps
    try:
        Job = apps.get_model("core", "BackgroundJob")
    except LookupError:
        return
    Job._base_manager.filter(status__in=[Job.Status.QUEUED, Job.Status.RUNNING]) \
        .update(status=Job.Status.CANCELLED)


def _load_into_current(dump_name, data):
    """Load a database snapshot or dump over the active (training) database."""
    from core.services import backup as b
    db = connection.settings_dict
    engine = db["ENGINE"]
    suffix = ".sqlite3" if engine.endswith("sqlite3") else ".sql"
    fd, tmp = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if engine.endswith("sqlite3"):
            import shutil
            connection.close()
            shutil.copyfile(tmp, os.fspath(db["NAME"]))
            return
        if engine.endswith("mysql"):
            defaults = b._write_mysql_defaults_file(db)
            try:
                with open(tmp, "rb") as src:
                    proc = subprocess.run(
                        [b._mysql_tool("mariadb", "mysql"),
                         f"--defaults-extra-file={defaults}", db["NAME"]],
                        stdin=src, timeout=1200, capture_output=True)
            finally:
                os.unlink(defaults)
            if proc.returncode != 0:
                raise RuntimeError("Loading the copy failed: "
                                   + proc.stderr.decode(errors="replace")[:300])
            connection.close()
            return
        raise RuntimeError(f"Training reset does not support {engine}.")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def reset(training_church):
    """Copy the real church's live data into its training copy, then scramble
    it. Returns the scramble counts."""
    from core.services.backup import database_backup_bytes
    if not training_church.is_training or not training_church.parent_id:
        raise RuntimeError(f"{training_church.code} is not a training church.")
    parent = training_church.parent
    if parent.db_name == training_church.db_name and \
            (parent.db_host or "") == (training_church.db_host or ""):
        raise RuntimeError("A training church cannot share its parent's database.")
    with context.use(parent):
        name, data = database_backup_bytes()
    with context.use(training_church):
        _load_into_current(name, data)
        counts = scramble()
    logger.info("Training church %s reset from %s", training_church.code, parent.code)
    return counts
