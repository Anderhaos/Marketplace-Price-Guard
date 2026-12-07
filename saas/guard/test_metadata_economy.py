"""Synthetic safe metadata advancement in the established price scheduler."""
from datetime import timedelta
from unittest.mock import Mock, patch
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from billing.models import OwnerOperationsSettings
from billing.api_usage import is_optional_request
from .models import GuardAccount, Product, WBCardScan
from .monitor import check_account, _optional_cards
from .wb import WBApiError, WBLocalRateDeferred, WBBudgetDeferred
from .test_onboarding_trial import token_for
from .store_identity import wb_identity
from .test_wb_inventory_scan import goods

@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,SAAS_WB_SHARED_PRICE_GATE_READY=True)
class MetadataEconomyTests(TestCase):
    def setUp(self):
        now=timezone.now()
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={
            "guard_checks_enabled":True,"wb_card_refresh_minutes":360})
        self.token=token_for(kind=1)
        self.account=GuardAccount.objects.create(user=User.objects.create_user("metadata-economy"),
            marketplace="wb",token_ciphertext="synthetic",external_store_identity=wb_identity(self.token),
            enabled=True,check_requested=True,default_allowed_discount=99,
            initial_sync_completed_at=now-timedelta(days=2),
            wb_cards_refreshed_at=now-timedelta(days=1),last_check_at=now-timedelta(days=1))
        self.wb=Mock()
    def advance(self):
        self.account.refresh_from_db()
        with patch("guard.monitor.decrypt_token",return_value=self.token),patch("guard.monitor.WBClient",return_value=self.wb):
            return check_account(self.account)
    def test_large_price_scan_advances_one_optional_card_page_before_completion(self):
        self.wb.get_product_page.side_effect=[(goods(1,1000),1000),(goods(1001,1000),2000),(goods(2001,1),None)]
        def cards(cursor):
            self.assertTrue(is_optional_request("https://content-api.wildberries.ru","POST","/content/v2/get/cards/list",{}))
            if not cursor:
                return ([{"nmID":i,"title":"New"} for i in range(1,101)],{"updatedAt":"2026-01-01","nmID":100})
            return ([{"nmID":101,"title":"New"}],None)
        self.wb.get_product_card_page.side_effect=cards
        self.assertEqual(self.advance(),"inventory_pending")
        self.assertEqual(WBCardScan.objects.get(account=self.account).count,100)
        self.assertEqual(self.wb.get_product_card_page.call_count,1)
        self.assertNotEqual(Product.objects.get(account=self.account,nm_id=1).title,"New")
        self.assertEqual(self.advance(),"inventory_pending")
        self.assertTrue(WBCardScan.objects.get(account=self.account).complete)
        self.assertNotEqual(Product.objects.get(account=self.account,nm_id=1).title,"New")
        self.assertEqual(self.advance(),"inventory_monitored")
        self.assertFalse(WBCardScan.objects.filter(account=self.account).exists())
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1).title,"New")
        self.assertEqual(self.wb.get_product_card_page.call_count,2)
        self.wb.submit_discounts.assert_not_called()
    def test_local_and_budget_deferrals_never_invent_provider_cooldown(self):
        kwargs=dict(token_ciphertext=self.account.token_ciphertext,rules_version=self.account.rules_version,resumable=True)
        for error,minimum,maximum in [(WBLocalRateDeferred(1),5,10),(WBBudgetDeferred("synthetic"),3590,3610),
                (WBApiError("synthetic",429,7200),7200,7210)]:
            GuardAccount.objects.filter(pk=self.account.pk).update(wb_cards_retry_at=None)
            with patch("guard.monitor._refresh_cards",side_effect=error):
                _optional_cards(self.account,self.wb,**kwargs)
            self.account.refresh_from_db()
            seconds=(self.account.wb_cards_retry_at-timezone.now()).total_seconds()
            self.assertGreaterEqual(seconds,minimum)
            self.assertLessEqual(seconds,maximum)
    def test_optional_budget_denial_does_not_fail_price_scan(self):
        self.wb.get_product_page.return_value=(goods(1,1),None)
        self.wb.get_product_card_page.side_effect=WBBudgetDeferred("synthetic")
        self.assertEqual(self.advance(),"inventory_monitored")
        self.assertTrue(Product.objects.filter(account=self.account,nm_id=1).exists())
        self.account.refresh_from_db()
        self.assertIsNotNone(self.account.wb_cards_retry_at)
        self.wb.submit_discounts.assert_not_called()
