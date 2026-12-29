import csv
import datetime as dt
import io
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.roles import TREASURER
from giving.models import Transaction
from members.models import Member


class _Links(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.links = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            url = dict(attrs).get("href", "")
            if url.startswith("?"):
                self.links.append((url, parse_qs(urlsplit(url).query, keep_blank_values=True)))


class TransactionNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("ledger-browser")
        cls.user.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
        cls.today = dt.date.today()

    def setUp(self):
        self.client.force_login(self.user)

    def test_default_dates_follow_table_links_and_download(self):
        Transaction.objects.bulk_create([
            Transaction(date=self.today, amount=10, channel="CASH", reference=f"IN-{i}")
            for i in range(101)
        ])
        Transaction.objects.create(date=self.today.replace(day=1) - dt.timedelta(days=1),
                                   amount=12, channel="CASH", reference="PREVIOUS-MONTH")
        response = self.client.get(reverse("transaction_list"))
        self.assertEqual(response.context["sum_count"], 101)
        links = _Links(response).links
        for key, value in [("page", "2"), ("export", "csv"), ("export", "xlsx"),
                           ("status", "REVIEW"), ("sort", "oldest")]:
            href, query = next((url, q) for url, q in links if q.get(key) == [value])
            self.assertEqual(query["date_from"], [self.today.replace(day=1).isoformat()])
            self.assertEqual(query["date_to"], [self.today.isoformat()])
            if value == "csv":
                data = self.client.get(reverse("transaction_list") + href).content
                rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
                self.assertEqual(len(rows), 102)
                self.assertNotIn(b"PREVIOUS-MONTH", data)

    def test_unallocated_count_excludes_memos_and_stays_on_cash_route(self):
        Transaction.objects.create(date=self.today, amount=17, channel="CASH")
        Transaction.objects.create(date=self.today, amount=80, channel="BANK",
                                   manual_receipt=True, excluded_from_income=True)
        response = self.client.get(reverse("transaction_list"))
        self.assertEqual(response.context["unallocated_count"], 1)
        response = self.client.get(reverse("transaction_list"), {"department": "unallocated"})
        self.assertEqual(response.context["sum_count"], 1)
        self.assertEqual(response.context["sum_net"], 17)
        cash = self.client.get(reverse("cash_list"), {"sort": "oldest", "q": "17"})
        self.assertContains(cash, 'href="/cash/">Reset')
        self.assertNotContains(cash, 'href="/transactions/?status=REVIEW"')
        self.assertContains(cash, 'name="sort" value="oldest"')

    def test_search_finds_the_displayed_name_or_phone(self):
        member = Member.objects.create(name="Choir Member", phone="254700222333")
        gift = Transaction.objects.create(date=self.today, member=member, amount=35,
                                          payer_phone="254700111999", channel="BANK")
        for query in ["choir", "254700111999"]:
            result = self.client.get(reverse("transaction_list"), {"q": query})
            self.assertEqual(list(result.context["transactions"]), [gift])
