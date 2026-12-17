"""Populated additive migration drill, on the disposable CI database only."""
from datetime import datetime, timedelta, timezone as utc
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .api_budget import budget_summary
from .budget_preflight import activation_blocker, opening_report
from .models import OwnerAPIBudgetPolicy, WBOpeningExposure
from .opening_exposure import cover, preview
from .test_api_usage import PRICE, rule

OLD = ("billing", "0034_formula_checkout_confirmation")
NEW = ("billing", "0035_wb_opening_exposure")
LATEST = ("billing", "0037_standard_formula_pilot")


class OpeningMigrationTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate([target])
        return executor.loader.project_state([target]).apps

    def snapshot(self, apps):
        return {
            name: list(apps.get_model("billing", name).objects.order_by("pk").values(
                *(("id", "revision_id") if name == "StandardFormulaSelection" else ())))
            for name in (
                "OwnerTariffOffer", "SubscriptionPayment", "AccessGrant",
                "PricingFormulaRevision", "StandardFormulaSelection",
                "FormulaPaymentSnapshot", "FormulaCheckoutConfirmation",
                "MarketplacePriceRevision", "MarketplacePriceSelection",
                "OwnerAPIBudgetPolicy", "MarketplaceAPIAttempt",
            )
        }

    def test_populated_upgrade_rollback_and_reapply_preserve_legacy_records(self):
        now = datetime(2026, 12, 13, 12, tzinfo=utc.utc)
        self.addCleanup(self.migrate, LATEST)
        old = self.migrate(OLD)
        user = old.get_model("auth", "User").objects.create(username="migration-fixture")
        offer = old.get_model("billing", "OwnerTariffOffer")
        offer.objects.create(slug="standard", name="Standard", price_kopeks=59900, enabled=True)
        offer.objects.create(slug="smart", name="Smart", price_kopeks=99000, enabled=False)
        payment = old.get_model("billing", "SubscriptionPayment").objects.create(
            user_id=user.pk, amount_kopeks=59900, status="paid", paid_at=now,
            operation_id="migration-fixture-paid")
        old.get_model("billing", "AccessGrant").objects.create(
            user_id=user.pk, source="payment", source_ref=f"nosale:tochka:{payment.pk}",
            starts_at=now, ends_at=now+timedelta(days=30))
        draft = old.get_model("billing", "PricingFormulaRevision").objects.create(
            base_kopecks=59900, plan_coefficients={"standard":10000},
            scale_bands=[{"min_products":0,"multiplier_bps":10000}],
            expense_markup_bps=15000, tolerance_percent=15)
        old.get_model("billing", "StandardFormulaSelection").objects.create(pk=1, revision_id=draft.pk)
        revision = old.get_model("billing", "MarketplacePriceRevision").objects.create(
            marketplace="wb", effective_date=now.date()-timedelta(days=1),
            source_sha256="b"*64,
            rules=[rule("GET",PRICE,"card_price",20000,77,"response","$.data.listGoods[*]")])
        old.get_model("billing", "MarketplacePriceSelection").objects.create(
            marketplace="wb", revision_id=revision.pk)
        old.get_model("billing", "OwnerAPIBudgetPolicy").objects.create(
            pk=1, enabled=False, service_kopecks=1000, customer_kopecks=500, store_kopecks=400)
        attempt = old.get_model("billing", "MarketplaceAPIAttempt")
        common = dict(started_at=now, finished_at=now, marketplace="wb", method="GET",
            endpoint="discounts-prices-api:"+PRICE, customer_id=user.pk,
            store_id=17, provider_store_key="a"*64, status=200, outcome="ok")
        bounded = attempt.objects.create(request_id=uuid4(), **common,
            classification="paid", revision_id=revision.pk, package="card_price",
            package_size=20000, package_price_kopecks=77, units=41,
            estimated_max_units=1000, budget_exposure_kopecks=None)
        attempt.objects.create(request_id=uuid4(), **common, classification="unknown")
        attempt.objects.create(request_id=uuid4(), **common, classification="paid",
            revision_id=revision.pk, package="card_price", package_size=20000,
            package_price_kopecks=77, units=1, estimated_max_units=1000,
            budget_exposure_kopecks=77)
        original = self.snapshot(old)

        new = self.migrate(NEW)
        self.assertEqual(self.snapshot(new),original)
        self.assertFalse(WBOpeningExposure.objects.exists())
        plan=preview(now=now)
        self.assertEqual((plan["recoverable_attempts"],plan["recoverable_kopecks"],
                          plan["unresolved_attempts"]),(1,77,1))
        cover(fingerprint=plan["fingerprint"],now=now)
        self.assertEqual(WBOpeningExposure.objects.get(receipt_id=bounded.pk).amount_kopecks,77)
        policy=OwnerAPIBudgetPolicy.objects.get(pk=1)
        report=opening_report(policy,now=now)
        self.assertEqual(report["runtime_covered_kopecks"],154)
        self.assertEqual(report["unknown_attempts"],1)
        self.assertFalse(report["ready_local"])
        self.assertFalse(policy.enabled)
        self.assertEqual(self.snapshot(new),original)

        # A test downgrade removes only the newly added table and its data.
        # Never use this as a live rollback after coverage has been applied.
        old=self.migrate(OLD)
        self.assertEqual(self.snapshot(old),original)
        self.assertNotIn("billing_wbopeningexposure",connection.introspection.table_names())
        new=self.migrate(NEW)
        self.assertEqual(self.snapshot(new),original)
        self.assertFalse(WBOpeningExposure.objects.exists())
        report=opening_report(OwnerAPIBudgetPolicy.objects.get(pk=1),now=now)
        self.assertEqual(report["runtime_covered_kopecks"],77)
        self.assertEqual(report["unknown_attempts"],1)
        self.assertIsNotNone(activation_blocker({"service":1000},now=now))
        self.assertFalse(OwnerAPIBudgetPolicy.objects.get(pk=1).enabled)
        self.assertEqual(preview(now=now)["fingerprint"],plan["fingerprint"])

        # Extend the populated drill to the new append-only receipt registry.
        # Rollback removes only the empty new table, not existing receipts or
        # payment, catalogue, opening-reserve and tariff records.
        latest=self.migrate(LATEST)
        selection=latest.get_model("billing","StandardFormulaSelection").objects.get(pk=1)
        self.assertEqual((selection.public, selection.pilot_user_ids, selection.approval_source), (False, [], ""))
        self.assertEqual(self.snapshot(latest),original)
        self.assertFalse(latest.get_model("billing","StandardReleaseReceipt").objects.exists())
        self.assertFalse(WBOpeningExposure.objects.exists())
        new=self.migrate(NEW)
        self.assertEqual(self.snapshot(new),original)
        self.assertNotIn("billing_standardreleasereceipt",connection.introspection.table_names())
        latest=self.migrate(LATEST)
        selection=latest.get_model("billing","StandardFormulaSelection").objects.get(pk=1)
        self.assertEqual((selection.public, selection.pilot_user_ids, selection.approval_source), (False, [], ""))
        self.assertEqual(self.snapshot(latest),original)
        self.assertFalse(latest.get_model("billing","StandardReleaseReceipt").objects.exists())
