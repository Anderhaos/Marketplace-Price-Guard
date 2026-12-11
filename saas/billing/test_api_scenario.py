from datetime import timedelta
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .api_scenario import CardRefreshForm, card_refresh_label, scenario
from .models import OwnerOperationsSettings, MarketplacePriceRevision, MarketplacePriceSelection


def rule(method, path, package, size, price, basis, selector=""):
    return dict(method=method, path=path, package=package, size=size,
                price_kopecks=price, basis=basis, selector=selector)


RULES = [
    rule("GET", "/api/v2/list/goods/filter", "card_price", 20000, 77, "response", "$.data.listGoods[*]"),
    rule("POST", "/api/v2/upload/task", "card_price", 20000, 77, "request", "$.data[*]"),
    rule("POST", "/content/v2/get/cards/list", "card", 5000, 49, "response", "$.cards[*]"),
    rule("GET", "/api/v1/calendar/promotions", "adv_calendar_promotion", 10, 45, "call"),
]
VALUES = dict(stores=1, products=1000, price_reads=90, card_reads=1,
              write_units=0, promotion_calls=0, customers=1)


class CardRefreshChoiceTests(SimpleTestCase):
    def test_daily_presets_are_typed_minutes(self):
        for frequency, minutes in ((1, 1440), (2, 720), (3, 480), (4, 360), (6, 240), (8, 180), (12, 120), (24, 60)):
            with self.subTest(frequency=frequency):
                form = CardRefreshForm({"wb_card_refresh_minutes": str(minutes), "confirm": "on"})
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["wb_card_refresh_minutes"], 1440 // frequency)
        self.assertEqual(card_refresh_label(360), "4 раза в сутки")

    def test_legacy_value_preserved_but_new_arbitrary_value_rejected(self):
        form = CardRefreshForm(current_minutes=375)
        self.assertEqual(form["wb_card_refresh_minutes"].value(), 375)
        self.assertIn((375, "Пользовательский интервал: 6 ч. 15 мин."), list(form.fields["wb_card_refresh_minutes"].choices))
        self.assertTrue(CardRefreshForm({"wb_card_refresh_minutes": "375", "confirm": "on"}, current_minutes=375).is_valid())
        self.assertFalse(CardRefreshForm({"wb_card_refresh_minutes": "375", "confirm": "on"}).is_valid())
        self.assertFalse(CardRefreshForm({"wb_card_refresh_minutes": "360"}).is_valid())


class ScenarioTests(SimpleTestCase):
    def test_documented_synthetic_reference(self):
        result = scenario(RULES, VALUES, 59900)
        self.assertEqual(result["package_rub"], "106.89")
        self.assertEqual(result["revenue_rub"], "599.00")
        self.assertEqual(result["contribution_rub"], "492.11")
        self.assertEqual(scenario(RULES, {**VALUES, "card_reads":90})["package_rub"], "368.55")

    def test_shared_package_rounding_across_reads_writes_and_stores(self):
        v = dict(stores=2, products=1, price_reads=1, card_reads=0,
                 write_units=1, promotion_calls=0, customers=1)
        self.assertEqual(scenario(RULES, v)["package_rub"], "0.77")
        self.assertEqual(scenario(RULES, v)["packages"][0]["units"], 120)

    def test_unknown_not_free_and_incompatible_selector(self):
        self.assertIsNone(scenario(None, VALUES)["package_rub"])
        self.assertTrue(scenario(None, VALUES)["unknown"])
        changed = [{**RULES[0], "selector":"$.data.other[*]"}, *RULES[1:]]
        self.assertIsNone(scenario(changed, VALUES)["package_rub"])

    def test_synthetic_catalog_sizes(self):
        for size in (50,100,500,1000,10000):
            with self.subTest(size=size):
                v = {**VALUES, "products":size}
                expected = ((size*90*30+19999)//20000)*77 + ((size*30+4999)//5000)*49
                self.assertEqual(scenario(RULES, v)["package_rub"], f"{expected/100:.2f}")


@override_settings(SAAS_PIN_AUTH_ENABLED=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class EconomicsControlTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("scenario-owner", password="test")
        self.staff = User.objects.create_user("scenario-staff", password="test", is_staff=True)
        self.url = reverse("nosale_owner_section", args=["economics"])

    def test_owner_selects_four_updates_per_day_without_changing_guard_poll(self):
        self.client.force_login(self.owner)
        before = OwnerOperationsSettings.runtime().guard_poll_seconds
        response = self.client.get(self.url, {"tab": "connection"})
        self.assertContains(response, '<select name="wb_card_refresh_minutes"')
        self.assertContains(response, "4 раза в сутки")
        self.assertEqual(self.client.post(self.url, {
            "_panel": "save-card-refresh", "wb_card_refresh_minutes": "360", "confirm": "on",
        }).status_code, 302)
        settings = OwnerOperationsSettings.runtime()
        self.assertEqual(settings.wb_card_refresh_minutes, 360)
        self.assertEqual(settings.guard_poll_seconds, before)
        response = self.client.get(self.url, {"tab": "connection"})
        self.assertContains(response, '<option value="360" selected>4 раза в сутки</option>', html=True)
        self.assertContains(response, '<span class="owner-status">4 раза в сутки</span>', html=True)
        self.assertEqual(response.context["card_refresh_label"], "4 раза в сутки")

    def test_owner_opt_in_and_scenario_does_not_mutate_settings(self):
        self.client.force_login(self.owner)
        self.assertEqual(OwnerOperationsSettings.runtime().wb_card_refresh_minutes, 0)
        self.client.post(self.url, {"_panel":"save-card-refresh", "wb_card_refresh_minutes":1440})
        self.assertEqual(OwnerOperationsSettings.runtime().wb_card_refresh_minutes, 0)
        self.client.post(self.url, {"_panel":"save-card-refresh", "wb_card_refresh_minutes":10081, "confirm":"on"})
        self.assertEqual(OwnerOperationsSettings.runtime().wb_card_refresh_minutes, 0)
        self.assertEqual(self.client.post(self.url, {"_panel":"save-card-refresh", "wb_card_refresh_minutes":1440, "confirm":"on"}).status_code,302)
        self.assertEqual(OwnerOperationsSettings.runtime().wb_card_refresh_minutes, 1440)
        r = self.client.post(self.url, {"_panel":"scenario", **VALUES})
        self.assertContains(r, "Стоимость части методов неизвестна")
        revision = MarketplacePriceRevision.objects.create(marketplace="wb",
            effective_date=timezone.localdate()-timedelta(days=1), source_sha256="e"*64, rules=RULES)
        MarketplacePriceSelection.objects.create(marketplace="wb", revision=revision)
        self.assertContains(self.client.post(self.url, {"_panel":"scenario", **VALUES}), "106.89")
        self.assertEqual(OwnerOperationsSettings.runtime().wb_card_refresh_minutes, 1440)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(self.url, {"_panel":"save-card-refresh", "wb_card_refresh_minutes":0, "confirm":"on"}).status_code,403)
        self.assertEqual(self.client.post(self.url, {"_panel":"scenario", **VALUES}).status_code,403)
        self.assertEqual(OwnerOperationsSettings.runtime().wb_card_refresh_minutes, 1440)
