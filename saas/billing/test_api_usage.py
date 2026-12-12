"""Synthetic transport/accounting regression. No real marketplace network."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io
import json
import os
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from uuid import uuid4

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import DatabaseError, connections, transaction, close_old_connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from guard.wb import WBClient, WBApiError
from guard.ozon import OzonClient, OzonAPIError
from guard.finance import fetch_report_detail_page, FinanceUnavailable
from .api_usage import Scope, UsageUnavailable, attempt, endpoint_label, use_scope, usage_report, purge_expired_attempts
from .models import MarketplaceAPIAttempt, MarketplacePriceRevision, MarketplacePriceSelection, OwnerWBServiceSecret
from .wb_service_secret import store_secret, header_for, SecretUnavailable

WB = WBClient.BASE_URL
PRICE = "/api/v2/list/goods/filter"
UPLOAD = "/api/v2/upload/task"
CALENDAR = "/api/v1/calendar/promotions"
KEY = "synthetic-wb-service-secret-not-real"
FERNET = "3z-3tTJjpAnqjFYEeUTdNI1PhNy51ST8aKTTJ39Aicw="


def token(kind=1, **claims):
    data = base64.urlsafe_b64encode(json.dumps({"acc": kind, "s": (1 << 13) | (1 << 3), **claims}).encode()).decode().rstrip("=")
    return "header." + data + ".synthetic_signature_never_sent"


class Response(io.BytesIO):
    def __init__(self, value=None, *, status=200, raw=None):
        super().__init__(raw if raw is not None else json.dumps(value).encode())
        self.status = status


def rule(method, path, package, size, price, basis, selector=""):
    return dict(method=method, path=path, package=package, size=size,
                price_kopecks=price, basis=basis, selector=selector)


def price_revision():
    revision = MarketplacePriceRevision.objects.create(
        marketplace="wb", effective_date=timezone.localdate()-timedelta(days=1),
        source_sha256="b"*64, rules=[
            rule("GET", PRICE, "card_price", 20000, 77, "response", "$.data.listGoods[*]"),
            rule("POST", UPLOAD, "card_price", 20000, 77, "request", "$.data[*]"),
            rule("GET", CALENDAR, "calendar", 10, 45, "call"),
            rule("POST", "/api/finance/v1/sales-reports/detailed/{reportId}",
                 "finance", 5, 168, "call"),
        ],
    )
    MarketplacePriceSelection.objects.create(marketplace="wb", revision=revision)
    return revision


@override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                   SAAS_OZON_NETWORK_ENABLED=True, NOSALE_WB_FINANCE_ENABLED=True)
class ScopeGateTests(SimpleTestCase):
    def test_unscoped_and_unapproved_origins_never_reach_network(self):
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBApiError):
                WBClient(token()).get_products()
            with self.assertRaises(WBApiError):
                WBClient(token())._request_to("https://wildberries.ru.evil.test", "GET", "/ping")
            send.assert_not_called()
        with patch("guard.ozon.build_opener") as send:
            with self.assertRaises(OzonAPIError):
                OzonClient("123", "synthetic-ozon-api-key").validate()
            send.assert_not_called()

    def test_labels_do_not_store_report_id_or_query(self):
        finance = "https://finance-api.wildberries.ru"
        self.assertEqual(endpoint_label("wb", finance, "/api/finance/v1/sales-reports/detailed/123"),
                         "finance-api:/api/finance/v1/sales-reports/detailed/{reportId}")
        self.assertEqual(endpoint_label("wb", finance, "/private/id?token=SECRET"), "(неизвестный метод)")


@override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                   SAAS_OZON_NETWORK_ENABLED=True, NOSALE_WB_FINANCE_ENABLED=True)
# Metering-only scenarios deliberately use provisional scopes and immediate
# retries; the verified-identity admission contract is tested in test_wb_rate_gate.
@override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=False, SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
class MeterTransportTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        self.revision = price_revision()
        self.scope = Scope(100, 200)

    def wb(self):
        client = WBClient(token())
        client._api_scope = self.scope
        return client

    def test_retry_attempts_count_once_and_retain_shared_request_id(self):
        failure = HTTPError(WB+PRICE, 503, "not available", {}, io.BytesIO(b"secret response body"))
        response = Response({"data": {"listGoods": [{"nmID": 1}, {"nmID": 2}]}})
        with patch("guard.wb.urlopen", side_effect=[failure, response]) as send, patch("guard.wb.time.sleep"):
            self.assertEqual(len(self.wb().get_products()), 2)
        self.assertEqual(send.call_count, 2)
        rows = list(MarketplaceAPIAttempt.objects.order_by("pk"))
        self.assertEqual([(r.status, r.units, r.outcome) for r in rows],
                         [(503, 0, "http_error"), (200, 2, "ok")])
        self.assertEqual(rows[0].request_id, rows[1].request_id)
        self.assertEqual((rows[1].customer_id, rows[1].store_id), (100, 200))
        self.assertEqual(rows[1].revision_id, self.revision.pk)
        self.assertNotIn("secret response", json.dumps(list(MarketplaceAPIAttempt.objects.values()), default=str))

    @override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=False,
                       SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
    def test_passive_signed_rate_headers_with_fences_off(self):
        response = Response({"data":{"listGoods":[]}})
        response.headers = {"X-Ratelimit-Remaining":"4", "X-Ratelimit-Reset":"6",
                            "Authorization":"never-store", "X-Client-Secret":"never-store",
                            "X-Ratelimit-Limit":"not-a-number", "Retry-After":"999999999"}
        with patch("guard.wb.wb_service_secret.header_for", return_value={"X-Client-Secret":KEY}), \
                patch("guard.wb.urlopen", return_value=response) as send:
            self.wb().get_product_page()
            send.assert_called_once()
        row = MarketplaceAPIAttempt.objects.get()
        self.assertTrue(row.signed)
        self.assertEqual(row.wb_rate_headers, {"x-ratelimit-remaining":4, "x-ratelimit-reset":6})
        self.assertNotIn("never-store", str(row.wb_rate_headers))

    def test_rate_headers_429_and_non_wb(self):
        error = HTTPError(WB+PRICE,429,"limited",
                          {"X-Ratelimit-Limit":"5","X-Ratelimit-Retry":"0",
                           "Retry-After":"2","Set-Cookie":"private"},io.BytesIO())
        with self.assertRaises(HTTPError):
            with attempt("wb","GET",WB,PRICE,scope=self.scope,signed=True):
                raise error
        with attempt("ozon","POST","https://api-seller.ozon.ru","/v3/product/list",scope=self.scope) as cap:
            cap.response(200,headers={"X-Ratelimit-Remaining":"4"})
        self.assertEqual(MarketplaceAPIAttempt.objects.get(marketplace="wb").wb_rate_headers,
                         {"x-ratelimit-limit":5,"x-ratelimit-retry":0,"retry-after":2})
        self.assertEqual(MarketplaceAPIAttempt.objects.get(marketplace="ozon").wb_rate_headers,{})

    def test_http_success_bad_json_unknown_units_and_business_error(self):
        with patch("guard.wb.urlopen", return_value=Response(raw=b"bad JSON")):
            with self.assertRaises(WBApiError):
                self.wb().get_products()
        a = MarketplaceAPIAttempt.objects.get()
        self.assertEqual((a.status, a.units, a.outcome), (200, None, "invalid_response"))
        with patch("guard.wb.urlopen", return_value=Response({"error": True, "errorText": "private text"})):
            with self.assertRaises(WBApiError) as err:
                self.wb().get_products()
        self.assertNotIn("private text", str(err.exception))
        b = MarketplaceAPIAttempt.objects.latest("pk")
        self.assertEqual((b.status, b.units, b.outcome), (200, None, "business_error"))

    def test_request_units_call_units_zero_and_429(self):
        with attempt("wb", "POST", WB, UPLOAD, {"data": [{}, {}, {}]}, scope=self.scope) as cap:
            cap.response(200, {"error": True})
            cap.decoded({"error": True}, business_error=True)
        with attempt("wb", "GET", WB, PRICE, scope=self.scope) as cap:
            cap.response(200, {"data": {"listGoods": []}})
        with attempt("wb", "GET", WBClient.PROMOTIONS_BASE_URL, CALENDAR, scope=self.scope) as cap:
            cap.response(204)
        error = HTTPError(WB+PRICE, 429, "limited", {}, io.BytesIO())
        with self.assertRaises(HTTPError):
            with attempt("wb", "GET", WB, PRICE, scope=self.scope):
                raise error
        self.assertEqual(list(MarketplaceAPIAttempt.objects.order_by("pk").values_list("units", flat=True)),
                         [3, 0, 1, 0])
        self.assertEqual(usage_report()["total"]["limited"], 1)

    def test_ozon_and_finance_share_receipts_without_secret_or_external_ids(self):
        c = OzonClient("123", "synthetic-ozon-key-not-real")
        c._api_scope = Scope(300, None)
        with patch("guard.ozon.build_opener") as opener:
            opener.return_value.open.return_value = Response({"result": {"items": [], "last_id": ""}})
            c.validate()
            req = opener.return_value.open.call_args.args[0]
            self.assertNotIn("x-client-secret", {k.lower() for k,v in req.header_items()})
        with patch.dict(os.environ, {"TOKEN_ENCRYPTION_KEY": FERNET}):
            store_secret(KEY, "example")
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=True)
            with use_scope(self.scope), patch("guard.finance.build_opener") as opener:
                opener.return_value.open.return_value = Response(status=204, raw=b"")
                self.assertEqual(fetch_report_detail_page(token(4, **{"for": "asid:example"}), 1234567), ([], False))
        oz = MarketplaceAPIAttempt.objects.get(marketplace="ozon")
        self.assertEqual((oz.classification, oz.units, oz.customer_id, oz.store_id), ("unknown", None, 300, None))
        wb = MarketplaceAPIAttempt.objects.get(marketplace="wb")
        self.assertEqual((wb.classification, wb.units, wb.status), ("paid", 1, 204))
        self.assertNotIn("1234567", wb.endpoint)

    def test_postgres_receipt_survives_business_rollback(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Independent write durability requires PostgreSQL.")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                with attempt("wb", "GET", WB, PRICE, scope=self.scope) as cap:
                    cap.response(200, {"data": {"listGoods": [{}]}})
                raise RuntimeError("business rollback")
        self.assertEqual(MarketplaceAPIAttempt.objects.get().units, 1)

    def test_signed_start_failure_stops_network_and_completion_failure_is_pending(self):
        with patch("billing.api_usage.MarketplaceAPIAttempt.objects.using", side_effect=DatabaseError("private")):
            with self.assertRaises(UsageUnavailable):
                with attempt("wb", "GET", WB, PRICE, scope=self.scope, signed=True):
                    self.fail("HTTP transport must not begin")
        with patch("django.db.models.query.QuerySet.update", side_effect=DatabaseError("private")):
            with attempt("wb", "GET", WB, PRICE, scope=self.scope) as cap:
                cap.response(200, {"data": {"listGoods": [{}]}})
        self.assertEqual(MarketplaceAPIAttempt.objects.get().outcome, "pending")
        self.assertEqual(usage_report()["unknown_units"], 1)

    def test_shared_package_openings_expiration_and_retention(self):
        now = timezone.now()
        def receipt(ago, units, customer):
            MarketplaceAPIAttempt.objects.create(request_id=uuid4(), started_at=now-timedelta(days=ago),
                finished_at=now, marketplace="wb", method="GET", endpoint=CALENDAR,
                customer_id=customer, store_id=customer+1, classification="paid", revision_id=self.revision.pk,
                package="calendar", package_size=10, package_price_kopecks=45,
                units=units, status=200, outcome="ok")
        receipt(100, 1, 100)
        receipt(31, 1, 100)  # expired by day -1
        receipt(1, 6, 100)
        receipt(1, 4, 200)  # another seller completes the same shared package
        receipt(0, 1, 200)  # opens one more
        report = usage_report(now=now)
        self.assertEqual(report["total"]["attempts"], 3)
        self.assertEqual(report["package_liability_rub"], "0.90")
        self.assertEqual(report["total"]["marginal_rub"], "0.50")
        self.assertEqual(len(report["stores"]), 2)
        self.assertEqual(purge_expired_attempts(now=now), 1)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(), 4)

    def test_price_revision_change_does_not_reopen_existing_package(self):
        now = timezone.now()
        newer = MarketplacePriceRevision.objects.create(
            marketplace="wb", effective_date=timezone.localdate(), source_sha256="c"*64,
            rules=[rule("GET", CALENDAR, "calendar", 20, 90, "call")],
        )
        for days, revision, size, price, units, customer in (
            (2, self.revision, 10, 45, 8, 100),
            (1, newer, 20, 90, 2, 200),
            (0, newer, 20, 90, 1, 200),
        ):
            MarketplaceAPIAttempt.objects.create(
                request_id=uuid4(), started_at=now-timedelta(days=days), finished_at=now,
                marketplace="wb", method="GET", endpoint=CALENDAR,
                customer_id=customer, store_id=customer+1, classification="paid",
                revision_id=revision.pk, package="calendar", package_size=size,
                package_price_kopecks=price, units=units, status=200, outcome="ok",
            )
        # First 10 entities consume old package; only the 11th opens a new one.
        self.assertEqual(usage_report(now=now)["package_liability_rub"], "1.35")

    def test_service_token_cannot_bypass_registration_when_signing_disabled(self):
        for config in (None, "disabled"):
            if config:
                with patch.dict(os.environ, {"TOKEN_ENCRYPTION_KEY": FERNET}):
                    store_secret(KEY, "example")
            for asid in ("example", "other"):
                with self.assertRaises(SecretUnavailable):
                    header_for(WB, token(4, **{"for": "asid:" + asid}), scope=self.scope)
            client = WBClient(token(4, **{"for": "asid:other"}))
            client._api_scope = self.scope
            with patch("guard.wb.urlopen") as send:
                with self.assertRaises(WBApiError):
                    client.get_products()
                send.assert_not_called()
        self.assertFalse(MarketplaceAPIAttempt.objects.exists())

    def test_parallel_postgres_attempts_do_not_overwrite_receipts(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("PostgreSQL concurrent writer verification.")
        def worker(n):
            try:
                with attempt("wb", "GET", WB, PRICE, scope=Scope(n+1, n+100)) as cap:
                    cap.response(200, {"data": {"listGoods": [{}]}})
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(8)))
        self.assertEqual(MarketplaceAPIAttempt.objects.count(), 8)
        self.assertEqual(set(MarketplaceAPIAttempt.objects.values_list("store_id", flat=True)), set(range(100,108)))

    def test_registered_secret_is_exact_host_only_and_no_limit_change(self):
        with patch.dict(os.environ, {"TOKEN_ENCRYPTION_KEY": FERNET}):
            obj, _ = store_secret(KEY, "example")
            self.assertFalse(obj.enabled)
            self.assertNotEqual(obj.encrypted_secret, KEY)
            self.assertEqual(header_for(WB, token(), scope=self.scope), {})
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=True)
            with patch("guard.wb.urlopen", return_value=Response({"data":{"listGoods":[]}})) as send:
                self.wb().get_products()
                headers = {k.lower():v for k,v in send.call_args.args[0].header_items()}
                self.assertEqual(headers["x-client-secret"], KEY)
                self.assertEqual(headers["authorization"], token())
            self.assertTrue(MarketplaceAPIAttempt.objects.get().signed)
            for url, seller in (("https://evil.test", token()), (WB, token(3)), (WB, token(4, **{"for":"asid:other"}))):
                with self.assertRaises(SecretUnavailable):
                    header_for(url, seller, scope=self.scope)
            self.assertEqual(header_for(WB, token(4, **{"for":"asid:example"}), scope=self.scope)["X-Client-Secret"], KEY)
            store_secret("rotated-secret", "example")
            self.assertEqual(header_for(WB, token(), scope=self.scope), {})


@override_settings(SAAS_PIN_AUTH_ENABLED=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class OwnerSecretConsoleTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("meter-owner", password="test")
        self.staff = User.objects.create_user("meter-staff", password="test", is_staff=True)
        self.url = reverse("nosale_owner_section", args=["economics"])

    def test_owner_write_only_rotation_stale_confirmation_and_revoke(self):
        self.client.force_login(self.owner)
        with patch.dict(os.environ, {"TOKEN_ENCRYPTION_KEY": FERNET}):
            self.assertEqual(self.client.post(self.url, {"_panel":"save-secret", "secret":KEY, "service_asid":"example"}).status_code,302)
            obj = OwnerWBServiceSecret.objects.get(pk=1)
            self.assertFalse(obj.enabled)
            version = obj.updated_at.isoformat()
            self.assertNotContains(self.client.get(self.url), KEY)
            self.assertEqual(self.client.post(self.url, {"_panel":"enable-secret","secret_version":version}).status_code,400)
            self.assertEqual(self.client.post(self.url, {"_panel":"enable-secret","secret_version":version,"confirm_approval":"on"}).status_code,302)
            self.assertTrue(OwnerWBServiceSecret.objects.get(pk=1).enabled)
            self.client.post(self.url, {"_panel":"save-secret","secret":"new-secret","service_asid":"example"})
            self.assertFalse(OwnerWBServiceSecret.objects.get(pk=1).enabled)
            self.assertEqual(self.client.post(self.url, {"_panel":"enable-secret","secret_version":version,"confirm_approval":"on"}).status_code,400)
            self.assertEqual(self.client.post(self.url, {"_panel":"revoke-secret"}).status_code,302)
            self.assertEqual(OwnerWBServiceSecret.objects.get(pk=1).encrypted_secret, "")
            self.assertNotIn(KEY, json.dumps(list(LogEntry.objects.values()), default=str))
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.assertEqual(self.client.post(self.url, {"_panel":"save-secret","secret":"staff-key"}).status_code,403)
