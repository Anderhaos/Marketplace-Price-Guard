from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from guard.models import GuardAccount, Product, OzonProduct
from guard.wb import WBClient, WBBudgetDeferred, WBApiError
from guard.integrations import _save_wb_connection
from guard.test_onboarding_trial import token_for
from .api_budget import BudgetDenied, budget_summary
from .api_usage import Scope, attempt
from .marketplace_limits import (check_connection, check_initial_import, lock_customer,
    selected_limits, seller_limits, min_interval, TariffLimitReached)
from .models import (AccessGrant, OwnerTariffOffer, OwnerTariffLimitRevision,
    OwnerTariffLimitSelection, OwnerAPIBudgetPolicy, MarketplaceAPIAttempt)
from .test_api_usage import price_revision, Response, WB, PRICE, token


@override_settings(SAAS_ACCESS_ENFORCED=True, SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
    "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class TariffPolicyTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user("limit-customer",password="test")
        self.owner=User.objects.create_superuser("limit-owner",password="test")
        self.offer = OwnerTariffOffer.objects.create(
            slug="standard", name="Standard", price_kopeks=59900, enabled=True,
        )
        self.url=reverse("nosale_owner_section",args=["economics"])

    def select(self,**kwargs):
        rev=OwnerTariffLimitRevision.objects.create(offer=self.offer,**kwargs)
        OwnerTariffLimitSelection.objects.update_or_create(offer=self.offer,defaults={"revision":rev})
        return rev

    def test_owner_draft_activate_rollback_and_price_grant_unchanged(self):
        before=self.offer.price_kopeks
        grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="limit-grant",
            plan="standard",ends_at=timezone.now()+timedelta(days=3))
        self.client.force_login(self.owner)
        post=dict(_panel="draft-limits",offer="standard",max_stores=1,max_products=100,
            min_price_minutes=45,min_promotion_minutes=120,monthly_api_kopecks=1000)
        self.assertEqual(self.client.post(self.url,post).status_code,302)
        rev=OwnerTariffLimitRevision.objects.get(offer=self.offer)
        self.assertIsNone(selected_limits(self.user.pk))
        data=dict(_panel="activate-limits",offer="standard",limit_revision=rev.pk)
        self.assertEqual(self.client.post(self.url,data).status_code,400)
        self.assertEqual(self.client.post(self.url,{**data,"confirm_limits":"on"}).status_code,302)
        self.assertEqual(selected_limits(self.user.pk).pk,rev.pk)
        self.assertEqual(self.client.post(self.url,dict(_panel="reset-limits",offer="standard",
            confirm_limits="on")).status_code,302)
        self.assertIsNone(selected_limits(self.user.pk))
        self.assertTrue(OwnerTariffLimitRevision.objects.filter(pk=rev.pk).exists())
        self.offer.refresh_from_db()
        grant.refresh_from_db()
        self.assertEqual(self.offer.price_kopeks,before)
        self.assertIsNone(grant.revoked_at)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(self.url,post).status_code,403)

    def test_cross_market_connection_cap_and_existing_rotation(self):
        self.select(max_stores=1)
        oz=GuardAccount.objects.create(user=self.user,marketplace="ozon",token_ciphertext="existing")
        wb=GuardAccount.objects.create(user=self.user,marketplace="wb")
        with transaction.atomic():
            lock_customer(self.user.pk)
            check_connection(self.user.pk,oz)
            with self.assertRaises(TariffLimitReached):
                check_connection(self.user.pk,wb)
        with self.assertRaises(TariffLimitReached):
            _save_wb_connection(wb,"encrypted",token_for(kind=1),"a"*64)
        wb.refresh_from_db()
        self.assertFalse(wb.token_ciphertext)

    def test_initial_catalog_cap_counts_both_markets_and_grandfathers(self):
        self.select(max_products=2,min_price_minutes=45)
        wb=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing",
            initial_sync_completed_at=timezone.now())
        oz=GuardAccount.objects.create(user=self.user,marketplace="ozon",token_ciphertext="new")
        Product.objects.create(account=wb,nm_id=1)
        with transaction.atomic():
            lock_customer(self.user.pk)
            check_initial_import(oz,1)
            with self.assertRaises(TariffLimitReached):
                check_initial_import(oz,2)
            check_initial_import(wb,1000)
        Product.objects.create(account=wb,nm_id=2)
        Product.objects.create(account=wb,nm_id=3)
        self.assertTrue(seller_limits(self.user.pk)["over_products"])
        self.assertEqual(min_interval(wb,"min_price_minutes",16),45)

    def test_budget_owner_confirmation_and_zero_distinct_from_unlimited(self):
        self.client.force_login(self.owner)
        values=dict(_panel="save-budget",enabled="on",service_kopecks=0,
            customer_kopecks="",store_kopecks="",warning_percent=80)
        self.client.post(self.url,values)
        self.assertFalse(OwnerAPIBudgetPolicy.objects.filter(enabled=True).exists())
        self.assertEqual(self.client.post(self.url,{**values,"confirm":"on"}).status_code,302)
        obj=OwnerAPIBudgetPolicy.objects.get(pk=1)
        self.assertTrue(obj.enabled)
        self.assertEqual(obj.service_kopecks,0)
        self.assertIsNone(obj.customer_kopecks)
        self.assertIsNone(obj.store_kopecks)


    def _opening_receipt(self, **kw):
        from uuid import uuid4
        fields = dict(request_id=uuid4(), started_at=timezone.now(), marketplace="wb",
            method="GET", endpoint="discounts-prices-api:/api/v2/list/goods/filter",
            customer_id=self.user.pk, store_id=17, provider_store_key="a"*64,
            classification="paid", revision_id=1, package="price", package_size=1000,
            package_price_kopecks=77, units=1, estimated_max_units=1000, status=200,
            outcome="ok", budget_exposure_kopecks=None)
        fields.update(kw)
        return MarketplaceAPIAttempt.objects.create(**fields)

    def _budget_post(self, **kw):
        data = dict(_panel="save-budget", enabled="on", service_kopecks=1000,
                    customer_kopecks="", store_kopecks="", warning_percent=80,
                    protection_reserve_percent=0, confirm="on")
        data.update(kw)
        return self.client.post(self.url,data,follow=True)

    def test_unreserved_opening_blocks_positive_budget_but_not_explicit_stop(self):
        from django.contrib.admin.models import LogEntry
        self.client.force_login(self.owner)
        receipt = self._opening_receipt()
        before = LogEntry.objects.count()
        response = self._budget_post()
        self.assertContains(response,"начальный учёт WB неполон")
        self.assertFalse(OwnerAPIBudgetPolicy.objects.filter(enabled=True).exists())
        self.assertEqual(LogEntry.objects.count(),before)
        receipt.refresh_from_db()
        self.assertIsNone(receipt.budget_exposure_kopecks)
        response = self._budget_post(service_kopecks=0)
        self.assertEqual(response.status_code,200)
        policy = OwnerAPIBudgetPolicy.objects.get(pk=1)
        self.assertTrue(policy.enabled)
        self.assertEqual(policy.service_kopecks,0)
        self.assertContains(self._budget_post(service_kopecks=1000),"начальный учёт WB неполон")
        policy.refresh_from_db()
        self.assertEqual(policy.service_kopecks,0)

    def test_positive_tariff_cap_cannot_bypass_opening_interlock(self):
        self.client.force_login(self.owner)
        self._opening_receipt()
        revision = OwnerTariffLimitRevision.objects.create(offer=self.offer,
                                                           monthly_api_kopecks=1000)
        data = dict(_panel="activate-limits",offer="standard",limit_revision=revision.pk,
                    confirm_limits="on")
        response = self.client.post(self.url,data,follow=True)
        self.assertContains(response,"начальный учёт WB неполон")
        self.assertFalse(OwnerTariffLimitSelection.objects.filter(offer=self.offer).exists())
        revision = OwnerTariffLimitRevision.objects.create(offer=self.offer,max_stores=2)
        response = self.client.post(self.url,{**data,"limit_revision":revision.pk},follow=True)
        self.assertEqual(response.status_code,200)
        self.assertEqual(OwnerTariffLimitSelection.objects.get(offer=self.offer).revision_id,revision.pk)

    def test_covered_opening_and_headroom_recovery(self):
        self.client.force_login(self.owner)
        self._opening_receipt(budget_exposure_kopecks=77)
        self.assertContains(self._budget_post(service_kopecks=77),"не оставляет запаса")
        self.assertFalse(OwnerAPIBudgetPolicy.objects.filter(enabled=True).exists())
        self._budget_post(service_kopecks=78)
        policy=OwnerAPIBudgetPolicy.objects.get(pk=1)
        self.assertEqual(policy.service_kopecks,78)
        self._opening_receipt()
        self._budget_post(service_kopecks=1000)
        policy.refresh_from_db()
        self.assertEqual(policy.service_kopecks,1000)
        self._budget_post(service_kopecks=1000,emergency_stop="on")
        policy.refresh_from_db()
        self.assertTrue(policy.emergency_stop)
        self.assertContains(self._budget_post(service_kopecks=1000),"начальный учёт WB неполон")
        policy.refresh_from_db()
        self.assertTrue(policy.emergency_stop)
        self._budget_post(enabled="",service_kopecks="")
        policy.refresh_from_db()
        self.assertFalse(policy.enabled)
        self.assertFalse(policy.emergency_stop)


