from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import GuardAccount, Product, WBInventoryScan, WBInventoryScanItem
from .wb import WBApiError
from .wb_inventory_scan import advance, complete_snapshot, purge_expired_scans


def goods(start, count):
    return [{"nmID": i, "discount": 10, "vendorCode": f"sku-{i}",
             "sizes": [{"price": 100, "discountedPrice": 90}],
             "currencyIsoCode4217": "RUB",
             "ignored_payload": "must not be persisted"}
            for i in range(start, start + count)]


@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
                   SAAS_WB_NETWORK_ENABLED=True)
class InventoryScanTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("scan-user", password="test")
        self.account = GuardAccount.objects.create(user=self.user, marketplace="wb",
            token_ciphertext="synthetic", enabled=True, check_requested=True)
        self.product = Product.objects.create(account=self.account, nm_id=999999, current_discount=5)
        self.client_api = Mock()

    def test_partial_resume_complete_keeps_original_timestamps_and_products(self):
        self.client_api.get_product_page.return_value = (goods(1,1000),1000)
        first = advance(self.account,self.client_api)
        self.assertFalse(first.complete)
        self.assertEqual(first.count,1000)
        with self.assertRaises(WBApiError):
            complete_snapshot(self.account,first.generation)
        self.product.refresh_from_db()
        self.assertTrue(self.product.active)
        self.assertEqual(self.product.current_discount,5)
        old = timezone.now()-timedelta(minutes=16)
        WBInventoryScanItem.objects.filter(scan__generation=first.generation).update(observed_at=old)
        self.client_api.get_product_page.return_value = (goods(1001,500),None)
        second = advance(GuardAccount.objects.get(pk=self.account.pk),self.client_api)
        self.assertTrue(second.complete)
        self.assertEqual(second.generation,first.generation)
        self.assertEqual(second.count,1500)
        self.assertEqual([c.args[0] for c in self.client_api.get_product_page.call_args_list],[0,1000])
        rows = complete_snapshot(self.account,second.generation)
        self.assertEqual(len(rows),1500)
        self.assertEqual(rows[0]["observed_at"],old)
        self.assertGreater(rows[-1]["observed_at"],old)
        self.assertEqual(rows[0]["price"],Decimal("100.00"))
        self.assertNotIn("ignored_payload",rows[0])
        self.assertEqual(Product.objects.filter(account=self.account).count(),1)
        # Re-reading completed state does not consume another quota slot.
        advance(self.account,self.client_api)
        self.assertEqual(self.client_api.get_product_page.call_count,2)

    def test_provider_failure_preserves_next_offset(self):
        self.client_api.get_product_page.return_value = (goods(1,1000),1000)
        first = advance(self.account,self.client_api)
        self.client_api.get_product_page.side_effect = WBApiError("429",429,7200)
        with self.assertRaises(WBApiError):
            advance(self.account,self.client_api)
        scan = WBInventoryScan.objects.get(account=self.account)
        self.assertEqual(scan.next_offset,1000)
        self.assertEqual(scan.items.count(),1000)
        self.assertEqual(scan.generation,first.generation)
        self.assertFalse(scan.complete)

    def test_duplicate_offset_drift_restarts_without_false_deletion(self):
        self.client_api.get_product_page.return_value = (goods(1,1000),1000)
        advance(self.account,self.client_api)
        self.client_api.get_product_page.return_value = (goods(1000,2),None)
        with self.assertRaises(WBApiError):
            advance(self.account,self.client_api)
        self.assertFalse(WBInventoryScan.objects.filter(account=self.account).exists())
        self.product.refresh_from_db()
        self.assertTrue(self.product.active)

    def test_invalid_page_cannot_be_published(self):
        for page, offset in [([{"nmID":1,"discount":None}],None),
                             ([{"nmID":1,"discount":-1}],None),
                             ([{"nmID":1,"discount":10,"sizes":[{"price":"NaN"}]}],None),
                             ([{"nmID":1,"discount":10,"sizes":[{"price":"999999999999.999"}]}],None),
                             (goods(1,1),1000)]:
            with self.subTest(page=page):
                self.client_api.get_product_page.return_value=(page,offset)
                with self.assertRaises(WBApiError):
                    advance(self.account,self.client_api)
                self.assertEqual(WBInventoryScanItem.objects.count(),0)
                self.assertFalse(WBInventoryScan.objects.get(account=self.account).complete)

    def test_changed_rules_fence_late_network_response(self):
        def changed(offset):
            GuardAccount.objects.filter(pk=self.account.pk).update(rules_version=1)
            return goods(1,1),None
        self.client_api.get_product_page.side_effect=changed
        with self.assertRaises(WBApiError):
            advance(self.account,self.client_api)
        self.assertFalse(WBInventoryScanItem.objects.exists())
        self.account.refresh_from_db()
        self.client_api.get_product_page.side_effect=None
        self.client_api.get_product_page.return_value=(goods(2,1),None)
        result=advance(self.account,self.client_api)
        self.assertTrue(result.complete)
        self.assertEqual(complete_snapshot(self.account,result.generation)[0]["nm_id"],2)

    def test_cross_store_generation_rejected(self):
        self.client_api.get_product_page.return_value=(goods(1,1),None)
        result=advance(self.account,self.client_api)
        other=GuardAccount.objects.create(user=self.user, marketplace="wb", token_ciphertext="other",enabled=True)
        with self.assertRaises(WBApiError):
            complete_snapshot(other,result.generation)

    def test_expired_scan_cleanup_and_restart(self):
        self.client_api.get_product_page.return_value=(goods(1,1000),1000)
        first=advance(self.account,self.client_api)
        WBInventoryScan.objects.filter(account=self.account).update(updated_at=timezone.now()-timedelta(hours=7))
        self.assertEqual(purge_expired_scans(),1)
        self.assertFalse(WBInventoryScanItem.objects.exists())
        self.client_api.get_product_page.return_value=([],None)
        second=advance(self.account,self.client_api)
        self.assertNotEqual(first.generation,second.generation)
        self.assertEqual(second.count,0)
        self.assertTrue(second.complete)
        self.assertEqual(self.client_api.get_product_page.call_args.args[0],0)


