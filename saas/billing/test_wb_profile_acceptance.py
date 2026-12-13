"""Evidence, targeted edit cadence and new priced API shapes."""
from datetime import timedelta
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase,SimpleTestCase,TransactionTestCase,override_settings
from django.utils import timezone
from uuid import uuid4

from .models import MarketplaceAPIAttempt,OwnerWBServiceSecret,WBRateWindow
from .api_usage import Scope
from .wb_rate_gate import profile_evidence,signed_profile_ready,reserve,PRICE_HOST,PROMO_HOST,PRICE_INTERVAL,PROMO_INTERVAL,SIGNED_PRICE_INTERVAL
from .api_budget import _max_units,package_bound
from .test_api_scenario import RULES
from guard.models import GuardAccount,Upload
from guard.views import _scheduled_wb_due,_scheduled_wb_edit_due
from guard.test_onboarding_trial import token_for
from guard.store_identity import wb_identity


@override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class VerifiedProfileTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        self.scope=Scope(1,2,"a"*64)
        self.other=Scope(3,4,"b"*64)
        self.config=OwnerWBServiceSecret.objects.create(pk=1,enabled=True,encrypted_secret="synthetic")
        self.now=timezone.now()

    def sample(self,group="prices",*,scope=None,limit=5,remaining=3,at=None,signed=True):
        return MarketplaceAPIAttempt.objects.create(request_id=uuid4(),marketplace="wb",method="GET",
            endpoint=("discounts-prices-api:/api/v2/list/goods/filter" if group=="prices" else
                "dp-calendar-api:/api/v1/calendar/promotions"),started_at=at or self.now,
            finished_at=at or self.now,provider_store_key=(scope or self.scope).provider_identity,
            customer_id=(scope or self.scope).customer_id,store_id=(scope or self.scope).store_id,
            signed=signed,status=200,outcome="ok",wb_rate_headers={"x-ratelimit-limit":limit,"x-ratelimit-remaining":remaining})

    def test_per_store_group_and_actual_signing_fences(self):
        self.assertFalse(profile_evidence(self.scope,"prices",now=self.now))
        self.sample(signed=False)
        sample=self.sample()
        MarketplaceAPIAttempt.objects.filter(pk=sample.pk).update(endpoint="discounts-prices-api:/ping")
        self.assertFalse(profile_evidence(self.scope,"prices",now=self.now))
        self.sample()
        self.assertTrue(profile_evidence(self.scope,"prices",now=self.now))
        self.assertFalse(profile_evidence(self.other,"prices",now=self.now))
        self.assertFalse(profile_evidence(self.scope,"calendar",now=self.now))
        with patch("billing.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}):
            self.assertTrue(signed_profile_ready(token_for(kind=1),self.scope))
            self.assertFalse(signed_profile_ready(token_for(kind=1),self.scope,group="calendar"))
        first=reserve("base",PRICE_HOST,"GET","/api/v2/list/goods/filter",self.scope,signed=True,now=self.now,track_response=False)
        self.assertEqual(first.interval,SIGNED_PRICE_INTERVAL)
        second=reserve("base",PROMO_HOST,"GET","/api/v1/calendar/promotions",self.scope,signed=True,now=self.now,track_response=False)
        self.assertEqual(second.interval,PROMO_INTERVAL)
        self.sample("calendar")
        self.assertTrue(profile_evidence(self.scope,"calendar",now=self.now))
        later=self.now+PROMO_INTERVAL
        third=reserve("base",PROMO_HOST,"GET","/api/v1/calendar/promotions",self.scope,signed=True,now=later,track_response=False)
        self.assertEqual(third.interval,SIGNED_PRICE_INTERVAL)

    @override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
        SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False)
    def test_scheduler_uses_current_numeric_profile_not_secret_alone(self):
        from .api_usage import scope_for
        from .models import OwnerOperationsSettings
        from guard.monitor import run_due_checks
        from guard.models import Product
        from guard.test_wb_inventory_scan import goods
        from unittest.mock import Mock
        user=User.objects.create_user("profile-cadence")
        tok=token_for(kind=1)
        account=GuardAccount.objects.create(user=user,marketplace="wb",
            token_ciphertext="synthetic",external_store_identity=wb_identity(tok),
            enabled=True,interval_minutes=10,default_allowed_discount=25,
            initial_sync_completed_at=self.now-timedelta(hours=1),
            last_check_at=self.now-timedelta(hours=1),next_check_at=self.now,
            wb_cards_refreshed_at=self.now)
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={
            "guard_checks_enabled":True,"wb_card_refresh_minutes":360})
        scope=scope_for(account)
        self.sample(scope=scope)
        wb=Mock()
        wb.get_product_page.return_value=(goods(1,2),None)
        with patch("guard.monitor.decrypt_token",return_value=tok),patch(
                "guard.monitor.WBClient",return_value=wb),patch(
                "billing.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}):
            self.assertTrue(signed_profile_ready(tok,scope))
            self.assertEqual(run_due_checks(),1)
            account.refresh_from_db()
            self.assertEqual(account.next_check_at-account.last_check_at,timedelta(minutes=10))
            self.assertEqual(Product.objects.filter(account=account,active=True).count(),2)
            self.sample(scope=scope,limit=1,remaining=0,at=timezone.now())
            self.assertFalse(signed_profile_ready(tok,scope))
            # Advance simulated scheduling only: no real request or cooldown bypass.
            GuardAccount.objects.filter(pk=account.pk).update(next_check_at=timezone.now())
            self.assertEqual(run_due_checks(),1)
            account.refresh_from_db()
            self.assertEqual(account.next_check_at-account.last_check_at,PRICE_INTERVAL)
        wb.submit_discounts.assert_not_called()

    def test_numeric_evidence_does_not_activate_staged_profile(self):
        self.sample()
        tok = token_for(kind=1)
        with patch("billing.wb_service_secret.header_for",
                   return_value={"X-Client-Secret":"synthetic"}):
            self.assertTrue(signed_profile_ready(tok,self.scope))
            for shared,signed in ((False,False),(True,False),(False,True)):
                with self.settings(SAAS_WB_SHARED_PRICE_GATE_READY=shared,
                                   SAAS_WB_SIGNED_PRICE_PROFILE_READY=signed):
                    self.assertFalse(signed_profile_ready(tok,self.scope))
        self.assertTrue(profile_evidence(self.scope,"prices",now=self.now))

    def test_lower_header_and_rotation_invalidate_old_evidence(self):
        self.sample()
        self.assertTrue(profile_evidence(self.scope,"prices",now=self.now))
        later=self.now+timedelta(seconds=1)
        self.sample(limit=1,remaining=0,at=later)
        self.assertFalse(profile_evidence(self.scope,"prices",now=later))
        later+=timedelta(seconds=1)
        self.sample(at=later)
        self.assertTrue(profile_evidence(self.scope,"prices",now=later))
        OwnerWBServiceSecret.objects.filter(pk=1).update(updated_at=later+timedelta(seconds=1))
        self.assertFalse(profile_evidence(self.scope,"prices",now=later+timedelta(seconds=2)))
        self.assertFalse(profile_evidence(self.scope,"prices",now=later+timedelta(days=2)))


@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class FastEditCadenceTests(TestCase):
    def test_explicit_targeted_job_can_preempt_periodic_due_but_not_pauses(self):
        now=timezone.now()
        user=User.objects.create_user("fast-edit")
        tok=token_for(kind=1)
        account=GuardAccount.objects.create(user=user,marketplace="wb",token_ciphertext="synthetic",
            external_store_identity=wb_identity(tok),last_check_at=now,next_check_at=now+timedelta(minutes=10))
        with patch("guard.views.decrypt_token",return_value=tok),patch(
                "guard.views._account_token_type",return_value="base"),patch(
                "guard.views.signed_profile_ready",return_value=True):
            self.assertEqual(_scheduled_wb_due(account,now),account.next_check_at)
            self.assertEqual(_scheduled_wb_edit_due(account,now),now)
            account.last_error="HTTP 429"
            self.assertEqual(_scheduled_wb_edit_due(account,now),account.next_check_at)
            account.last_error=""
            Upload.objects.create(account=account,upload_id=1,status="pending")
            self.assertEqual(_scheduled_wb_edit_due(account,now),account.next_check_at)
        with patch("guard.views._account_token_type",return_value="base"),patch(
                "guard.views.decrypt_token",return_value=tok),patch("guard.views.signed_profile_ready",return_value=False):
            self.assertEqual(_scheduled_wb_edit_due(account,now),now+PRICE_INTERVAL)


class StandardBudgetShapeTests(SimpleTestCase):
    def test_new_price_read_shapes_have_finite_bounds(self):
        rule=dict(RULES[0])
        for method,path,selector,body,params,units in [
            ("POST","/api/v2/list/goods/filter","$.data.listGoods[*]",{"nmList":[1,2]},None,2),
            ("GET","/api/v2/list/goods/size/nm","$.data.listGoods[*]",None,{"nmID":1,"limit":1000},1000),
            ("GET","/api/v2/quarantine/goods","$.data.quarantineGoods[*]",None,{"limit":1000,"offset":0},1000),
        ]:
            with self.subTest(path=path):
                selected=dict(rule,selector=selector)
                self.assertEqual(_max_units(selected,method,path,body,params),units)
                self.assertEqual(package_bound(selected,units),77)
        self.assertIsNone(_max_units(rule,"POST","/api/v2/list/goods/filter",{"nmList":[1,1]},None))
        self.assertIsNone(_max_units(rule,"POST","/api/v2/list/goods/filter",{"nmList":[True]},None))
        self.assertIsNone(_max_units(rule,"GET","/api/v2/list/goods/size/nm",None,{"limit":1001}))
