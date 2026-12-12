from datetime import timedelta
from unittest.mock import patch
from itertools import islice
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import OwnerOperationsSettings, OwnerTariffOffer, OwnerTariffLimitRevision, OwnerTariffLimitSelection
from billing.api_usage import is_optional_request
from .models import GuardAccount, Product, Upload, PromotionSnapshot
from .monitor import _due_candidates,run_due_checks
from .promotion_sync import refresh_one
from .price_freshness import annotate_prices
from .test_onboarding_trial import token_for
from .wb import WBApiError, WBLocalRateDeferred,WBBudgetDeferred

@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False)
class FairFreshnessTests(TestCase):
    def setUp(self):
        self.now=timezone.now()
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True})
        self.user=User.objects.create_user("fair-customer")
    def store(self,user=None,**kw):
        return GuardAccount.objects.create(user=user or self.user,marketplace="wb",
            token_ciphertext="opaque",**{"enabled":True,"next_check_at":self.now-timedelta(minutes=1),**kw})
    def test_due_lanes_interleave_legacy_multistore_customers(self):
        large=[self.store(next_check_at=self.now-timedelta(hours=2)) for _ in range(25)]
        others=[self.store(User.objects.create_user("fair-"+str(i))) for i in range(15)]
        for a in large[:15]:
            Upload.objects.create(account=a,upload_id=1,status="pending")
        for a in others[:5]:
            Upload.objects.create(account=a,upload_id=1,status="pending")
        future=self.store(next_check_at=self.now+timedelta(days=1))
        locked=self.store(lock_until=self.now+timedelta(minutes=1))
        first=list(islice(_due_candidates(self.now),20))
        self.assertEqual(len({a.pk for a in first}),20)
        self.assertEqual({a.pk for a in first[:6]}, {large[0].pk,*[a.pk for a in others[:5]]})
        self.assertGreaterEqual(len({a.user_id for a in first}),15)
        self.assertNotIn(future.pk,[a.pk for a in first])
        self.assertNotIn(locked.pk,[a.pk for a in first])
    def test_noop_does_not_fake_first_import_or_erase_pending_intent(self):
        account=self.store(initial_sync_completed_at=None,last_check_at=None,last_error="previous failure",
            check_requested=True,apply_requested_ids=[21])
        with patch("guard.monitor.decrypt_token",return_value=token_for(kind=1)),patch("guard.monitor.check_account",return_value=False):
            self.assertEqual(run_due_checks(),1)
        account.refresh_from_db()
        self.assertIsNone(account.last_check_at)
        self.assertIsNone(account.initial_sync_completed_at)
        self.assertEqual(account.last_error,"previous failure")
        self.assertTrue(account.check_requested)
        self.assertEqual(account.apply_requested_ids,[21])
        self.assertIsNone(account.lock_until)
    def test_noop_web_does_not_claim_success(self):
        from .views import _check_now
        account=self.store(last_check_at=None,last_error="previous",check_requested=True,apply_requested_ids=[1])
        with patch("guard.views._account_can_write",return_value=True),patch("guard.views._account_token_type",return_value="personal"),patch(
            "guard.views._scheduled_wb_due",side_effect=lambda a,n:n),patch("guard.views.check_account",return_value=False):
            self.assertIs(_check_now(account),False)
        account.refresh_from_db()
        self.assertIsNone(account.last_check_at)
        self.assertEqual(account.last_error,"previous")
        self.assertEqual(account.apply_requested_ids,[1])
    def test_price_freshness_filter_and_no_cross_tenant_or_network(self):
        account=self.store(initial_sync_completed_at=self.now,interval_minutes=20)
        Product.objects.create(account=account,nm_id=1,price=100,discounted_price=90,checked_at=self.now)
        Product.objects.create(account=account,nm_id=2,price=100,discounted_price=90,checked_at=self.now-timedelta(minutes=21))
        Product.objects.create(account=account,nm_id=3,price=None,checked_at=self.now)
        Product.objects.create(account=account,nm_id=4,price=100,discounted_price=90,checked_at=self.now+timedelta(hours=1))
        Product.objects.create(account=account,nm_id=5,active=False,checked_at=self.now-timedelta(days=1))
        other=self.store(User.objects.create_user("fair-other"))
        Product.objects.create(account=other,nm_id=999,price=100,discounted_price=90,checked_at=self.now-timedelta(days=1))
        self.client.force_login(self.user)
        with patch("guard.views.WBClient") as wb:
            r=self.client.get(reverse("dashboard"),{"filter":"stale"})
            wb.assert_not_called()
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.context["wb_price_freshness"],dict(fresh=1,stale=1,unknown=2,total=4,target_minutes=20,attention=3))
        self.assertEqual({p.nm_id for p in r.context["products"]},{2,3,4})
        self.assertContains(r,'data-price-freshness="stale"')
        self.assertContains(r,'data-price-freshness="unknown"')
        self.assertNotContains(r,"WB 999")
        self.assertContains(r,"Актуальность защиты не подтверждена")
    def test_storewide_stale_is_not_individual_product_failure(self):
        account=self.store(initial_sync_completed_at=self.now,interval_minutes=10)
        Product.objects.create(account=account,nm_id=1,price=100,discounted_price=90,
            checked_at=self.now-timedelta(minutes=11))
        Product.objects.create(account=account,nm_id=2,price=100,discounted_price=90,
            checked_at=self.now-timedelta(minutes=11))
        self.client.force_login(self.user)
        with patch("guard.views.WBClient") as wb:
            r=self.client.get(reverse("dashboard"))
            wb.assert_not_called()
        self.assertTrue(r.context["wb_catalog_stale"])
        self.assertEqual(r.context["wb_price_freshness"]["stale"],2)
        self.assertContains(r,'data-tone="neutral"',count=2)
        self.assertNotContains(r,'data-tone="success"')
        self.assertContains(r,"Проверка задерживается")

    def test_periodic_minutes_distinguishes_target_from_provider_fallback(self):
        from .price_freshness import periodic_minutes
        from .wb_priority import base_choices
        account=self.store(interval_minutes=10)
        self.assertEqual(periodic_minutes(account,token_type="base",signed_fast=True),10)
        self.assertEqual(periodic_minutes(account,token_type="base",signed_fast=False),16)
        self.assertIn(10,base_choices(account))
        account.interval_minutes=60
        self.assertEqual(periodic_minutes(account,token_type="base",signed_fast=False),60)
        self.assertNotIn(10,base_choices(account))

    def test_frequency_edit_reschedules_only_ordinary_periodic_deadline(self):
        from .wb_priority import rescheduled_base_due
        account=self.store(interval_minutes=60,last_check_at=self.now,
            next_check_at=self.now+timedelta(minutes=60))
        with patch("guard.crypto.decrypt_token",return_value=token_for(kind=1)),patch(
                "billing.wb_rate_gate.signed_profile_ready",return_value=True):
            self.assertEqual(rescheduled_base_due(account,30,now=self.now),
                self.now+timedelta(minutes=30))
            account.next_check_at=self.now+timedelta(hours=2)
            self.assertEqual(rescheduled_base_due(account,30,now=self.now),account.next_check_at)
            account.next_check_at=self.now+timedelta(minutes=60)
            Upload.objects.create(account=account,upload_id=1,status="pending")
            self.assertEqual(rescheduled_base_due(account,30,now=self.now),account.next_check_at)

    @override_settings(SAAS_ACCESS_ENFORCED=True)
    def test_target_respects_owner_selected_tariff_interval(self):
        account=self.store(interval_minutes=10)
        offer=OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        rev=OwnerTariffLimitRevision.objects.create(offer=offer,min_price_minutes=45)
        OwnerTariffLimitSelection.objects.create(offer=offer,revision=rev)
        products=[Product(account=account,nm_id=1,price=100,discounted_price=90,checked_at=self.now-timedelta(minutes=40))]
        self.assertEqual(annotate_prices(account,products,now=self.now)["target_minutes"],45)
        self.assertEqual(products[0].price_freshness,"fresh")
    def test_background_calendar_optional_and_deferral_preserves_old_evidence(self):
        account=self.store(initial_sync_completed_at=self.now)
        row=PromotionSnapshot.objects.create(account=account,promotions=[{"id":42}])
        for error,minimum,maximum,text in [
            (WBLocalRateDeferred(1),5,10,"локального"),
            (WBBudgetDeferred("synthetic"),3590,3610,"бюджету"),
            (WBApiError("synthetic",429,7200),7200,7210,"ограничил")]:
            PromotionSnapshot.objects.filter(pk=row.pk).update(next_refresh_at=None,locked_until=None)
            def denied(*a,**kw):
                self.assertTrue(is_optional_request("https://dp-calendar-api.wildberries.ru","GET","/api/v1/calendar/promotions",None))
                raise error
            with patch("guard.promotion_sync.read_token",return_value=token_for(kind=1)),patch(
                "guard.promotion_sync.permitted",return_value=True),patch("guard.promotion_sync.advance_calendar",side_effect=denied):
                self.assertTrue(refresh_one(account))
            row.refresh_from_db()
            self.assertEqual(row.promotions,[{"id":42}])
            self.assertIsNone(row.locked_until)
            self.assertIn(text,row.last_error)
            seconds=(row.next_refresh_at-timezone.now()).total_seconds()
            self.assertGreaterEqual(seconds,minimum)
            self.assertLessEqual(seconds,maximum)

    def test_complete_read_with_no_writes_is_successful_evidence(self):
        account=self.store(initial_sync_completed_at=None,enabled=False,check_requested=True,last_error="old")
        with patch("guard.monitor.decrypt_token",return_value="legacy-fixture"),patch("guard.monitor.WBClient") as wb:
            wb.return_value.get_products.return_value=[]
            wb.return_value.get_product_cards.return_value=[]
            self.assertEqual(run_due_checks(),1)
            wb.return_value.submit_discounts.assert_not_called()
        account.refresh_from_db()
        self.assertIsNotNone(account.last_check_at)
        self.assertIsNotNone(account.initial_sync_completed_at)
        self.assertFalse(account.check_requested)
        self.assertEqual(account.last_error,"")
