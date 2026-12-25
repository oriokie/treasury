"""A replacement item budget or an item pledge must not silently lose value."""
from decimal import Decimal
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.test import TestCase

from pledges.models import Pledge, PledgeCampaignItem
from pledges.services.items import replace_campaign_items
from pledges import test_campaign_items


class ItemWorkflowAuditTests(TestCase):
    setUp = test_campaign_items.ItemPledgeFlowTests.setUp
    def test_mixed_valid_invalid_import_preserves_active_budget(self):
        self.client.force_login(self.user)
        file = SimpleUploadedFile("items.csv", b"Item,Quantity,Unit Price\nRice,4,100\nOil,NaN,20\n")
        response = self.client.post(reverse("pledge_campaign_items", args=[self.camp.pk]),
                                    {"action": "import", "file": file}, follow=True)
        self.assertContains(response, "invalid quantity")
        self.assertEqual(list(self.camp.items.filter(active=True).values_list("name", flat=True)),
                         ["Sugar"])

    def test_failed_replacement_preserves_active_budget(self):
        with mock.patch.object(PledgeCampaignItem.objects, "create", side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                replace_campaign_items(self.camp, [{"name": "Rice", "quantity_needed": Decimal("4"),
                                                    "unit_price": Decimal("100")}])
        self.assertTrue(self.camp.items.filter(active=True, pk=self.sugar.pk).exists())

    def test_public_quantity_with_trailing_zero_is_not_shortened(self):
        response = self.client.post(f"/pledge/items/{self.camp.items_share_token}/", {
            "name": "Jane Pathfinder", "phone": "0712345678", "item": self.sugar.pk,
            "quantity": "10", "website": ""})
        self.assertEqual(response.status_code, 302)
        pledge = Pledge.objects.get(item=self.sugar)
        self.assertEqual(pledge.item_quantity, Decimal("10"))
        self.assertIn("10 kg Sugar", pledge.note)

    def test_public_subcent_quantity_cannot_create_rounded_stock_reservation(self):
        response = self.client.post(f"/pledge/items/{self.camp.items_share_token}/", {
            "name": "Jane Pathfinder", "phone": "0712345678", "item": self.sugar.pk,
            "quantity": "0.009", "website": ""})
        self.assertContains(response, "Please enter how many")
        self.assertFalse(Pledge.objects.filter(item=self.sugar).exists())
