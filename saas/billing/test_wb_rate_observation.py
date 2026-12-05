"""Fault injection for durable provider rate observation (no real network)."""
from datetime import timedelta
import io
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from django.conf import settings
from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from guard.wb import WBApiError, WBClient, WBLocalRateDeferred
from .api_usage import Scope
from .models import MarketplaceAPIAttempt, WBRateWindow
from .test_api_usage import Response, token
from .wb_rate_gate import (
    PRICE_HOST, PRICE_INTERVAL, SIGNED_PRICE_KEY, SIGNED_PRICE_INTERVAL,
    RateDeferred, RateGateUnavailable, cancel_unsent, observe, purge_expired,
    release_pending, reserve,
)

READ = "/api/v2/list/goods/filter"
SCOPE = Scope(100, 200, "a"*64)
OTHER = Scope(101, 201, "b"*64)


@override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True,
                   SAAS_WB_SHARED_PRICE_GATE_READY=True,
                   SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class RateObservationTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        evidence=patch("billing.wb_rate_gate.profile_evidence",return_value=True)
        evidence.start()
        self.addCleanup(evidence.stop)

    def client_for(self, scope=SCOPE):
        client = WBClient(token())
        client._api_scope = scope
        return client

    def test_signed_pending_blocks_other_sellers_even_after_interval(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=now)
        later = now + timedelta(hours=2)
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, OTHER, signed=True, now=later)
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=False, now=later)
        self.assertEqual(WBRateWindow.objects.count(), 2)
        observe(a, 429, {"X-Ratelimit-Retry":"7200"}, now=now)
        self.assertEqual(set(WBRateWindow.objects.values_list("pending_request", flat=True)), {None})
        self.assertEqual(set(WBRateWindow.objects.values_list("next_at", flat=True)), {later+timedelta(seconds=5)})

    def test_failed_second_window_save_rolls_back_first_window_too(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=now)
        real_save = WBRateWindow.save
        count = 0

        def fail_second(row, *args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise DatabaseError("injected observation commit failure")
            return real_save(row, *args, **kwargs)

        with patch.object(WBRateWindow, "save", fail_second):
            with self.assertRaises(RateGateUnavailable):
                observe(a, 429, {"X-Ratelimit-Retry":"7200"}, now=now)
        self.assertEqual(set(WBRateWindow.objects.values_list("pending_request", flat=True)), {a.observation_id})
        with self.assertRaises(RateDeferred):
            reserve("base", PRICE_HOST, "GET", READ, OTHER, signed=True,
                    now=now+timedelta(days=1))

    def test_transport_429_observation_failure_blocks_after_new_client(self):
        failure = HTTPError(PRICE_HOST+READ,429,"limited",{"X-Ratelimit-Retry":"7200"},io.BytesIO())
        with patch("guard.wb.wb_service_secret.header_for", return_value={"X-Client-Secret":"synthetic"}), \
                patch("guard.wb.urlopen", side_effect=failure) as send, \
                patch("billing.wb_rate_gate._finish", side_effect=RateGateUnavailable("synthetic")):
            with self.assertRaises(WBApiError):
                self.client_for().get_product_page()
            send.assert_called_once()
        self.assertEqual(WBRateWindow.objects.filter(pending_request__isnull=False).count(),2)
        with patch("guard.wb.wb_service_secret.header_for", return_value={"X-Client-Secret":"synthetic"}), \
                patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBLocalRateDeferred):
                self.client_for(OTHER).get_product_page()
            send.assert_not_called()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

    def test_successful_response_is_preserved_if_observation_fails(self):
        response = Response({"data":{"listGoods":[]}})
        with patch("guard.wb.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}), \
                patch("guard.wb.urlopen",return_value=response) as send, \
                patch("billing.wb_rate_gate._finish",side_effect=RateGateUnavailable("synthetic")):
            self.assertEqual(self.client_for().get_product_page(),([],None))
            send.assert_called_once()
        self.assertEqual(WBRateWindow.objects.filter(pending_request__isnull=False).count(),2)
        self.assertEqual(MarketplaceAPIAttempt.objects.get().status,200)

    def test_unsent_budget_denial_clears_only_its_observation(self):
        from .api_budget import BudgetDenied
        with patch("guard.wb.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}), \
                patch("billing.api_budget.reserve",side_effect=BudgetDenied("budget")), \
                patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBApiError):
                self.client_for().get_product_page()
            send.assert_not_called()
        self.assertEqual(WBRateWindow.objects.count(),2)
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
        self.assertFalse(MarketplaceAPIAttempt.objects.exists())

    def test_lost_response_gets_durable_fallback_and_no_immediate_retry(self):
        with patch("guard.wb.wb_service_secret.header_for",return_value={"X-Client-Secret":"synthetic"}), \
                patch("guard.wb.urlopen",side_effect=URLError("lost")) as send, \
                patch("guard.wb.time.sleep"):
            with self.assertRaises(WBLocalRateDeferred):
                self.client_for().get_product_page()
            send.assert_called_once()
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
        self.assertGreater(WBRateWindow.objects.get(pk=SIGNED_PRICE_KEY).next_at,
                           timezone.now()+timedelta(minutes=59))

    def test_pending_never_purged_and_owner_release_never_shortens_pause(self):
        now = timezone.now()
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True,
                    now=now-timedelta(days=100))
        WBRateWindow.objects.filter(pending_request=a.observation_id).update(
            updated_at=now-timedelta(days=100))
        self.assertEqual(purge_expired(now=now),0)
        later = now+timedelta(hours=3)
        WBRateWindow.objects.filter(pk=a.key).update(next_at=later)
        seen = []
        release_pending(str(a.observation_id),audit=lambda row: seen.append(row.pk))
        self.assertEqual(set(seen),set(a.keys))
        self.assertEqual(WBRateWindow.objects.get(pk=a.key).next_at,later)
        self.assertGreater(WBRateWindow.objects.get(pk=SIGNED_PRICE_KEY).next_at,
                           now+timedelta(minutes=59))
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())

    def test_old_completion_cannot_clear_new_marker(self):
        now = timezone.now()
        first = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=now)
        observe(first,200,{},now=now)
        later = now+SIGNED_PRICE_INTERVAL
        second = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True, now=later)
        with self.assertRaises(RateGateUnavailable):
            cancel_unsent(first)
        self.assertEqual(set(WBRateWindow.objects.values_list("pending_request",flat=True)),
                         {second.observation_id})

    def test_pre_network_reservation_survives_business_rollback(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Independent transaction requires PostgreSQL.")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True)
                raise RuntimeError("local rollback")
        self.assertEqual(WBRateWindow.objects.filter(pending_request__isnull=False).count(),2)

    @override_settings(SAAS_PIN_AUTH_ENABLED=False, STORAGES={
        "default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
        "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"},
    })
    def test_owner_only_explicit_review_and_age_guard(self):
        a = reserve("base", PRICE_HOST, "GET", READ, SCOPE, signed=True)
        owner = User.objects.create_superuser("rate-review-owner",password="test")
        staff = User.objects.create_user("rate-review-staff",password="test",is_staff=True)
        url = reverse("nosale_owner_section",args=["economics"])
        data = {"_panel":"review-wb-rate","observation":str(a.observation_id),
                "confirm_rate_review":"on"}
        self.client.force_login(staff)
        self.assertEqual(self.client.post(url,data).status_code,403)
        self.client.force_login(owner)
        self.assertEqual(self.client.post(url,{**data,"confirm_rate_review":""}).status_code,400)
        self.assertEqual(self.client.post(url,data).status_code,400)
        WBRateWindow.objects.filter(pending_request=a.observation_id).update(
            pending_since=timezone.now()-timedelta(minutes=16))
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
        self.assertEqual(self.client.post(url,data).status_code,400)
