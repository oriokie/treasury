"""v1.91 board report batch: month filter fix, camp Type column removed,
statement of changes in net assets, exports, fonts."""
import io
from decimal import Decimal
from django.test import TestCase, Client
from django.contrib.auth.models import User, Group
from openpyxl import load_workbook
from ledger.services.posting import ensure_chart


def _tr():
    u = User.objects.create_user("tr_b191", password="x", is_superuser=True)
    u.groups.add(Group.objects.get_or_create(name="Treasurer")[0])
    return u


class BoardBatchTests(TestCase):
    def setUp(self):
        ensure_chart()
        self.tr = _tr()
        self.c = Client(); self.c.force_login(self.tr)

    def test_dashboard_card_font_uses_variable(self):
        css = open("static/css/app.css").read()
        # card header + report-card titles use the display-font variable, not a
        # hardcoded family, so the font preference applies to them
        self.assertIn('var(--font-display,"Fraunces",serif)', css)
        # no bare hardcoded Fraunces on the card header line
        import re
        bad = re.findall(r'font-family:"Fraunces",serif\}', css)
        self.assertEqual(bad, [])
