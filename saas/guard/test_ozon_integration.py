"""Ozon read-only integration regression: no cross-tenant exposure or WB writes."""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch, Mock

from django.contrib.auth.models import User
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import GuardAccount, OzonProduct, Product
from .ozon import OzonAPIError, OzonClient, open_ozon_credentials, seal_ozon_credentials
from .ozon_sync import sync_ozon_account, run_due_ozon_checks
from .monitor import check_account


KEY = "ozon-connector-fixture-not-a-real-token-1234567"
FERNET_KEY = "3z-3tTJjpAnqjFYEeUTdNI1PhNy51ST8aKTTJ39Aicw="


@override_settings(SAAS_OZON_NETWORK_ENABLED=True)
@override_settings(MARKETPLACE_API_REQUIRE_SCOPE=False)
class OzonTransportTests(SimpleTestCase):
    def test_strict_read_only_transport_and_bounded_prices(self):
        client = OzonClient("123", KEY)
        with self.assertRaises(OzonAPIError):
            client._post("/v1/product/import/prices", {"prices": []})
        with patch.object(client, "_post") as api:
            api.side_effect = [
                {"result": {"items": [{"product_id": 11, "offer_id": "SKU11"}], "last_id": ""}},
                {"items": [{"product_id": 11, "price": {
                    "price": "800.00", "marketing_seller_price": "729.90",
                    "min_price": "650", "currency_code": "RUB",
                }}], "cursor": ""},
                {"items": [{"id": 11, "name": "Product Ozon", "primary_image": ["https://example.test/1.jpg"], "images": ["https://example.test/2.jpg"]}]},
            ]
            self.assertEqual(client.products()[0]["product_id"], 11)
            price = client.prices([11])
            self.assertEqual(price[11]["marketing_price"], Decimal("729.90"))
            detail = client.details([11])[11]
            self.assertEqual(detail["title"], "Product Ozon")
            self.assertEqual(detail["image"], "https://example.test/1.jpg")
            self.assertEqual(
                [c.args[0] for c in api.call_args_list],
                ["/v3/product/list", "/v5/product/info/prices", "/v3/product/info/list"],
            )

    @override_settings(SAAS_OZON_NETWORK_ENABLED=False)
    def test_network_opt_in_is_required(self):
        with self.assertRaises(OzonAPIError):
            OzonClient("123", KEY).validate()


