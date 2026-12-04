from datetime import date
from fractions import Fraction
from io import BytesIO
from unittest.mock import patch
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZipInfo

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .api_pricing import (PriceListError, parse_wb_price_list, match_rule,
                          entity_count, charge_units, marginal_kopecks)
from .api_price_console import classify_method
from .models import MarketplacePriceRevision, MarketplacePriceSelection


HEAD = ["Название пакета", "API-метод", "Тип списания сущностей", "Область подсчёта",
        "Объект в API", "Размер пакета, шт.", "Цена пакета, руб."]
ENTITY = "За количество сущностей"
CALL = "За количество вызовов метода"
ROWS = [
    ["card_price", "GET /api/v2/list/goods/filter", ENTITY, "В ответе", "$.data.listGoods[*]", "20000", "0.77"],
    ["", "POST /api/v2/upload/task", ENTITY, "В запросе", "$.data[*]", "", ""],
    ["adv_calendar_promotion", "GET /api/v1/calendar/promotions", CALL, "", "", "10", "0.45"],
    ["", "GET /api/v1/calendar/promotions/details", CALL, "", "", "", ""],
    ["card", "POST /content/v2/cards/upload", ENTITY, "В запросе", "$[*].variants[*]", "5000", "0.49"],
    ["finance", "POST /api/finance/v1/sales-reports/detailed/{reportId}", CALL, "", "", "5", "1.68"],
]


