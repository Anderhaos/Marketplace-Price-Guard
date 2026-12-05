from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io
import json
from unittest.mock import patch
from urllib.error import HTTPError

from django.conf import settings
from django.db import DatabaseError, connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from guard.wb import WBClient, WBApiError, WBLocalRateDeferred
from .api_usage import Scope
from .models import WBRateWindow, MarketplaceAPIAttempt
from .wb_rate_gate import (
    reserve as tracked_reserve, observe, purge_expired, RateDeferred, RateGateUnavailable, PRICE_HOST,
    SIGNED_PRICE_KEY, SIGNED_PRICE_INTERVAL, PRICE_INTERVAL,
)
from .test_api_usage import token, Response


READ = "/api/v2/list/goods/filter"
UPLOAD = "/api/v2/upload/task"
SCOPE = Scope(1, 2, "a"*64)
OTHER = Scope(3, 4, "b"*64)


def reserve(*args, **kwargs):
    return tracked_reserve(*args, track_response=False, **kwargs)


class PageTests(SimpleTestCase):
    def test_bounded_single_page_continuation(self):
        client = WBClient("synthetic")
        with patch.object(client, "_request", return_value={"data":{"listGoods":[{"nmID":1}]*1000}}) as send:
            page, continuation = client.get_product_page(2000)
            self.assertEqual(len(page), 1000)
            self.assertEqual(continuation, 3000)
            send.assert_called_once_with("GET", READ, {"limit":1000,"offset":2000})
        with patch.object(client, "_request", return_value={"data":{"listGoods":[]}}):
            self.assertEqual(client.get_product_page(3000), ([], None))

    def test_selected_prices_use_documented_post_without_extra_queries(self):
        client = WBClient("synthetic")
        with patch.object(client,"_request",return_value={"data":{"listGoods":[{"nmID":1}]}}) as send:
            self.assertEqual(client.get_products_by_ids([1,2]),[{"nmID":1}])
            send.assert_called_once_with("POST",READ,body={"nmList":[1,2]})
        with patch.object(client,"_request") as send:
            for ids in ([],[1,1],[True],[0],list(range(1,1002))):
                with self.assertRaises(ValueError):
                    client.get_products_by_ids(ids)
            send.assert_not_called()

    def test_invalid_page_not_success(self):
        client = WBClient("synthetic")
        for value in ({"data":None},{"data":{"listGoods":[None]}},{"data":{"listGoods":[{}]*1001}}):
            with patch.object(client,"_request",return_value=value):
                with self.assertRaises(WBApiError):
                    client.get_product_page()
        with patch.object(client,"_request") as send:
            with self.assertRaises(WBApiError):
                client.get_product_page(100001)
            send.assert_not_called()


class RateWindowTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def test_store_identity_shared_across_methods_and_connection_ids(self):
        now = timezone.now()
        reserve("base", PRICE_HOST, "GET", READ, SCOPE, now=now)
        # Reconnection or a second local object for the same verified seller
        # never resets the common category window.
        with self.assertRaises(RateDeferred) as error:
            reserve("base", PRICE_HOST, "POST", UPLOAD, Scope(10,20,"a"*64), now=now)
        self.assertEqual(error.exception.retry_after, 960)
        reserve("base", PRICE_HOST, "GET", READ, OTHER, now=now)
        reserve("base", PRICE_HOST, "GET", "/api/v2/history/tasks", SCOPE, now=now+timedelta(minutes=16))
        self.assertEqual(WBRateWindow.objects.count(), 2)

    def test_specialized_methods_share_the_existing_price_window(self):
        now=timezone.now()
        reserve("base",PRICE_HOST,"GET","/api/v2/list/goods/size/nm",SCOPE,now=now)
        for path in ("/api/v2/upload/task/size","/api/v2/upload/task/club-discount",UPLOAD):
            with self.assertRaises(RateDeferred):
                reserve("base",PRICE_HOST,"POST",path,SCOPE,now=now)

    def test_selected_read_shares_price_write_cooldown(self):
        now=timezone.now()
        reserve("base",PRICE_HOST,"POST",READ,SCOPE,now=now)
        with self.assertRaises(RateDeferred):
            reserve("base",PRICE_HOST,"POST",UPLOAD,SCOPE,now=now)
        with self.assertRaises(RateDeferred):
            reserve("base",PRICE_HOST,"GET",READ,SCOPE,now=now)

    def test_provider_cooldown_never_shortens_window(self):
        now = timezone.now()
        receipt = reserve("base",PRICE_HOST,"GET",READ,SCOPE,now=now)
        observe(receipt,429,{"X-Ratelimit-Retry":"7200"},now=now)
        observe(receipt,429,{"X-Ratelimit-Retry":"1"},now=now)
        self.assertEqual(WBRateWindow.objects.get().next_at,now+timedelta(seconds=7205))
        with self.assertRaises(RateDeferred):
            reserve("base",PRICE_HOST,"GET",READ,SCOPE,now=now+timedelta(hours=1))
        observe(receipt,200,{"X-Ratelimit-Remaining":"0","X-Ratelimit-Reset":"9000"},now=now)
        self.assertEqual(WBRateWindow.objects.get().next_at,now+timedelta(seconds=9005))

    def test_missing_identity_fail_closed_and_ping_excluded(self):
        with self.assertRaises(RateGateUnavailable):
            reserve("base",PRICE_HOST,"GET",READ,Scope(1,2))
        self.assertIsNone(reserve("base",PRICE_HOST,"GET","/ping",None))
        self.assertIsNone(reserve("service",PRICE_HOST,"GET",READ,SCOPE))
        self.assertFalse(WBRateWindow.objects.exists())

    def test_independent_reservation_survives_business_rollback(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Independent transaction requires PostgreSQL")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                reserve("base",PRICE_HOST,"GET",READ,SCOPE)
                raise RuntimeError("business rollback")
        self.assertEqual(WBRateWindow.objects.count(),1)

    def test_concurrent_workers_one_admission(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Concurrent row locking requires PostgreSQL")
        def worker(n):
            try:
                reserve("base",PRICE_HOST,"GET",READ,SCOPE)
                return True
            except RateDeferred:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=4) as executor:
            admitted = list(executor.map(worker,range(8)))
        self.assertEqual(sum(admitted),1)
        self.assertEqual(WBRateWindow.objects.count(),1)

    def test_purge_only_old_expired_windows(self):
        now = timezone.now()
        old = reserve("base",PRICE_HOST,"GET",READ,SCOPE,now=now-timedelta(days=100))
        WBRateWindow.objects.filter(pk=old.key).update(updated_at=now-timedelta(days=100))
        reserve("base",PRICE_HOST,"GET",READ,OTHER,now=now)
        self.assertEqual(purge_expired(now=now),1)
        self.assertEqual(WBRateWindow.objects.count(),1)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                       SAAS_WB_SHARED_PRICE_GATE_READY=True)
    def test_transport_local_deferral_has_no_provider_receipt(self):
        client = WBClient(token())
        client._api_scope = SCOPE
        with patch("guard.wb.urlopen",return_value=Response({"data":{"listGoods":[]}})) as send:
            client.get_product_page()
            with self.assertRaises(WBLocalRateDeferred):
                client.get_product_page()
        send.assert_called_once()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                       SAAS_WB_SHARED_PRICE_GATE_READY=True)
    def test_reservation_fault_never_sends_and_retry_reserves_again(self):
        client = WBClient(token())
        client._api_scope = SCOPE
        with patch("billing.wb_rate_gate.WBRateWindow.objects.using",side_effect=DatabaseError("private")), \
                patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBApiError):
                client.get_product_page()
            send.assert_not_called()
        failure = HTTPError(PRICE_HOST+READ,503,"unavailable",{},io.BytesIO())
        with patch("guard.wb.urlopen",side_effect=failure) as send, patch("guard.wb.time.sleep"):
            with self.assertRaises(WBLocalRateDeferred):
                client.get_product_page()
            send.assert_called_once()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)



