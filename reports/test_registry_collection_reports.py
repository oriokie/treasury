"""Registry versions of the Collections Summary and the Envelope Offering
Summary: they render, export, read their figures from registered metrics, and
agree with the legacy pages' services for the same dates."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import RequestFactory, TestCase
from django.urls import reverse

from cashbook.models import Expense
from core.metrics import metrics
from core.reporting import registry
from core.roles import TREASURER
from departments.models import Department
from envelopes.models import Envelope
from giving.models import Transaction
from reports.services import envelope_reports, monthly


def _treasurer(name="rcr_tr"):
    u = User.objects.create_user(name, password="x")
    u.groups.add(Group.objects.get_or_create(name=TREASURER)[0])
    return u


class _Data(TestCase):
    def setUp(self):
        self.u = _treasurer()
        self.client.force_login(self.u)
        self.tithe = Department.objects.create(name="Tithe", fund_type="TRUST")
        self.lcb = Department.objects.create(name="Local Church Budget",
                                             fund_type="LOCAL")
        # credits for the collections summary
        for d, dept, amt in [(dt.date(2026, 3, 7), self.tithe, "1000"),
                             (dt.date(2026, 3, 14), self.lcb, "400"),
                             (dt.date(2026, 4, 4), self.tithe, "700")]:
            Transaction.objects.create(
                date=d, amount=Decimal(amt), direction="CREDIT", confirmed=True,
                channel="CASH", allocation_status="MANUAL", department=dept)
        Expense.objects.create(date=dt.date(2026, 3, 20), department=self.lcb,
                               description="Hall", amount=Decimal("250"),
                               category="OTHER", status=Expense.Status.PAID,
                               recorded_by=self.u)
        # envelopes for the offering summary — Sabbaths in Nov/Dec 2026
        self._env(dt.date(2026, 11, 14), "A", tithe=100)
        self._env(dt.date(2026, 11, 28), "B", tithe=200, lcb=50)
        self._env(dt.date(2026, 12, 5), "C", tithe=300)

    def _env(self, date, receipt, tithe=0, lcb=0):
        e = Envelope.objects.create(
            date=date, receipt_no=receipt, contributor_name="Giver",
            channel="CASH", total=Decimal(tithe + lcb), recorded_by=self.u)
        if tithe:
            e.lines.create(department=self.tithe, amount=Decimal(tithe))
        if lcb:
            e.lines.create(department=self.lcb, amount=Decimal(lcb))
        return e

    def _render(self, key, **query):
        req = RequestFactory().get("/", query)
        req.user = self.u
        return registry.get(key).render(req)


class RegistrationTests(TestCase):
    def test_both_reports_are_registered(self):
        self.assertIsNotNone(registry.get("collections_summary_v2"))
        self.assertIsNotNone(registry.get("envelope_summary_v2"))

    def test_envelope_metric_is_registered_and_documented(self):
        self.assertTrue(metrics.has("envelope_offering_summary"))
        self.assertEqual(
            [p for p in metrics.validate_authoritative()
             if p[0] == "envelope_offering_summary"], [])

    def test_legacy_pages_still_exist(self):
        reverse("report_collections_summary")
        reverse("report_envelope_summary")


class CollectionsSummaryRegistryTests(_Data):
    def test_figures_match_the_legacy_service(self):
        rendered = self._render("collections_summary_v2",
                                start="2026-01-01", end="2026-12-31")
        sec = rendered.sections[0]
        legacy = monthly.collections_summary(2026)
        self.assertEqual([r.cells["collections"] for r in sec.rows],
                         [r["collections"] for r in legacy["rows"]])
        self.assertEqual(sec.total.cells["collections"], legacy["tot_collections"])
        self.assertEqual(sec.total.cells["trust"], legacy["tot_trust"])
        self.assertEqual(sec.total.cells["expenditure"], legacy["tot_expenditure"])
        self.assertEqual(sec.total.cells["net"], legacy["tot_net"])
        self.assertEqual(sec.total.cells["collections"], Decimal("2100"))
        self.assertEqual(sec.total.cells["expenditure"], Decimal("250"))

    def test_reads_through_the_registry(self):
        rendered = self._render("collections_summary_v2",
                                start="2026-03-01", end="2026-04-30")
        self.assertIn("collections_summary_monthly",
                      rendered.context.metrics_used())

    def test_month_drills_down_to_collections_detail(self):
        rendered = self._render("collections_summary_v2",
                                start="2026-03-01", end="2026-03-31")
        row = rendered.sections[0].rows[0]
        # straight to the registry report, not through the retired page
        self.assertIn(reverse("engine_report", args=["collections_detail_v2"]),
                      row.url)
        self.assertIn("start=2026-03-01", row.url)
        self.assertIn("end=2026-03-31", row.url)

    def test_defaults_to_year_to_date(self):
        rendered = self._render("collections_summary_v2")
        today = dt.date.today()
        self.assertEqual(rendered.context.start, dt.date(today.year, 1, 1))
        self.assertEqual(rendered.context.end, today)

    def test_page_and_exports(self):
        url = reverse("engine_report", args=["collections_summary_v2"])
        r = self.client.get(url, {"start": "2026-01-01", "end": "2026-12-31"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Collections by month")
        for fmt in ("csv", "xlsx"):
            r = self.client.get(url, {"start": "2026-01-01",
                                      "end": "2026-12-31", "export": fmt})
            self.assertEqual(r.status_code, 200, fmt)


class EnvelopeSummaryRegistryTests(_Data):
    def test_whole_month_matches_the_legacy_monthly_summary(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        legacy = envelope_reports.monthly_summary(2026, 11)
        trust, local, totals = rendered.sections[:3]
        # same Sabbath columns as the legacy page (fund + Saturdays + total)
        self.assertEqual(len(trust.columns), len(legacy["saturdays"]) + 2)
        self.assertEqual(trust.total.cells["total"], legacy["trust_total"])
        self.assertEqual(local.total.cells["total"], legacy["local_total"])
        self.assertEqual(trust.total.cells["total"], Decimal("300"))
        self.assertEqual(local.total.cells["total"], Decimal("50"))
        self.assertEqual(totals.rows[-1].cells["value"], Decimal("350"))

    def test_custom_range_matches_the_legacy_period_summary(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-12", end="2026-12-12")
        legacy = envelope_reports.period_summary(dt.date(2026, 11, 12),
                                                 dt.date(2026, 12, 12))
        trust = rendered.sections[0]
        self.assertEqual(len(trust.columns), len(legacy["saturdays"]) + 2)
        self.assertEqual(trust.total.cells["total"], legacy["trust_total"])
        self.assertEqual(trust.total.cells["total"], Decimal("600"))

    def test_reads_through_the_registry(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        self.assertIn("envelope_offering_summary",
                      rendered.context.metrics_used())

    def test_fund_drills_down_to_its_ledger(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        row = rendered.sections[0].rows[0]
        self.assertTrue(row.url.startswith(
            reverse("engine_report", args=["fund_ledger_v2"]) + "?"))
        self.assertIn(f"fund={self.tithe.id}", row.url)
        # November 2026's Sabbaths are 7–28 Nov: the ledger opens on the week
        # up to the first one through the last one
        self.assertIn("start=2026-11-01", row.url)
        self.assertIn("end=2026-11-28", row.url)

    def test_defaults_to_this_whole_month(self):
        rendered = self._render("envelope_summary_v2")
        today = dt.date.today()
        self.assertEqual(rendered.context.start, today.replace(day=1))
        self.assertEqual(rendered.context.end.month, today.month)
        self.assertEqual((rendered.context.end + dt.timedelta(days=1)).day, 1)

    def test_page_and_exports(self):
        url = reverse("engine_report", args=["envelope_summary_v2"])
        r = self.client.get(url, {"start": "2026-11-01", "end": "2026-11-30"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Trust funds")
        self.assertContains(r, "Local funds")
        for fmt in ("csv", "xlsx"):
            r = self.client.get(url, {"start": "2026-11-01",
                                      "end": "2026-11-30", "export": fmt})
            self.assertEqual(r.status_code, 200, fmt)


class PermissionTests(TestCase):
    def test_user_without_report_access_is_refused(self):
        u = User.objects.create_user("rcr_plain", password="x")
        self.client.force_login(u)
        for key in ("collections_summary_v2", "envelope_summary_v2"):
            r = self.client.get(reverse("engine_report", args=[key]))
            self.assertIn(r.status_code, (302, 403), key)


class EnvelopePendingAndSignedExcelTests(_Data):
    """The legacy page's pending-remittance picker and signed Excel layout,
    on the registry version."""
    url = staticmethod(lambda: reverse("engine_report", args=["envelope_summary_v2"]))

    def setUp(self):
        super().setUp()
        from cashbook.models import RemittanceDeadline
        self.pending = RemittanceDeadline.objects.create(
            year=2026, period_month=11, deadline=dt.date(2026, 12, 15),
            label="November remittance", remitted=False)
        RemittanceDeadline.objects.create(
            year=2026, period_month=10, deadline=dt.date(2026, 11, 15),
            remitted=True)

    def test_picker_lists_only_unremitted_periods(self):
        r = self.client.get(self.url())
        self.assertContains(r, 'name="pending"')
        self.assertContains(r, f'value="{self.pending.id}"')
        self.assertContains(r, "due 15 Dec 2026")
        self.assertNotContains(r, "October 2026")

    def test_picking_a_pending_period_shows_its_remittance_window(self):
        # October's remittance (due Sun 15 Nov) reported on Sabbath 14 Nov;
        # November's (due Tue 15 Dec) reports on Sabbath 12 Dec. November's
        # window is therefore 15 Nov – 12 Dec, not the calendar month.
        rendered = self._render("envelope_summary_v2", pending=str(self.pending.id))
        self.assertEqual(rendered.context.start, dt.date(2026, 11, 15))
        self.assertEqual(rendered.context.end, dt.date(2026, 12, 12))
        # 28 Nov (200) and 5 Dec (300); 14 Nov's 100 went with October
        self.assertEqual(rendered.sections[0].total.cells["total"], Decimal("500"))

    def test_picker_shows_each_window(self):
        r = self.client.get(self.url())
        self.assertContains(r, "15 Nov – 12 Dec 2026")

    def test_dates_typed_by_hand_win_over_the_picker(self):
        rendered = self._render("envelope_summary_v2", pending=str(self.pending.id),
                                start="2026-11-12", end="2026-12-12")
        self.assertEqual(rendered.context.start, dt.date(2026, 11, 12))
        self.assertEqual(rendered.context.end, dt.date(2026, 12, 12))

    def test_a_remitted_period_is_ignored(self):
        from cashbook.models import RemittanceDeadline
        done = RemittanceDeadline.objects.get(remitted=True)
        rendered = self._render("envelope_summary_v2", pending=str(done.id))
        today = dt.date.today()
        self.assertEqual(rendered.context.start.month, today.month)

    def _sheet(self, **query):
        import io
        import openpyxl
        r = self.client.get(self.url(), {**query, "export": "xlsx"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r["Content-Type"])
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        return [[c for c in row if c is not None]
                for row in ws.iter_rows(values_only=True)]

    def test_excel_has_heading_funds_and_signing_block(self):
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.church_name = "Kahawa SDA"
        cfg.field_name = "Central Kenya"
        cfg.sig_treasurer = "Jane Treasurer"
        cfg.save()
        rows = self._sheet(pending=str(self.pending.id))
        flat = [str(v) for row in rows for v in row]
        self.assertEqual(rows[0], ["Kahawa SDA"])
        self.assertIn("Collection / Offering Summary", flat)
        self.assertIn("Central Kenya · November remittance", flat)
        self.assertIn("Tithe", flat)
        self.assertIn("Head Treasurer", flat)
        self.assertIn("Pastor", flat)
        self.assertIn("First Church Elder", flat)
        self.assertIn("Jane Treasurer", flat)

    def test_excel_matches_the_legacy_download(self):
        import io
        import openpyxl
        q = {"start": "2026-11-12", "end": "2026-12-12", "export": "xlsx"}
        new = self.client.get(self.url(), q)
        # a scripted download from the retired URL still gets the same file
        old = self.client.get(reverse("report_envelope_summary"), q, follow=True)

        def cells(resp):
            ws = openpyxl.load_workbook(io.BytesIO(resp.content)).active
            return list(ws.iter_rows(values_only=True))
        self.assertEqual(cells(new), cells(old))

    def test_csv_still_uses_the_shared_renderer(self):
        r = self.client.get(self.url(), {"start": "2026-11-01",
                                         "end": "2026-11-30", "export": "csv"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("csv", r["Content-Type"])

    def test_a_mangled_pending_id_is_ignored_on_both_pages(self):
        for url in (self.url(), reverse("report_envelope_summary")):
            self.assertEqual(self.client.get(url, {"pending": "x"},
                                             follow=True).status_code, 200, url)


class EnvelopeSummaryFixesTests(_Data):
    """Pending remittance picks that set the period, funds largest first, and
    a landscape PDF that ends with the Excel's signing block."""
    url = staticmethod(lambda: reverse("engine_report", args=["envelope_summary_v2"]))

    def setUp(self):
        super().setUp()
        from cashbook.models import RemittanceDeadline
        self.pending = RemittanceDeadline.objects.create(
            year=2026, period_month=11, deadline=dt.date(2026, 12, 15),
            label="November remittance", remitted=False)
        # a second trust fund that out-gives Tithe in November
        self.camp = Department.objects.create(name="Camp Offering",
                                              fund_type="TRUST")
        e = self._env(dt.date(2026, 11, 21), "D")
        e.lines.create(department=self.camp, amount=Decimal("900"))

    def test_a_new_pick_wins_over_the_dates_still_on_the_form(self):
        # the form shows December, the reader picks November's remittance:
        # From/To still carry December but the pick sets the period
        rendered = self._render("envelope_summary_v2", start="2026-12-01",
                                end="2026-12-31", pending=str(self.pending.id),
                                pending_was="")
        # no earlier remittance on the calendar: the window opens on 1 Nov
        self.assertEqual(rendered.context.start, dt.date(2026, 11, 1))
        self.assertEqual(rendered.context.end, dt.date(2026, 12, 12))

    def test_dates_edited_after_the_pick_still_win(self):
        p = str(self.pending.id)
        rendered = self._render("envelope_summary_v2", start="2026-11-12",
                                end="2026-12-12", pending=p, pending_was=p)
        self.assertEqual(rendered.context.start, dt.date(2026, 11, 12))

    def test_the_form_carries_the_value_it_was_drawn_with(self):
        r = self.client.get(self.url(), {"pending": str(self.pending.id)})
        self.assertContains(
            r, f'name="pending_was" value="{self.pending.id}"')

    def test_picker_leaves_out_periods_a_sent_batch_covers(self):
        from cashbook.models import RemittanceBatch, RemittanceDeadline
        oct_ = RemittanceDeadline.objects.create(
            year=2026, period_month=10, deadline=dt.date(2026, 11, 15),
            remitted=False)
        RemittanceBatch.objects.create(
            period_start=dt.date(2026, 10, 1), period_end=dt.date(2026, 10, 31),
            status=RemittanceBatch.Status.REMITTED, created_by=self.u)
        r = self.client.get(self.url())
        self.assertContains(r, f'value="{self.pending.id}"')
        self.assertNotContains(r, f'<option value="{oct_.id}"')

    def test_funds_are_listed_largest_first(self):
        rendered = self._render("envelope_summary_v2",
                                start="2026-11-01", end="2026-11-30")
        names = [r.cells["fund"] for r in rendered.sections[0].rows]
        self.assertEqual(names, ["Camp Offering", "Tithe"])

    def test_excel_lists_funds_largest_first(self):
        import io
        import openpyxl
        r = self.client.get(self.url(), {"start": "2026-11-01",
                                         "end": "2026-11-30", "export": "xlsx"})
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        firsts = [row[0] for row in ws.iter_rows(values_only=True)]
        self.assertLess(firsts.index("Camp Offering"), firsts.index("Tithe"))

    def test_pdf_is_landscape_with_the_signing_block(self):
        import io
        from pypdf import PdfReader
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.sig_treasurer = "Jane Treasurer"
        cfg.sig_pastor = "Pr. Otieno"
        cfg.save()
        r = self.client.get(self.url(), {"start": "2026-11-01",
                                         "end": "2026-11-30", "export": "pdf"})
        self.assertEqual(r.status_code, 200)
        pdf = PdfReader(io.BytesIO(r.content))
        box = pdf.pages[0].mediabox
        self.assertGreater(float(box.width), float(box.height))
        text = " ".join(p.extract_text() for p in pdf.pages)
        for s in ("Head Treasurer", "Pastor", "First Church Elder",
                  "Jane Treasurer", "Pr. Otieno"):
            self.assertIn(s, text)
        self.assertLess(text.index("Camp Offering"), text.index("Tithe"))

    def test_signing_block_stays_out_of_the_csv(self):
        r = self.client.get(self.url(), {"start": "2026-11-01",
                                         "end": "2026-11-30", "export": "csv"})
        self.assertNotIn("Head Treasurer", r.content.decode())

    def test_word_signing_block_carries_the_names(self):
        import io
        import zipfile
        from core.models import SiteConfig
        cfg = SiteConfig.get()
        cfg.sig_elder = "Elder Kamau"
        cfg.save()
        r = self.client.get(self.url(), {"start": "2026-11-01",
                                         "end": "2026-11-30", "export": "docx"})
        xml = zipfile.ZipFile(io.BytesIO(r.content)).read(
            "word/document.xml").decode()
        self.assertIn("First Church Elder", xml)
        self.assertIn("Elder Kamau", xml)
