"""The plan's proposed plans and timings, and a licence for every church that
already exists (KWS): every module, no end date, so nothing changes for it.

Prices are not decided yet, so they start at 0 and are edited with
``manage.py licence plan``."""
from django.db import migrations

# The Member portal needs Benevolent (its logins are scheme members), so it
# comes with Complete, next to Benevolent.
STARTER = ["messaging"]
STANDARD = STARTER + ["budget", "leaders", "pledges", "payables"]
COMPLETE = STANDARD + ["loans", "assets", "benevolent", "portal", "designer",
                       "assistant"]

PLANS = [
    ("starter", "Starter", STARTER, False, 1),
    ("standard", "Standard", STANDARD, True, 2),
    ("complete", "Complete", COMPLETE, True, 3),
]


def seed(apps, schema_editor):
    if schema_editor.connection.alias != "control":
        return
    db = schema_editor.connection.alias
    Settings = apps.get_model("tenants", "LicenceSettings")
    Plan = apps.get_model("tenants", "Plan")
    Church = apps.get_model("tenants", "Church")
    Licence = apps.get_model("tenants", "Licence")
    Change = apps.get_model("tenants", "LicenceChange")
    Settings.objects.using(db).get_or_create(pk=1)
    plans = {}
    for code, name, mods, training, order in PLANS:
        plans[code], _ = Plan.objects.using(db).get_or_create(
            code=code, defaults={"name": name, "modules": mods,
                                 "includes_training": training, "sort_order": order})
    for church in Church.objects.using(db).filter(licence__isnull=True):
        lic = Licence.objects.using(db).create(
            church=church, plan=plans["complete"], modules=COMPLETE,
            term="open", includes_training=True)
        Change.objects.using(db).create(
            licence=lic, by="migration", action="created",
            reason="Existing church: every module, no end date.",
            after={"plan": "complete", "modules": sorted(COMPLETE), "term": "open"})


class Migration(migrations.Migration):
    dependencies = [("tenants", "0002_licensing")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
