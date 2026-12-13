from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from billing.models import OwnerOperationsSettings
from .models import GuardAccount, Product
from .monitor import check_account
from .wb import WBApiError, WBClient


class CardPaginationTests(SimpleTestCase):
    def page(self, n, stamp="2026-12-01T10:00:00Z", cursor_id=100):
        return {"cards": [{"nmID": i+1} for i in range(n)],
                "cursor": {"total": n, "updatedAt": stamp, "nmID": cursor_id}}

    def test_exact_full_page_then_empty_and_cursor_sort(self):
        client = WBClient("synthetic")
        with patch.object(client, "_request_to", side_effect=[self.page(100), self.page(0)]) as send:
            self.assertEqual(len(client.get_product_cards()), 100)
        self.assertEqual(send.call_count, 2)
        first = send.call_args_list[0].kwargs["body"]["settings"]
        second = send.call_args_list[1].kwargs["body"]["settings"]
        self.assertEqual(first["sort"], {"ascending": True})
        self.assertEqual(second["cursor"]["nmID"], 100)
        self.assertEqual(second["cursor"]["updatedAt"], "2026-12-01T10:00:00Z")

    def test_partial_or_repeated_full_page_never_returns_snapshot(self):
        client = WBClient("synthetic")
        bad = self.page(100)
        bad["cursor"].pop("updatedAt")
        mismatch = self.page(20)
        mismatch["cursor"]["total"] = 100
        for pages in ([bad], [mismatch], [self.page(100), self.page(100)],
                      [self.page(100), self.page(1)]):
            with self.subTest(pages=len(pages)), patch.object(client, "_request_to", side_effect=pages):
                with self.assertRaises(WBApiError):
                    client.get_product_cards()


@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
                   SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True)
# Preserve the legacy transport contract; resumable/shared mode has separate acceptance tests.
@override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=False, SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
class CardRefreshTests(TestCase):
    def setUp(self):
        self.policy = OwnerOperationsSettings.runtime()
        self.policy.wb_card_refresh_minutes = 1440
        self.policy.save(update_fields=["wb_card_refresh_minutes"])
        self.user = User.objects.create_user("card-cache-user", password="test")
        self.account = GuardAccount.objects.create(user=self.user, marketplace="wb",
            token_ciphertext="synthetic", enabled=True, check_requested=True,
            initial_sync_completed_at=timezone.now(), wb_cards_refreshed_at=timezone.now())
        self.product = Product.objects.create(account=self.account, nm_id=7, title="Existing",
            photo_url="https://example.test/old.jpg", current_discount=5)
        self.cards = [{"nmID":7, "title":"Updated", "photos":[{"big":"https://example.test/new.jpg"}]}]
        self.goods = [{"nmID":7, "discount":17, "sizes":[{"price":100, "discountedPrice":83}]}]

    def run_check(self, *, card_error=None):
        with patch("guard.monitor.decrypt_token", return_value="synthetic"), \
                patch("guard.monitor.WBClient") as factory:
            wb = factory.return_value
            wb.get_products.return_value = self.goods
            wb.get_product_cards.return_value = self.cards
            if card_error is not None:
                wb.get_product_cards.side_effect = card_error
            check_account(self.account)
            return wb

    def test_fresh_card_cache_does_not_skip_price_work(self):
        wb = self.run_check()
        wb.get_products.assert_called_once()
        wb.get_product_cards.assert_not_called()
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_discount, 17)
        self.assertEqual(self.product.title, "Existing")

    def test_due_cards_run_after_price_and_persist_new_freshness(self):
        old = timezone.now()-timedelta(days=2)
        GuardAccount.objects.filter(pk=self.account.pk).update(wb_cards_refreshed_at=old)
        self.account.refresh_from_db()
        wb = self.run_check()
        names = [c[0] for c in wb.method_calls]
        self.assertLess(names.index("get_products"), names.index("get_product_cards"))
        self.product.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(self.product.title, "Updated")
        self.assertGreater(self.account.wb_cards_refreshed_at, old)
        self.assertIsNone(self.account.wb_cards_retry_at)

    def test_metadata_429_preserves_price_and_backoff(self):
        old = timezone.now()-timedelta(days=2)
        GuardAccount.objects.filter(pk=self.account.pk).update(wb_cards_refreshed_at=old)
        self.account.refresh_from_db()
        self.run_check(card_error=WBApiError("429", 429, 7200))
        self.account.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_discount, 17)
        self.assertEqual(self.product.title, "Existing")
        self.assertEqual(self.account.wb_cards_refreshed_at, old)
        self.assertGreater(self.account.wb_cards_retry_at, timezone.now()+timedelta(minutes=119))
        wb = self.run_check()
        wb.get_products.assert_called_once()
        wb.get_product_cards.assert_not_called()

    def test_initial_import_still_requires_cards_even_if_timestamp_fresh(self):
        self.account.initial_sync_completed_at = None
        self.account.save(update_fields=["initial_sync_completed_at"])
        with self.assertRaises(WBApiError):
            self.run_check(card_error=WBApiError("content down", 503))

    def test_zero_preserves_existing_card_order(self):
        self.policy.wb_card_refresh_minutes = 0
        self.policy.save(update_fields=["wb_card_refresh_minutes"])
        wb = self.run_check()
        names = [c[0] for c in wb.method_calls]
        self.assertLess(names.index("get_product_cards"), names.index("get_products"))