@override_settings(SAAS_ACCESS_ENFORCED=True, SAAS_PIN_AUTH_ENABLED=True,
                   SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                   SAAS_WB_SHARED_PRICE_GATE_READY=True)
class InitialResumableImportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("resumable-first", password="test")
        self.account = GuardAccount.objects.create(user=self.user, marketplace="wb",
            token_ciphertext="synthetic", external_store_identity="a"*64,
            enabled=False, check_requested=True)

    def cycle(self, wb):
        from .monitor import run_due_checks
        from .test_onboarding_trial import token_for
        GuardAccount.objects.filter(pk=self.account.pk).update(next_check_at=timezone.now())
        with patch("guard.monitor.decrypt_token", return_value=token_for(kind=1)), \
                patch("guard.monitor.WBClient", return_value=wb):
            self.assertEqual(run_due_checks(), 1)
        self.account.refresh_from_db()

    def test_partial_does_not_unlock_and_complete_import_preserves_page_times(self):
        from billing.models import AccessGrant
        wb = Mock()
        wb.get_product_page.side_effect = [(goods(1,1000),1000),(goods(1001,2),None)]
        wb.get_product_card_page.return_value = ([{"nmID":1,"title":"First"},{"nmID":1002,"title":"Last"}],None)
        self.cycle(wb)
        self.assertIsNone(self.account.initial_sync_completed_at)
        self.assertIsNone(self.account.last_check_at)
        self.assertTrue(self.account.check_requested)
        self.assertFalse(Product.objects.filter(account=self.account).exists())
        wb.get_product_card_page.assert_not_called()
        observed = timezone.now()-timedelta(minutes=16)
        WBInventoryScanItem.objects.filter(scan__account=self.account).update(observed_at=observed)
        self.cycle(wb)
        self.assertIsNotNone(self.account.initial_sync_completed_at)
        self.assertEqual(Product.objects.filter(account=self.account).count(),1002)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1).checked_at,observed)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1002).title,"Last")
        self.assertFalse(WBInventoryScan.objects.filter(account=self.account).exists())
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())
        wb.submit_discounts.assert_not_called()

    def test_reconnect_keeps_cached_catalog_until_full_read_and_never_resumes_guard(self):
        from billing.models import AccessGrant
        AccessGrant.objects.create(user=self.user,source="admin",source_ref="reconnect",
            plan="standard",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        self.account.wb_reconnecting=True
        self.account.save(update_fields=["wb_reconnecting"])
        Product.objects.create(account=self.account,nm_id=1,price=75,allowed_discount_override=17)
        wb=Mock()
        wb.get_product_page.return_value=(goods(1,2),None)
        wb.get_product_card_page.side_effect=[WBApiError("content down",503),([{"nmID":1,"title":"Updated"}],None)]
        self.cycle(wb)
        self.assertTrue(self.account.wb_reconnecting)
        self.assertIsNone(self.account.initial_sync_completed_at)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1).price,75)
        self.cycle(wb)
        self.assertFalse(self.account.wb_reconnecting)
        self.assertIsNotNone(self.account.initial_sync_completed_at)
        self.assertFalse(self.account.enabled)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1).allowed_discount_override,17)
        wb.submit_discounts.assert_not_called()
        wb.get_product_page.assert_called_once_with(0)

    def test_complete_prices_reused_after_card_failure(self):
        wb=Mock()
        wb.get_product_page.return_value=(goods(1,2),None)
        wb.get_product_card_page.side_effect=[WBApiError("content down",503),([],None)]
        self.cycle(wb)
        self.assertIsNone(self.account.initial_sync_completed_at)
        self.assertTrue(WBInventoryScan.objects.get(account=self.account).complete)
        self.assertFalse(Product.objects.filter(account=self.account).exists())
        self.cycle(wb)
        self.assertIsNotNone(self.account.initial_sync_completed_at)
        self.assertEqual(Product.objects.filter(account=self.account).count(),2)
        wb.get_product_page.assert_called_once_with(0)
        wb.submit_discounts.assert_not_called()