@override_settings(
    SAAS_OZON_NETWORK_ENABLED=True, SAAS_WB_NETWORK_ENABLED=False,
    SAAS_PIN_AUTH_ENABLED=False, SAAS_ACCESS_ENFORCED=True,
    TOKEN_ENCRYPTION_KEY=FERNET_KEY, SECURE_SSL_REDIRECT=False,
)
class OzonIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ozon@example.test", "ozon@example.test", "pass")
        self.other = User.objects.create_user("other@example.test", "other@example.test", "pass")
        self.wb = GuardAccount.objects.create(user=self.user, marketplace="wb", name="WB store")
        self.client.force_login(self.user)

    def test_connect_probes_first_stores_encrypted_and_never_arms_wb(self):
        with patch("guard.ozon_views.OzonClient") as client:
            client.return_value.supports_guard.return_value = True
            response = self.client.post(reverse("connect_ozon"), {
                "name": "My Ozon", "client_id": "12345", "api_key": KEY,
            })
            client.return_value.validate.assert_called_once_with()
        self.assertRedirects(response, reverse("ozon_dashboard"))
        oz = GuardAccount.objects.get(user=self.user, marketplace="ozon")
        self.assertEqual(open_ozon_credentials(oz.token_ciphertext), ("12345", KEY))
        self.assertNotIn(KEY, oz.token_ciphertext)
        self.assertFalse(oz.enabled)
        self.assertTrue(oz.ozon_write_capable)
        self.assertTrue(oz.check_requested)
        self.assertEqual(self.wb.token_ciphertext, "")
        page = self.client.get(reverse("ozon_dashboard"))
        self.assertContains(page, "Ozon")
        self.assertNotContains(page, KEY)
        self.assertContains(page, "NoSale пока не меняет цены")
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 302)
        self.assertFalse(check_account(oz))

    def test_settings_and_direct_switch_from_ozon(self):
        oz = GuardAccount.objects.create(user=self.user, marketplace="ozon", name="My Ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY), initial_sync_completed_at=timezone.now())
        self.client.post(reverse("select_store", args=[oz.pk]))
        page = self.client.get(reverse("settings"))
        self.assertContains(page, 'data-v10-section="account" id="common-settings"')
        self.assertContains(page, 'aria-label="Аккаунт"')
        self.assertContains(page, 'data-v10-section="settings"')
        self.assertContains(page, reverse("settings") + "?section=help")
        self.assertContains(page, "Ozon Seller API")
        self.assertContains(page, "?connect=1")
        self.assertContains(page, reverse("select_store", args=[self.wb.pk]))
        self.assertContains(self.client.get(reverse("ozon_dashboard")+"?connect=1"), "Генерация ключа")
        self.assertRedirects(self.client.post(reverse("select_store", args=[self.wb.pk]), {"return_to":"settings"}), reverse("settings"))
        self.assertContains(self.client.get(reverse("settings")), "Wildberries")

    def test_independent_accordion_settings_do_not_change_selected_or_foreign_store(self):
        oz = GuardAccount.objects.create(user=self.user, marketplace="ozon", name="My Ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY), initial_sync_completed_at=timezone.now(), interval_minutes=30)
        foreign = GuardAccount.objects.create(user=self.other, marketplace="ozon", name="Private store")
        self.client.post(reverse("select_store", args=[self.wb.pk]))
        page = self.client.get(reverse("settings"))
        self.assertContains(page, 'class="card store-settings-accordion"', count=2)
        self.assertContains(page, 'data-marketplace="wb"')
        self.assertContains(page, 'data-marketplace="ozon"')
        self.assertNotContains(page, "Private store")
        self.assertNotContains(page, KEY)
        self.assertRedirects(self.client.post(reverse("settings"), {
            "action":"ozon_settings", "store_id":oz.pk, "interval_minutes":60}), reverse("settings"))
        self.assertEqual(self.client.session["mpno_selected_store_id"], self.wb.pk)
        oz.refresh_from_db()
        self.wb.refresh_from_db()
        self.assertEqual(oz.interval_minutes, 60)
        self.assertEqual(self.wb.interval_minutes, 10)
        self.client.post(reverse("select_store", args=[oz.pk]))
        self.assertRedirects(self.client.post(reverse("settings"), {
            "action":"settings", "store_id":self.wb.pk, "interval_minutes":25}), reverse("settings"))
        self.wb.refresh_from_db()
        oz.refresh_from_db()
        self.assertEqual(self.wb.interval_minutes, 25)
        self.assertEqual(self.wb.max_fixes, 20)
        self.assertEqual(oz.interval_minutes, 60)
        self.assertEqual(self.client.session["mpno_selected_store_id"], oz.pk)
        for action, target in (("ozon_settings", foreign.pk), ("settings", oz.pk), ("ozon_settings", self.wb.pk)):
            self.assertEqual(self.client.post(reverse("settings"), {
                "action":action, "store_id":target, "interval_minutes":90}).status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.interval_minutes, 10)

    def test_ozon_cards_and_filters_and_settings_interval(self):
        oz = GuardAccount.objects.create(user=self.user, marketplace="ozon", name="My Ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY), initial_sync_completed_at=timezone.now())
        OzonProduct.objects.create(account=oz, product_id=501, offer_id="A", title="Low price",
            photo_url="https://example.test/a.jpg", marketing_price=Decimal("100"),
            seller_price=Decimal("200"), protected_floor=Decimal("150"))
        OzonProduct.objects.create(account=oz, product_id=502, offer_id="B", title="No floor",
            seller_price=Decimal("250"))
        self.client.post(reverse("select_store", args=[oz.pk]))
        page = self.client.get(reverse("ozon_dashboard"))
        self.assertContains(page, 'class="products-grid v10-reference-grid"')
        self.assertContains(page, 'class="product-card product-tile ds-card"', count=2)
        self.assertContains(page, "https://example.test/a.jpg")
        self.assertContains(page, "Цена с акциями продавца")
        self.assertContains(page, "seller-workspace-page nosale-v10 seller-dashboard-page")
        low = self.client.get(reverse("ozon_dashboard"), {"filter":"below"})
        self.assertContains(low, "Low price")
        self.assertNotContains(low, "No floor")
        self.assertContains(self.client.get(reverse("ozon_dashboard"), {"filter":"unset"}), "No floor")
        self.assertRedirects(self.client.post(reverse("settings"), {
            "action":"ozon_settings", "store_id":oz.pk, "interval_minutes":60}), reverse("settings"))
        oz.refresh_from_db()
        self.assertEqual(oz.interval_minutes, 60)
        self.wb.refresh_from_db()
        self.assertEqual(self.wb.interval_minutes, 10)

    def test_read_only_key_is_rejected_without_replacing_existing_store(self):
        with patch("guard.ozon_views.OzonClient") as client:
            client.return_value.supports_guard.return_value = False
            self.client.post(reverse("connect_ozon"), {
                "name": "New Ozon", "client_id": "123", "api_key": KEY,
            })
            self.assertFalse(GuardAccount.objects.filter(user=self.user, marketplace="ozon").exists())
            shop = GuardAccount.objects.create(user=self.user, marketplace="ozon", name="Existing Ozon",
                token_ciphertext=seal_ozon_credentials("123", KEY), default_allowed_discount=13,
                initial_sync_completed_at=timezone.now())
            original = shop.token_ciphertext
            OzonProduct.objects.create(account=shop, product_id=5, offer_id="A", seller_price=Decimal("1000"))
            self.client.post(reverse("select_store", args=[shop.pk]))
            self.client.post(reverse("connect_ozon"), {
                "store_id": shop.pk, "return_to": "settings", "name": "Existing Ozon",
                "client_id": "123", "api_key": KEY+"new",
            })
            shop.refresh_from_db()
            self.assertEqual(shop.token_ciphertext, original)
            self.assertEqual(shop.default_allowed_discount, 13)
            self.assertTrue(OzonProduct.objects.filter(account=shop, product_id=5).exists())
        guide = self.client.get(reverse("ozon_dashboard")+"?connect=1")
        self.assertContains(guide, "<strong>Product</strong>", html=True)
        self.assertContains(guide, "<strong>Actions</strong>", html=True)
        self.assertNotContains(guide, "Product read-only")

    def test_invalid_key_is_not_saved(self):
        with patch("guard.ozon_views.OzonClient") as client:
            client.return_value.validate.side_effect = OzonAPIError("No API")
            self.client.post(reverse("connect_ozon"), {
                "name": "Bad shop", "client_id": "333", "api_key": KEY,
            })
        self.assertFalse(GuardAccount.objects.filter(user=self.user, marketplace="ozon").exists())

    def test_seller_must_not_see_or_change_other_seller(self):
        oz = GuardAccount.objects.create(
            user=self.other, marketplace="ozon", name="Private Ozon",
            token_ciphertext=seal_ozon_credentials("66", KEY),
        )
        product = OzonProduct.objects.create(
            account=oz, product_id=88, offer_id="Private SKU",
            seller_price=Decimal("1000"),
        )
        self.assertNotContains(self.client.get(reverse("ozon_dashboard")), "Private Ozon")
        self.assertEqual(self.client.post(reverse("select_store", args=[oz.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("ozon_floor", args=[product.product_id]), {
            "protected_floor": "800",
        }).status_code, 302)
        product.refresh_from_db()
        self.assertIsNone(product.protected_floor)

    def test_read_only_import_creates_ozon_records_no_wb_product(self):
        oz = GuardAccount.objects.create(
            user=self.user, marketplace="ozon", name="My Ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY),
            check_requested=True,
        )
        with patch("guard.ozon_sync.OzonClient") as client:
            obj = client.return_value
            obj.products.return_value = [{"product_id": 101, "offer_id": "SKU-101", "archived": False}]
            obj.prices.return_value = {101: {
                "seller_price": Decimal("800"), "marketing_price": Decimal("699"),
                "min_price": Decimal("650"), "old_price": Decimal("950"), "currency": "RUB",
            }}
            obj.details.return_value = {101: {"title": "Светильник", "image": ""}}
            count = sync_ozon_account(oz)
        self.assertEqual(count, 1)
        oz.refresh_from_db()
        self.assertIsNotNone(oz.initial_sync_completed_at)
        self.assertEqual(OzonProduct.objects.get(account=oz).marketing_price, Decimal("699"))
        self.assertFalse(Product.objects.filter(account=oz).exists())
        self.assertFalse(oz.enabled)
        self.assertFalse(oz.check_requested)
        self.assertFalse(check_account(oz))

        self.client.post(reverse("select_store", args=[oz.pk]))
        floor_response = self.client.post(reverse("ozon_floor", args=[101]), {
            "protected_floor": "725",
        })
        self.assertEqual(floor_response.status_code, 302)
        self.assertTrue(OzonProduct.objects.get(account=oz).below_floor)
        self.assertContains(self.client.get(reverse("ozon_dashboard")), "ниже вашего порога")

    def test_incomplete_price_page_never_publishes_inventory(self):
        oz = GuardAccount.objects.create(
            user=self.user, marketplace="ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY),
        )
        with patch("guard.ozon_sync.OzonClient") as client:
            client.return_value.products.return_value = [{"product_id": 1, "offer_id": "1", "archived": False}]
            client.return_value.prices.return_value = {}
            client.return_value.details.return_value = {}
            with self.assertRaises(OzonAPIError):
                sync_ozon_account(oz)
        self.assertFalse(OzonProduct.objects.filter(account=oz).exists())

    def test_worker_first_read_but_no_subsequent_free_monitoring(self):
        oz = GuardAccount.objects.create(
            user=self.user, marketplace="ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY),
            check_requested=True, next_check_at=timezone.now() - timedelta(minutes=1),
        )
        with patch("guard.ozon_sync.OwnerOperationsSettings.runtime", return_value=SimpleNamespace(guard_checks_enabled=True)):
            with patch("guard.ozon_sync.sync_ozon_account") as read:
                read.side_effect = lambda account: GuardAccount.objects.filter(pk=account.pk).update(
                    initial_sync_completed_at=timezone.now(), check_requested=False,
                    next_check_at=timezone.now()-timedelta(seconds=1), lock_until=None,
                )
                self.assertEqual(run_due_ozon_checks(), 1)
                self.assertEqual(run_due_ozon_checks(), 0)
                self.assertEqual(read.call_count, 1)


    def test_expired_stores_do_not_starve_active_ozon_queue(self):
        from billing.models import AccessGrant
        now = timezone.now()
        for i in range(5):
            expired = User.objects.create_user("expired-%s@example.test" % i)
            AccessGrant.objects.create(user=expired, source="trial", source_ref="expired-%s" % i,
                starts_at=now-timedelta(days=5), ends_at=now-timedelta(days=1))
            GuardAccount.objects.create(user=expired, marketplace="ozon", token_ciphertext="fixture",
                enabled=True, initial_sync_completed_at=now-timedelta(days=3), next_check_at=now-timedelta(hours=2))
        AccessGrant.objects.create(user=self.user, source="admin", source_ref="active-ozon",
            ends_at=now+timedelta(days=1))
        live = GuardAccount.objects.create(user=self.user, marketplace="ozon", token_ciphertext="fixture",
            initial_sync_completed_at=now-timedelta(days=1), next_check_at=now-timedelta(minutes=1))
        with patch("guard.ozon_sync.OwnerOperationsSettings.runtime", return_value=SimpleNamespace(guard_checks_enabled=True)), patch("guard.ozon_sync.sync_ozon_account") as read:
            self.assertEqual(run_due_ozon_checks(), 1)
            self.assertEqual(read.call_args.args[0].pk, live.pk)

    @override_settings(SAAS_PIN_AUTH_ENABLED=True)
    def test_ozon_only_first_setup_grants_trial_only_on_explicit_activation(self):
        from billing.models import AccessGrant, OwnerOperationsSettings
        from billing.trial import TRIAL_DAYS
        from guard.stores import SESSION_KEY
        from guard.ozon_guard import guard_ready
        OwnerOperationsSettings.objects.update_or_create(pk=1, defaults={"guard_checks_enabled":True,"ozon_writes_enabled":True})
        shop = GuardAccount.objects.create(user=self.user, marketplace="ozon", token_ciphertext=seal_ozon_credentials("123",KEY),
            ozon_write_capable=True, initial_sync_completed_at=timezone.now(), enabled=False)
        product = OzonProduct.objects.create(account=shop, product_id=123, seller_price=Decimal("1000"),
            marketing_price=Decimal("1000"), currency="RUB")
        session=self.client.session
        session[SESSION_KEY]=shop.pk
        session.save()
        url=reverse("ozon_dashboard")
        data={"store_id":shop.pk,"action":"toggle_autocontrol","enabled":"on"}
        self.client.post(url,data)
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())
        page=self.client.get(url)
        self.assertContains(page,"начнутся 3 бесплатных дня")
        self.assertTrue(page.context["ozon_first_setup"])
        self.assertFalse(page.context["ozon_can_start_trial"])
        self.client.post(url,{"store_id":shop.pk,"action":"apply_all","default_allowed_discount":13,
            "confirm_reference":"1","reference_snapshot":page.context["reference_snapshot"]})
        product.refresh_from_db()
        shop.refresh_from_db()
        self.assertEqual(product.reference_price,Decimal("1000"))
        self.assertFalse(shop.apply_all_requested)
        self.assertFalse(guard_ready(shop))
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())
        self.assertTrue(self.client.get(url).context["ozon_can_start_trial"])
        self.client.post(url,data)
        shop.refresh_from_db()
        self.assertTrue(shop.enabled)
        self.assertTrue(guard_ready(shop))
        grant=AccessGrant.objects.get(user=self.user)
        self.assertEqual(grant.source,"trial")
        self.assertEqual(grant.ends_at-grant.starts_at,timedelta(days=TRIAL_DAYS))
        self.client.post(url,data)
        self.assertEqual(AccessGrant.objects.filter(user=self.user).count(),1)
        self.wb.refresh_from_db()
        self.assertFalse(self.wb.enabled)
        grant.ends_at=timezone.now()-timedelta(seconds=1)
        grant.save(update_fields=["ends_at"])
        self.client.post(url,{"store_id":shop.pk,"action":"toggle_autocontrol","enabled":"off"})
        self.client.post(url,data)
        shop.refresh_from_db()
        self.assertFalse(shop.enabled)
        self.assertEqual(AccessGrant.objects.filter(user=self.user).count(),1)

    def test_duplicate_ozon_client_id_across_sellers_and_wrong_marketplace(self):
        from guard.stores import SESSION_KEY
        from guard.store_identity import ozon_identity
        with patch("guard.ozon_views.OzonClient") as client:
            client.return_value.supports_guard.return_value=True
            data={"name":"Shared","client_id":"123","api_key":KEY}
            self.client.post(reverse("connect_ozon"),data)
            first=GuardAccount.objects.get(user=self.user,marketplace="ozon")
            self.assertEqual(first.external_store_identity,ozon_identity("123"))
            self.client.post(reverse("connect_ozon"),{**data,"client_id":"00123"})
            self.assertEqual(GuardAccount.objects.filter(marketplace="ozon").count(),1)
            session=self.client.session
            session[SESSION_KEY]=first.pk
            session.save()
            self.assertEqual(self.client.post(reverse("connect_wb"),{"token":"irrelevant"}).status_code,404)
            self.client.force_login(self.other)
            self.client.post(reverse("connect_ozon"),data)
            self.assertFalse(GuardAccount.objects.filter(user=self.other,marketplace="ozon").exists())
            first.refresh_from_db()
            self.assertEqual(open_ozon_credentials(first.token_ciphertext),("123",KEY))
