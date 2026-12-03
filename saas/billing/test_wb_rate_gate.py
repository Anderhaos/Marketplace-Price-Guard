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
from .wb_rate_gate import reserve, observe, purge_expired, RateDeferred, RateGateUnavailable, PRICE_HOST
from .test_api_usage import token, Response


READ = "/api/v2/list/goods/filter"
UPLOAD = "/api/v2/upload/task"
SCOPE = Scope(1, 2, "a"*64)
OTHER = Scope(3, 4, "b"*64)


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
