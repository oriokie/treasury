"""The ledger's contributor cell must not depend on Caps Lock: any case is
accepted, shown in capitals, normalised when the cell is left, and the
suggestion list stays clickable (and keyboard-drivable)."""
from django.contrib.auth.models import Group, User
from django.test import TestCase

from core.roles import TREASURER


class LedgerCapsTests(TestCase):
    def setUp(self):
        u = User.objects.create_user("caps_tr", password="x")
        u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        self.client.force_login(u)
        r = self.client.get("/envelopes/ledger/")
        self.assertEqual(r.status_code, 200)
        self.body = r.content.decode()

    def test_name_cell_is_displayed_in_capitals_whatever_the_case_typed(self):
        self.assertIn(".xl-grid .cname{text-transform:uppercase}", self.body)
        self.assertIn('autocapitalize="characters"', self.body)

    def test_name_is_normalised_to_capitals_on_leave_and_on_save(self):
        self.assertIn("function normName", self.body)
        self.assertIn("const fixed = normName(nameI.value)", self.body)
        self.assertIn("normName(tr.querySelector(\".cname\").value)", self.body)

    def test_suggestions_pick_on_pointerdown_and_support_keyboard(self):
        self.assertIn('addEventListener("pointerdown"', self.body)
        self.assertIn('e.key === "ArrowDown"', self.body)
        self.assertIn("pickMember(", self.body)
