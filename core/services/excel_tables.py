"""Every table the app keeps, one Excel sheet each, for the data export.

The data export used to be a hand-picked list of sheets. Each feature added
since — budgets, loans, vendors, the ledger, statement lines, recurring
expenses, fund requests, count sessions and so on — had to remember to add its
own sheet, and most never did. So the "export all data" download quietly held
less of the church's records with every release.

This writes a sheet for every model Django knows about, driven by the models
themselves, so a feature added tomorrow is in tomorrow's export without anybody
touching this file. The curated report sheets (fund balances, cash book,
envelope schedules...) stay as they are; these follow them as the complete
record.

What is left out, deliberately:
  * framework plumbing (sessions, content types, permissions, admin log,
    login-attempt logs) and the simple-history audit tables;
  * secrets — passwords, API keys, tokens, PINs, 2FA secrets, one-time codes.
    An Excel file is not encrypted and is easily forwarded; none of these
    belong in it, and none of them are church records.
"""
import datetime as _dt
import json
import re
from decimal import Decimal

from django.apps import apps
from django.db import models
from django.utils import timezone

# Whole apps that hold no church records.
# tenants: the platform's list of churches, kept in the control database and
# never part of one church's data
from tenants.router import PLATFORM_APPS

EXCLUDED_APPS = {"admin", "contenttypes", "sessions", "axes"} | PLATFORM_APPS

# Single models that are plumbing or hold nothing but secrets.
EXCLUDED_MODELS = {
    "auth.permission",
    "accounts.twofactor",
    "accounts.passwordresetcode",
    "core.telegramsession",
    "core.formsubmission",
    "core.workerheartbeat",
    "core.backgroundjob",
    "core.offsitebackup",
    "core.offsiterun",
    "benevolent.portalclaimcode",
}

# Field names that hold a credential. Not every PIN is one: a vendor's
# `tax_pin` is a KRA tax identifier and belongs in the export.
# Field names that hold a credential. Matched against the field's name, so a
# new `foo_api_key` or `bar_token` setting is kept out without a code change.
SECRET_FIELD = re.compile(
    r"(^password$|_password$|secret|(^|_)token$|api_key|passkey|consumer_key"
    r"|_hash$|^pin$|telegram_pin|recovery_codes|^otp_)",
    re.I,
)

# Related tables bigger than this are shown by id rather than by name, so one
# foreign key to a huge table cannot make the export load all of it.
_LABEL_LIMIT = 50000

# openpyxl refuses control characters that can sneak in from SMS text,
# statement narrations and pasted names.
_ILLEGAL = re.compile(r"[\000-\010\013\014\016-\037]")


def exported_models():
    """The models that get a sheet, in a stable order (app, then model)."""
    out = []
    for model in apps.get_models():
        meta = model._meta
        if meta.app_label in EXCLUDED_APPS or meta.label_lower in EXCLUDED_MODELS:
            continue
        if meta.proxy or not meta.managed:
            continue
        if model.__name__.startswith("Historical"):
            continue
        out.append(model)
    out.sort(key=lambda m: (m._meta.app_label, m._meta.model_name))
    return out


def exported_fields(model):
    """Concrete fields, then many-to-many, minus any credential."""
    fields = [f for f in model._meta.concrete_fields
              if not SECRET_FIELD.search(f.name)
              and not isinstance(f, models.BinaryField)]
    m2m = [f for f in model._meta.many_to_many
           if not SECRET_FIELD.search(f.name)]
    return fields, m2m


def clean(value):
    """A cell value openpyxl will accept and Excel will show sensibly."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, _dt.datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.replace(tzinfo=None)
    if isinstance(value, (_dt.date, _dt.time, int, float)):
        return value
    if isinstance(value, _dt.timedelta):
        return str(value)
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, default=str, ensure_ascii=False)
    value = _ILLEGAL.sub("", str(value))
    # Excel's own cell limit; longer text would corrupt the file.
    return value[:32000]


class _Labels:
    """pk -> display name for related tables, built once per table."""

    def __init__(self):
        self._cache = {}

    def get(self, model, pk):
        if pk is None:
            return None
        key = model._meta.label_lower
        if key not in self._cache:
            self._cache[key] = self._build(model)
        labels = self._cache[key]
        if labels is None:
            return pk
        return labels.get(pk, pk)

    @staticmethod
    def _build(model):
        try:
            manager = model._base_manager
            if manager.count() > _LABEL_LIMIT:
                return None
            return {o.pk: clean(str(o)) for o in manager.all().iterator()}
        except Exception:  # noqa: BLE001 — a bad __str__ must not sink the export
            return None


def _header(field):
    name = str(getattr(field, "verbose_name", "") or field.name)
    return name[:1].upper() + name[1:]


def table_rows(model, labels):
    """(header, money_columns, row iterator) for one model."""
    fields, m2m = exported_fields(model)
    header = [_header(f) for f in fields] + [_header(f) for f in m2m]
    money = tuple(i for i, f in enumerate(fields, 1)
                  if isinstance(f, models.DecimalField))

    def rows():
        qs = model._base_manager.all().order_by("pk")
        if m2m:
            qs = qs.prefetch_related(*[f.name for f in m2m])
        for obj in qs.iterator(chunk_size=2000):
            row = []
            for f in fields:
                if f.is_relation:
                    pk = getattr(obj, f.attname)
                    row.append(clean(labels.get(f.related_model, pk)))
                elif f.choices:
                    raw = getattr(obj, f.attname)
                    shown = dict(f.flatchoices).get(raw, raw)
                    row.append(clean(shown))
                elif isinstance(f, models.FileField):
                    file = getattr(obj, f.attname)
                    row.append(clean(file.name if file else None))
                else:
                    row.append(clean(getattr(obj, f.attname)))
            for f in m2m:
                row.append(clean(", ".join(str(o) for o in getattr(obj, f.name).all())))
            yield row

    return header, money, rows()


def describe(model):
    meta = model._meta
    app = apps.get_app_config(meta.app_label).verbose_name
    return app, str(meta.verbose_name_plural).capitalize()
