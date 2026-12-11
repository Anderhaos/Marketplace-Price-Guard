"""Synthetic acceptance of the Standard queue, catalog sizes and profile fences."""
from datetime import timedelta
from unittest.mock import Mock,patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase,TransactionTestCase,override_settings
from django.utils import timezone

from billing.models import AccessGrant,OwnerTariffOffer,WBRateWindow
from billing.api_usage import Scope
from billing import wb_rate_gate
from .models import GuardAccount,Product,Upload,WBInventoryScan
from .monitor import run_due_checks
from .test_onboarding_trial import token_for
from .test_wb_inventory_scan import goods
from .wb_inventory_scan import advance,publish_initial_snapshot
from .wb import WBApiError


@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False)
class CatalogScaleTests(TestCase):
    def test_multi_store_catalog_50_to_10000_products(self):
        user=User.objects.create_user("scale-seller")
        second=User.objects.create_user("scale-second")
        total=0
        for index,size in enumerate((50,100,500,1000,10000)):
            with self.subTest(size=size):
                account=GuardAccount.objects.create(user=user if index%2==0 else second,
                    marketplace="wb",token_ciphertext="synthetic",check_requested=True)
                wb=Mock()
                def page(offset):
                    length=min(1000,max(0,size-offset))
                    return goods(offset+1,length),(offset+1000 if length==1000 else None)
                wb.get_product_page.side_effect=page
                for _ in range(size//1000+1):
                    result=advance(account,wb)
                self.assertTrue(result.complete)
                self.assertEqual(result.count,size)
                self.assertEqual(wb.get_product_page.call_count,size//1000+1)
                self.assertFalse(Product.objects.filter(account=account).exists())
                self.assertEqual(publish_initial_snapshot(account,result.generation,{}),size)
                self.assertEqual(Product.objects.filter(account=account,active=True).count(),size)
                self.assertFalse(WBInventoryScan.objects.filter(account=account).exists())
                wb.submit_discounts.assert_not_called()
                total+=size
        self.assertEqual(Product.objects.count(),total)


@override_settings(SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,
    SAAS_WB_SHARED_PRICE_GATE_READY=False)
class QueueTests(TestCase):
    def setUp(self):
        self.now=timezone.now()
        self.user=User.objects.create_user("queue-allowed")
        AccessGrant.objects.create(user=self.user,source="admin",source_ref="queue-allowed",
            plan="standard",ends_at=self.now+timedelta(days=1))

    def store(self,user=None,minutes=1,**kwargs):
        return GuardAccount.objects.create(user=user or self.user,marketplace="wb",
            token_ciphertext="synthetic",enabled=True,next_check_at=self.now-timedelta(minutes=minutes),
            initial_sync_completed_at=self.now-timedelta(days=1),**kwargs)

    def test_urgent_and_oldest_due_lanes_both_progress(self):
        ordinary=[self.store(minutes=30) for _ in range(12)]
        urgent=[self.store(minutes=1) for _ in range(12)]
        for account in urgent:
            Upload.objects.create(account=account,upload_id=100,status="pending")
        with patch("guard.monitor.decrypt_token",return_value=token_for(kind=1)), \
                patch("guard.monitor.check_account",return_value="inventory_monitored") as checker:
            self.assertEqual(run_due_checks(),20)
        seen=[call.args[0].pk for call in checker.call_args_list]
        self.assertEqual(seen[:10],[a.pk for a in urgent[:10]])
        self.assertEqual(seen[10:],[a.pk for a in ordinary[:10]])

    def test_active_plan_without_guard_does_not_starve_valid_store(self):
        other=User.objects.create_user("queue-denied")
        OwnerTariffOffer.objects.create(slug="smart",name="Smart",price_kopeks=99000,
            enabled=False,features=[])
        AccessGrant.objects.create(user=other,source="admin",source_ref="queue-denied",
            plan="smart",ends_at=self.now+timedelta(days=1))
        for _ in range(25):
            self.store(user=other,minutes=120)
        valid=self.store()
        with patch("guard.monitor.decrypt_token",return_value=token_for(kind=1)), \
                patch("guard.monitor.check_account",return_value=False) as checker:
            self.assertEqual(run_due_checks(),1)
        self.assertEqual(checker.call_args.args[0].pk,valid.pk)

    def test_error_does_not_update_last_success_or_repeat_incident(self):
        before=self.now-timedelta(hours=3)
        account=self.store(last_check_at=before)
        with patch("guard.monitor.decrypt_token",return_value=token_for(kind=1)), \
                patch("guard.monitor.check_account",side_effect=WBApiError("synthetic",429,7200)):
            self.assertEqual(run_due_checks(),1)
            account.refresh_from_db()
            self.assertEqual(account.last_check_at,before)
            self.assertGreater(account.next_check_at,self.now+timedelta(hours=1))
            GuardAccount.objects.filter(pk=account.pk).update(next_check_at=timezone.now())
            self.assertEqual(run_due_checks(),1)
        self.assertEqual(account.events.filter(kind="error").count(),1)

    @override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
    def test_verified_profile_shortens_only_continuation(self):
        account=self.store(external_store_identity="a"*64)
        with patch("guard.monitor.decrypt_token",return_value=token_for(kind=1)), \
                patch("billing.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}), \
                patch("billing.wb_rate_gate.profile_evidence",return_value=True), \
                patch("guard.monitor.check_account",return_value="inventory_pending"):
            self.assertEqual(run_due_checks(),1)
        account.refresh_from_db()
        self.assertLess(account.next_check_at,timezone.now()+timedelta(seconds=10))
        GuardAccount.objects.filter(pk=account.pk).update(next_check_at=timezone.now())
        with patch("guard.monitor.decrypt_token",return_value=token_for(kind=1)), \
                patch("billing.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}), \
                patch("billing.wb_rate_gate.profile_evidence",return_value=True), \
                patch("guard.monitor.check_account",return_value="inventory_monitored"):
            self.assertEqual(run_due_checks(),1)
        account.refresh_from_db()
        self.assertGreater(account.next_check_at,timezone.now()+timedelta(minutes=5))


@override_settings(SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class ExtraRateGroupTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def test_content_and_calendar_windows_are_separate_and_shared(self):
        now=timezone.now()
        a=Scope(1,2,"a"*64)
        b=Scope(3,4,"b"*64)
        content=wb_rate_gate.reserve("base",wb_rate_gate.CONTENT_HOST,"POST",
            "/content/v2/get/cards/list",a,signed=True,now=now)
        calendar=wb_rate_gate.reserve("base",wb_rate_gate.PROMO_HOST,"GET",
            "/api/v1/calendar/promotions",a,signed=True,now=now)
        self.assertNotEqual(content.service_key,calendar.service_key)
        with self.assertRaises(wb_rate_gate.RateDeferred):
            wb_rate_gate.reserve("base",wb_rate_gate.PROMO_HOST,"GET",
                "/api/v1/calendar/promotions/details",b,signed=True,now=now)
        wb_rate_gate.observe(content,200,{},now=now)
        wb_rate_gate.observe(calendar,429,{"X-Ratelimit-Retry":"7200"},now=now)
        wb_rate_gate.reserve("base",wb_rate_gate.CONTENT_HOST,"POST",
            "/content/v2/get/cards/list",b,signed=True,now=now+timedelta(seconds=2))
        with self.assertRaises(wb_rate_gate.RateDeferred):
            wb_rate_gate.reserve("base",wb_rate_gate.PROMO_HOST,"GET",
                "/api/v1/calendar/promotions/nomenclatures",b,signed=True,now=now+timedelta(hours=1))