@override_settings(SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True,
                   SAAS_WB_SHARED_PRICE_GATE_READY=False)
class BudgetTransportTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        price_revision()
        self.policy=OwnerAPIBudgetPolicy.objects.create(pk=1,enabled=True,service_kopecks=77)
        self.scope=Scope(101,201)

    def read(self,scope=None):
        return attempt("wb","GET",WB,PRICE,scope=scope or self.scope,params={"limit":1000})

    def test_pending_reservation_prevents_second_request_and_non2xx_releases(self):
        with self.read() as cap:
            with self.assertRaises(BudgetDenied):
                with self.read(Scope(102,202)):
                    self.fail("over budget")
            cap.response(429)
        self.assertEqual(MarketplaceAPIAttempt.objects.get().budget_exposure_kopecks,0)
        with self.read() as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(budget_summary(self.policy)["total"],77)
        with self.assertRaises(BudgetDenied):
            with self.read():
                self.fail("over budget")

    def test_transport_stop_no_network_and_free_ping_allowed(self):
        self.policy.emergency_stop=True
        self.policy.save()
        wb=WBClient(token())
        wb._api_scope=self.scope
        with patch("guard.wb.urlopen",return_value=Response({})) as send:
            with self.assertRaises(WBBudgetDeferred):
                wb.get_product_page()
            send.assert_not_called()
            wb.validate_token(probe_prices=False)
            send.assert_called_once()
        self.assertEqual(MarketplaceAPIAttempt.objects.get().classification,"free")

    def test_unknown_price_and_uncertain_outcome_not_zero(self):
        with self.assertRaises(BudgetDenied):
            with attempt("wb","GET",WB,"/unknown",scope=self.scope):
                self.fail("unknown request")
        with self.assertRaises(URLError):
            with self.read():
                raise URLError("synthetic")
        self.assertEqual(MarketplaceAPIAttempt.objects.get().budget_exposure_kopecks,77)
        self.assertEqual(budget_summary(self.policy)["pending"],1)

    def test_customer_and_store_caps_across_service_scope(self):
        self.policy.service_kopecks=None
        self.policy.customer_kopecks=77
        self.policy.store_kopecks=77
        self.policy.save()
        with self.read() as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        for scope in (Scope(101,202),Scope(102,201)):
            with self.assertRaises(BudgetDenied):
                with self.read(scope):
                    self.fail("scope cap exceeded")
        with self.read(Scope(103,203)) as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(budget_summary(self.policy)["total"],154)

    def test_verified_store_budget_survives_recreated_connection(self):
        self.policy.service_kopecks=None
        self.policy.store_kopecks=77
        self.policy.save()
        with self.read(Scope(101,201,"a"*64)) as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(MarketplaceAPIAttempt.objects.get().provider_store_key,"a"*64)
        with self.assertRaises(BudgetDenied):
            with self.read(Scope(102,202,"a"*64)):
                self.fail("same verified seller must not get a fresh cap")
        with self.read(Scope(101,203,"b"*64)) as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(budget_summary(self.policy)["total"],154)

    def test_concurrent_budget_admits_only_one_paid_attempt(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS=="default":
            self.skipTest("Independent concurrent row locking requires PostgreSQL")
        def worker(n):
            try:
                with self.read(Scope(100+n,200+n)) as cap:
                    cap.response(200,{"data":{"listGoods":[{}]}})
                return True
            except BudgetDenied:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=4) as executor:
            admitted=list(executor.map(worker,range(8)))
        self.assertEqual(sum(admitted),1)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

    @override_settings(SAAS_ACCESS_ENFORCED=True)
    def test_selected_tariff_cap_independent_of_global_budget(self):
        customer = User.objects.create_user("tariff-cap-customer")
        offer = OwnerTariffOffer.objects.create(
            slug="standard", name="Standard", price_kopeks=59900, enabled=True,
        )
        revision = OwnerTariffLimitRevision.objects.create(offer=offer, monthly_api_kopecks=0)
        selection = OwnerTariffLimitSelection.objects.create(offer=offer, revision=revision)
        self.policy.enabled = False
        self.policy.service_kopecks = 0
        self.policy.store_kopecks = 0
        self.policy.customer_kopecks = 0
        self.policy.save()
        scope = Scope(customer.pk, 301)
        with self.assertRaises(BudgetDenied):
            with self.read(scope):
                self.fail("zero tariff cap must stop paid request")
        with attempt("wb", "GET", WB, "/ping", scope=scope) as capture:
            capture.response(200, {})
        selection.revision = OwnerTariffLimitRevision.objects.create(
            offer=offer, monthly_api_kopecks=77,
        )
        selection.save(update_fields=["revision"])
        with self.read(scope) as capture:
            capture.response(200, {"data": {"listGoods": [{}]}})
        with self.assertRaises(BudgetDenied):
            with self.read(scope):
                self.fail("tariff cap must apply without global budget")
        selection.delete()
        with self.read(scope) as capture:
            capture.response(200, {"data": {"listGoods": [{}]}})
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(
            budget_exposure_kopecks=77, customer_id=customer.pk,
        ).count(), 2)
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(
            classification="paid", budget_exposure_kopecks__isnull=True,
            customer_id=customer.pk,
        ).count(), 0)

    def test_disabled_budget_records_exposure_without_enforcing_caps(self):
        self.policy.enabled=False
        self.policy.save()
        for _ in range(2):
            with self.read() as cap:
                cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(list(MarketplaceAPIAttempt.objects.values_list(
            "budget_exposure_kopecks",flat=True)),[77,77])
        self.assertEqual(budget_summary(self.policy)["total"],154)
        self.assertEqual(budget_summary(self.policy)["unreserved"],0)
        # No preflight bound, but the successful response supplies real units.
        with attempt("wb","GET",WB,PRICE,scope=self.scope) as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(MarketplaceAPIAttempt.objects.latest("pk").budget_exposure_kopecks,77)
        self.assertEqual(budget_summary(self.policy)["total"],231)
        with attempt("wb","GET",WB,"/unknown",scope=self.scope) as cap:
            cap.response(200,{})
        self.assertIsNone(MarketplaceAPIAttempt.objects.latest("pk").budget_exposure_kopecks)
        self.assertEqual(budget_summary(self.policy)["unreserved"],1)
        self.policy.enabled=True
        self.policy.save()
        with self.assertRaises(BudgetDenied):
            with self.read():
                self.fail("Prior observation exposure must count against activated cap")