@override_settings(SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class SignedRateWindowTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        evidence=patch("billing.wb_rate_gate.profile_evidence",return_value=True)
        evidence.start()
        self.addCleanup(evidence.stop)

    def test_signed_stores_share_service_window_and_denial_is_atomic(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=now)
        self.assertEqual(a.interval, SIGNED_PRICE_INTERVAL)
        self.assertEqual(a.service_key, SIGNED_PRICE_KEY)
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "POST", UPLOAD, OTHER, signed=True, now=now)
        self.assertEqual(WBRateWindow.objects.count(), 2)
        b = reserve("base", PRICE_HOST, "POST", UPLOAD, OTHER, signed=True,
                    now=now+SIGNED_PRICE_INTERVAL)
        self.assertNotEqual(a.key, b.key)
        self.assertEqual(a.service_key, b.service_key)
        self.assertEqual(WBRateWindow.objects.count(), 3)
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, Scope(10,20,"a"*64),
                    signed=True, now=now+SIGNED_PRICE_INTERVAL)

    @override_settings(SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
    def test_service_window_is_required_even_without_faster_seller_profile(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=now)
        self.assertEqual(a.interval, PRICE_INTERVAL)
        self.assertEqual(WBRateWindow.objects.get(pk=a.key).next_at, now+PRICE_INTERVAL)
        self.assertEqual(WBRateWindow.objects.get(pk=a.service_key).next_at,
                         now+SIGNED_PRICE_INTERVAL)
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, OTHER, signed=True, now=now)

    def test_signing_cannot_clear_existing_unsigned_cooldown(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, now=now)
        observe(a, 429, {"X-Ratelimit-Retry":"7200"}, now=now)
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True,
                    now=now+timedelta(minutes=20))
        self.assertFalse(WBRateWindow.objects.filter(pk=SIGNED_PRICE_KEY).exists())
        b = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True,
                    now=now+timedelta(seconds=7205))
        self.assertEqual(a.key, b.key)

    def test_provider_pause_extends_both_windows_and_survives_reconnection(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=now)
        observe(a,429,{"X-Ratelimit-Retry":"7200"},now=now)
        observe(a,429,{"X-Ratelimit-Retry":"1"},now=now)
        self.assertEqual(set(WBRateWindow.objects.values_list("next_at",flat=True)),
                         {now+timedelta(seconds=7205)})
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, OTHER, signed=True,
                    now=now+timedelta(hours=1))
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, Scope(10,20,"a"*64),
                    signed=False, now=now+timedelta(hours=1))
        reserve("base", PRICE_HOST, "GET", READ, OTHER, signed=False, now=now)

    def test_concurrent_different_stores_share_one_signed_admission(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Concurrent row locking requires PostgreSQL.")
        now=timezone.now()
        def worker(n):
            try:
                reserve("base",PRICE_HOST,"GET",READ,Scope(n+1,n+1,format(n+1,"064x")),
                        signed=True,now=now)
                return True
            except RateDeferred:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=4) as executor:
            admitted=list(executor.map(worker,range(8)))
        self.assertEqual(sum(admitted),1)
        self.assertEqual(WBRateWindow.objects.count(),2)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                       SAAS_WB_SHARED_PRICE_GATE_READY=True)
    def test_actual_header_selects_service_window_and_invalid_json_retains_pause(self):
        first=WBClient(token())
        first._api_scope=SCOPE
        second=WBClient(token())
        second._api_scope=OTHER
        response=Response(raw=b"bad JSON")
        response.headers={"X-Ratelimit-Remaining":"0","X-Ratelimit-Reset":"7200"}
        with patch("guard.wb.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}), \
                patch("guard.wb.urlopen",return_value=response) as send:
            with self.assertRaises(WBApiError):
                first.get_product_page()
            with self.assertRaises(WBLocalRateDeferred):
                second.get_product_page()
            send.assert_called_once()
        self.assertEqual(WBRateWindow.objects.count(),2)
        self.assertGreater(WBRateWindow.objects.get(pk=SIGNED_PRICE_KEY).next_at,
                           timezone.now()+timedelta(hours=1))
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                       SAAS_WB_SHARED_PRICE_GATE_READY=True)
    def test_absent_header_cannot_use_faster_profile(self):
        client=WBClient(token())
        client._api_scope=SCOPE
        with patch("guard.wb.wb_service_secret.header_for",return_value={}), \
                patch("guard.wb.urlopen",return_value=Response({"data":{"listGoods":[]}})):
            client.get_product_page()
        self.assertFalse(WBRateWindow.objects.filter(pk=SIGNED_PRICE_KEY).exists())
        self.assertGreater(WBRateWindow.objects.get().next_at,
                           timezone.now()+timedelta(minutes=15))