def workbook(rows=ROWS):
    def row_xml(n, vals):
        return f'<row r="{n}">' + "".join(
            f'<c r="{chr(65+i)}{n}" t="inlineStr"><is><t>{escape(v)}</t></is></c>'
            for i, v in enumerate(vals) if v) + '</row>'
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        def write_entry(name, data):
            # ZIP timestamps are part of the workbook SHA-256. Freeze them
            # so repeated fixture generation really represents the same file.
            z.writestr(ZipInfo(name, date_time=(2026, 10, 26, 0, 0, 0)), data)
        write_entry("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Прайс-лист WB API от 26.10.2026" r:id="rId1"/></sheets></workbook>')
        write_entry("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        write_entry("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' +
                   row_xml(1, ["Прайс-лист WB API от 26.10.2026"]) +
                   row_xml(2, ["Дата", "26.10.2026"]) + row_xml(6, HEAD) +
                   "".join(row_xml(i, r) for i, r in enumerate(rows, 7)) + '</sheetData></worksheet>')
    return stream.getvalue()


class PriceParserTests(SimpleTestCase):
    def test_workbook_fixture_bytes_independent_of_wall_clock(self):
        with patch("zipfile.time.localtime", return_value=(2026, 12, 1, 0, 0, 0, 0, 0, 0)):
            first = workbook()
        with patch("zipfile.time.localtime", return_value=(2026, 12, 3, 0, 0, 0, 0, 0, 0)):
            second = workbook()
        self.assertEqual(first, second)
        self.assertEqual(parse_wb_price_list(first).digest, parse_wb_price_list(second).digest)

    def test_inheritance_and_exact_cost(self):
        parsed = parse_wb_price_list(workbook())
        self.assertEqual(parsed.effective_date, date(2026, 10, 26))
        self.assertEqual(parsed.package_count, 4)
        self.assertEqual(len(parsed.rules), 6)
        read = match_rule(parsed.rules, "GET", "/api/v2/list/goods/filter")
        write = match_rule(parsed.rules, "POST", "/api/v2/upload/task")
        self.assertEqual((read["package"], write["package"]), ("card_price", "card_price"))
        self.assertEqual(charge_units(read, 200, response_data={"data": {"listGoods": [1, 2]}}), 2)
        self.assertEqual(charge_units(write, 200, request_data={"data": [1, 2, 3]}), 3)
        self.assertEqual(marginal_kopecks(read, 1_000_000), Fraction(3850))
        self.assertEqual(charge_units(read, 429), 0)
        self.assertIsNone(charge_units(read, 200, response_data={}))
        self.assertIsNone(charge_units(read, None))

    def test_nested_selector_and_template(self):
        p = parse_wb_price_list(workbook())
        self.assertEqual(entity_count("$[*].variants[*]", [{"variants": [1, 2]}, {"variants": []}]), 2)
        self.assertIsNone(entity_count("$[*].variants[*]", [{"variants": [1]}, {}]))
        self.assertEqual(entity_count("$.data[*]", {"data": []}), 0)
        self.assertEqual(match_rule(p.rules, "POST", "/api/finance/v1/sales-reports/detailed/17")["package"], "finance")
        self.assertIsNone(match_rule(p.rules, "GET", "/api/finance/v1/sales-reports/detailed/17"))

    def test_invalid_input_rejected(self):
        for data in (b"not xlsx", workbook(ROWS + [ROWS[1]]),
                     workbook([["a", "GET /a", ENTITY, "В ответе", "$.eval()", "1", "1"]]),
                     workbook([["a", "GET /a", CALL, "", "", "1", "0.001"]])):
            with self.subTest(data_length=len(data)), self.assertRaises(PriceListError):
                parse_wb_price_list(data)


@override_settings(SAAS_PIN_AUTH_ENABLED=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class PriceCatalogueTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("price-owner", password="test")
        self.staff = User.objects.create_user("price-staff", password="test", is_staff=True)
        self.url = reverse("nosale_owner_section", args=["economics"])

    def test_import_preview_activation_and_rollback(self):
        self.client.force_login(self.owner)
        self.assertEqual(classify_method("wb", "GET", "/ping")[0], "unknown")
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 2)):
            for _ in range(2):
                response = self.client.post(self.url, {"_panel": "import-price",
                    "workbook": SimpleUploadedFile("price.xlsx", workbook())})
                self.assertEqual(response.status_code, 302)
            revision = MarketplacePriceRevision.objects.get()
            self.assertFalse(MarketplacePriceSelection.objects.exists())
            self.assertContains(self.client.get(self.url, {"tab": "prices"}), "card_price")
            self.assertEqual(self.client.post(self.url, {"_panel": "activate-price", "revision": revision.pk}).status_code, 400)
            self.assertEqual(self.client.post(self.url, {"_panel": "activate-price", "revision": revision.pk, "confirm_full": "on"}).status_code, 302)
            response = self.client.get(self.url, {"tab": "prices"})
            self.assertContains(response, "Активная версия")
            self.assertContains(response, "Тарификация WB API от 26.10.2026 активирована.")
            self.assertNotContains(response, 'name="_panel" value="activate-price"')
            from django.contrib.admin.models import LogEntry
            before = LogEntry.objects.count()
            selected_at = MarketplacePriceSelection.objects.get().updated_at
            self.assertEqual(self.client.post(self.url, {"_panel":"activate-price","revision":revision.pk,"confirm_full":"on"}).status_code,302)
            self.assertEqual(MarketplacePriceSelection.objects.get().updated_at, selected_at)
            self.assertEqual(LogEntry.objects.count(), before)
            self.assertContains(self.client.get(self.url, {"tab":"prices"}), "Эта версия тарификации WB API уже активна.")
            self.assertEqual(classify_method("wb", "GET", "/api/v2/list/goods/filter")[0], "paid")
            self.assertEqual(classify_method("wb", "GET", "/ping")[0], "free")
            self.assertEqual(classify_method("ozon", "POST", "/v3/product/list")[0], "unknown")
            self.assertEqual(self.client.post(self.url, {"_panel": "deactivate-price"}).status_code, 302)
            self.assertEqual(classify_method("wb", "GET", "/ping")[0], "unknown")
            self.assertEqual(MarketplacePriceRevision.objects.count(), 1)

    def test_nonowner_cannot_read_or_import(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"_panel": "import-price",
            "workbook": SimpleUploadedFile("price.xlsx", workbook())}).status_code, 403)
        self.assertFalse(MarketplacePriceRevision.objects.exists())
