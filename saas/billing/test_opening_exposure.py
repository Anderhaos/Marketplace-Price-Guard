from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .api_budget import BudgetDenied, budget_summary, month_start, month_budget_receipts, store_receipts
from .api_usage import Scope, attempt
from .budget_preflight import activation_blocker, opening_report
from .models import MarketplaceAPIAttempt, OwnerAPIBudgetPolicy, WBOpeningExposure
from .opening_exposure import preview, cover
from .package_projection import projection
from .test_api_usage import price_revision, WB, PRICE


@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
        "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class OpeningExposureTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        self.now = timezone.now()
        self.revision = price_revision()
        self.policy = OwnerAPIBudgetPolicy.objects.create(pk=1, enabled=False,
            service_kopecks=1000, customer_kopecks=500, store_kopecks=400)
        self.scope = Scope(101, 201, "a"*64)

    def receipt(self, **kw):
        fields = dict(request_id=uuid4(), started_at=self.now, finished_at=self.now,
            marketplace="wb", method="GET", endpoint="discounts-prices-api:"+PRICE,
            customer_id=101, store_id=201, provider_store_key="a"*64,
            classification="paid", revision_id=self.revision.pk, package="card_price",
            package_size=20000, package_price_kopecks=77, units=41,
            estimated_max_units=1000, status=200, outcome="ok")
        fields.update(kw)
        return MarketplaceAPIAttempt.objects.create(**fields)

    def test_boundary_coverage_uses_original_price_and_counts_once(self):
        start = timezone.make_aware(datetime(2026, 12, 1))
        now = start + timedelta(hours=1)
        type(self.revision).objects.filter(pk=self.revision.pk).update(
            effective_date=timezone.localdate(start) - timedelta(days=1))
        previous = start - timedelta(seconds=1)
        self.receipt(started_at=previous, finished_at=previous)
        late = self.receipt(started_at=previous, finished_at=start)
        unknown = self.receipt(started_at=previous, finished_at=previous,
            status=None, units=None, outcome="transport_unknown")
        self.receipt(started_at=previous - timedelta(days=1), finished_at=start,
            customer_id=102, store_id=202, provider_store_key="b"*64)
        rows = month_budget_receipts(now=now)
        self.assertEqual(rows.count(), 3)
        own = store_receipts(rows.filter(customer_id=101), self.scope)
        self.assertCountEqual(own.values_list("pk", flat=True), [late.pk, unknown.pk])
        plan = preview(now=now)
        self.assertEqual(plan["recoverable_kopecks"], 154)
        self.assertEqual({r["code"]: r["count"] for r in plan["unresolved_reasons"]},
                         {"price_mismatch": 1})
        cover(fingerprint=plan["fingerprint"], now=now)
        self.assertEqual(preview(now=now)["recoverable_attempts"], 0)
        report = opening_report(self.policy, now=now)
        self.assertEqual(report["opening_covered_kopecks"], 154)
        self.assertEqual(report["hard_reserved_kopecks"], 0)
        self.assertEqual(report["carryover_upper_kopecks"], 231)

    def test_partial_coverage_preserves_source_and_never_activates(self):
        self.receipt()
        self.receipt(status=None, units=None, outcome="transport_unknown", estimated_max_units=1000)
        self.receipt(units=None, estimated_max_units=None)
        self.receipt(provider_store_key="")
        self.receipt(package_price_kopecks=999)
        self.receipt(revision_id=987654)
        self.receipt(finished_at=None, outcome="pending", status=None, units=None)
        self.receipt(status=429, units=0, classification="unknown")
        self.receipt(marketplace="ozon")
        before_month = month_start(self.now) - timedelta(seconds=1)
        self.receipt(started_at=before_month, finished_at=before_month)
        before=list(MarketplaceAPIAttempt.objects.order_by("pk").values())
        with patch("guard.wb.WBClient") as wb:
            plan=preview(now=self.now)
            self.assertEqual((plan["recoverable_attempts"],plan["recoverable_kopecks"],
                plan["unresolved_attempts"],plan["unfinished_attempts"],plan["known_zero_attempts"]),
                (2,154,4,1,1))
            self.assertEqual({row["code"]:row["count"] for row in plan["unresolved_reasons"]},
                {"missing_quantity":1, "scope_unverified":1, "price_mismatch":2})
            self.assertEqual(sum(row["count"] for row in plan["unresolved_methods"]),4)
            self.assertEqual(plan["unresolved_other_attempts"],0)
            self.assertEqual(WBOpeningExposure.objects.count(),0)
            result=cover(fingerprint=plan["fingerprint"],now=self.now)
            self.assertEqual(result["covered_attempts"],2)
            self.assertFalse(result["provider_settlement_verified"])
            self.assertFalse(result["activation_authorized"])
            wb.assert_not_called()
        self.assertEqual(list(MarketplaceAPIAttempt.objects.order_by("pk").values()),before)
        self.policy.refresh_from_db()
        self.assertFalse(self.policy.enabled)
        self.assertEqual(budget_summary(self.policy)["opening"],154)
        r=opening_report(self.policy,now=self.now)
        self.assertEqual(r["opening_covered_kopecks"],154)
        self.assertEqual(r["hard_reserved_kopecks"],0)
        self.assertFalse(r["ready_local"])
        self.assertIsNotNone(activation_blocker({"service":100000},now=self.now))
        with self.assertRaises(ValueError):
            cover(fingerprint=plan["fingerprint"],now=self.now)
        self.assertEqual(WBOpeningExposure.objects.count(),2)

    def test_unresolved_reason_changes_invalidate_old_preview(self):
        self.receipt()
        row=self.receipt(revision_id=None, classification="unknown", units=None,
                         estimated_max_units=None)
        before=preview(now=self.now)
        self.assertEqual(before["unresolved_reasons"][0]["code"],"missing_revision")
        # A changed unresolved cohort must invalidate even an unchanged
        # aggregate count and unchanged recoverable total.
        MarketplaceAPIAttempt.objects.filter(pk=row.pk).update(
            revision_id=self.revision.pk,classification="paid")
        after=preview(now=self.now)
        self.assertEqual(after["unresolved_reasons"][0]["code"],"missing_quantity")
        self.assertEqual(before["recoverable_kopecks"],after["recoverable_kopecks"])
        self.assertNotEqual(before["fingerprint"],after["fingerprint"])
        with self.assertRaises(ValueError):
            cover(fingerprint=before["fingerprint"],now=self.now)
        self.assertFalse(WBOpeningExposure.objects.exists())

    def test_known_opening_counts_in_every_cap_and_is_not_double_counted(self):
        legacy=self.receipt()
        self.receipt(customer_id=102,store_id=202,provider_store_key="b"*64)
        cover(fingerprint=preview(now=self.now)["fingerprint"],now=self.now)
        self.assertIsNone(activation_blocker({"service":500,"customer":200,"store":200},now=self.now))
        # Activation here is synthetic, never a production policy change.
        self.policy.enabled=True
        self.policy.service_kopecks=1000
        self.policy.customer_kopecks=150
        self.policy.store_kopecks=150
        self.policy.save()
        self.assertTrue(opening_report(self.policy,now=self.now)["ready_local"])
        for scope in (self.scope, Scope(103,301,"a"*64), Scope(101,302,"c"*64)):
            with self.assertRaises(BudgetDenied):
                with attempt("wb","GET",WB,PRICE,scope=scope,params={"limit":1000}):
                    self.fail("Legacy amount must count against customer/store cap")
        with attempt("wb","GET",WB,PRICE,scope=Scope(104,304,"d"*64),params={"limit":1000}) as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(budget_summary(self.policy)["total"],231)
        self.assertEqual(sum(row["hard_reserve"] for row in projection()["rows"]),231)
        MarketplaceAPIAttempt.objects.filter(pk=legacy.pk).update(budget_exposure_kopecks=77)
        self.assertEqual(budget_summary(self.policy)["total"],231)
        self.assertEqual(budget_summary(self.policy)["opening"],77)

    def test_preview_staleness_and_owner_confirmation(self):
        self.receipt()
        plan=preview()
        self.receipt()
        with self.assertRaises(CommandError):
            call_command("nosale_wb_opening_exposure","--apply-fingerprint",plan["fingerprint"],stdout=StringIO())
        self.assertFalse(WBOpeningExposure.objects.exists())
        seller=User.objects.create_user("opening-seller")
        owner=User.objects.create_superuser("opening-owner",password="test")
        url=reverse("nosale_owner_section",kwargs={"section":"economics"})+"?tab=limits"
        self.client.force_login(seller)
        data={"_panel":"cover-opening","opening_fingerprint":preview()["fingerprint"],"confirm_opening":"on"}
        self.assertIn(self.client.post(url,data).status_code,(302,403))
        self.assertFalse(WBOpeningExposure.objects.exists())
        self.client.force_login(owner)
        self.assertContains(self.client.get(url),"Начальный учёт расходов")
        self.assertEqual(self.client.post(url,{**data,"confirm_opening":""}).status_code,400)
        self.assertFalse(WBOpeningExposure.objects.exists())
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertEqual(WBOpeningExposure.objects.count(),2)
        self.policy.refresh_from_db()
        self.assertFalse(self.policy.enabled)
