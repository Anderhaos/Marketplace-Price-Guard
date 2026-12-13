"""Release decisions must remain fail-closed despite optimistic local flags."""
import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import OwnerTariffOffer, MarketplaceAPIAttempt
from uuid import uuid4
from .release_readiness import release_report
from guard.models import GuardAccount, Product


class ReleaseReadinessTests(TestCase):
    def test_no_users_or_proof_no_go_and_no_external_network(self):
        with patch("guard.wb.WBClient") as wb, patch("billing.tochka.get_tochka_operation") as bank:
            report = release_report()
        self.assertFalse(report["controlled_beta_technically_ready"])
        self.assertFalse(report["public_go"])
        self.assertGreaterEqual(len(report["external_evidence"]), 8)
        self.assertTrue(any(not check["ok"] for check in report["checks"]))
        wb.assert_not_called()
        bank.assert_not_called()

    @override_settings(
        DEBUG=False, SESSION_COOKIE_SECURE=True, CSRF_COOKIE_SECURE=True,
        SECURE_SSL_REDIRECT=True, SAAS_ACCESS_ENFORCED=True,
        SAAS_PIN_AUTH_ENABLED=True, REQUIRE_EMAIL_VERIFICATION=True,
        SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
        TOCHKA_BILLING_ENABLED=True, NOSALE_FISCALIZATION_CONFIRMED=True,
    )
    def test_all_local_flags_still_not_public_go(self):
        U = get_user_model()
        U.objects.create_superuser(username="owner@local.invalid", password="unit")
        seller = U.objects.create_user(username="seller@local.invalid", password="unit")
        store = GuardAccount.objects.create(
            user=seller, marketplace="wb", enabled=True,
            token_ciphertext="opaque-test-only",
            last_check_at=timezone.now(),
            last_error="",
        )
        Product.objects.create(account=store, nm_id=897, active=True, price=100, discounted_price=90, checked_at=timezone.now())
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        OwnerTariffOffer.objects.create(slug="smart",name="Smart",price_kopeks=99000,enabled=False)
        report = release_report()
        self.assertTrue(report["controlled_beta_technically_ready"])
        self.assertFalse(report["public_go"])
        self.assertEqual(report["decision"], "NO_GO_TECHNICAL_AND_EXTERNAL")
        self.assertEqual(
            [check["id"] for check in report["checks"] if not check["ok"]],
            ["admin_refund","wb_secret","wb_price_catalog","wb_scheduler_rollout",
             "standard_formula_rollout","standard_operational_limits","wb_budget_rollout"],
        )
        self.assertIn("Smart outside iteration 01",report["scope"])
        self.assertNotIn("smart_scheduled",[check["id"] for check in report["checks"]])

    @override_settings(
        SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
    )
    def test_stale_wb_inventory_is_not_readiness(self):
        user = get_user_model().objects.create_user("stale@local.invalid")
        store = GuardAccount.objects.create(
            user=user, marketplace="wb", enabled=True,
            token_ciphertext="opaque",
            last_check_at=timezone.now()-timedelta(days=3),
        )
        Product.objects.create(account=store, nm_id=991, active=True)
        report = release_report()
        wb = next(check for check in report["checks"] if check["id"] == "wb")
        self.assertFalse(wb["ok"])

    @override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=False, SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
    def test_signed_price_headers_are_evidence_not_automatic_go(self):
        for signed, remaining in ((True,4),(False,99)):
            MarketplaceAPIAttempt.objects.create(request_id=uuid4(),started_at=timezone.now(),
                marketplace="wb",method="GET",endpoint="discounts-prices-api:/api/v2/list/goods/filter",
                status=200,signed=signed,wb_rate_headers={"x-ratelimit-remaining":remaining})
        report = release_report()
        secret = next(c for c in report["checks"] if c["id"]=="wb_secret")
        self.assertIn("signed_price_header_samples=1; max_remaining=4",secret["evidence"])
        self.assertFalse(next(c for c in report["checks"] if c["id"]=="wb_scheduler_rollout")["ok"])
        self.assertFalse(report["public_go"])

    def test_command_json_and_strict_no_go_have_no_side_effects(self):
        before = GuardAccount.objects.count()
        output = StringIO()
        call_command("nosale_release_check", "--json", stdout=output)
        report = json.loads(output.getvalue())
        self.assertFalse(report["public_go"])
        self.assertEqual(GuardAccount.objects.count(), before)
        with self.assertRaises(CommandError):
            call_command("nosale_release_check", "--require-public-go", stdout=StringIO())


    def test_historical_receipts_are_scoped_and_never_grant_public_go(self):
        from datetime import datetime, timezone as tz
        from .models import StandardTierOffer
        now=datetime(2026,12,7,23,tzinfo=tz.utc)
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        report=release_report(now=now)
        evidence={r["id"]:r for r in report["external_evidence"]}
        for key in ("wb_saas_permission","offsite_backup","legal"):
            self.assertEqual(evidence[key]["status"],"historical_pass")
            self.assertTrue(evidence[key]["satisfied"])
            self.assertFalse(evidence[key]["verified_locally"])
        for key in ("bank_sbp","bank_card","owner_refund","wb_pricing","ci_and_review"):
            self.assertEqual(evidence[key]["status"],"partial")
            self.assertFalse(evidence[key]["satisfied"])
            self.assertTrue(evidence[key]["receipt"]["source"].startswith("https://github.com/"))
        self.assertFalse(report["public_go"])
        self.assertFalse(report["ready_for_owner_decision"])
        StandardTierOffer.objects.filter(tier="s").update(published=True)
        legal=next(r for r in release_report(now=now)["external_evidence"] if r["id"]=="legal")
        self.assertFalse(legal["satisfied"])
        self.assertEqual(legal["status"],"partial")

    @override_settings(SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False)
    def test_unknown_future_or_missing_price_is_not_fresh(self):
        user=get_user_model().objects.create_user("release-freshness")
        now=timezone.now()
        store=GuardAccount.objects.create(user=user,marketplace="wb",enabled=True,
            last_check_at=now,token_ciphertext="opaque")
        item=Product.objects.create(account=store,nm_id=43,price=100,discounted_price=90,checked_at=now)
        def wb_ok():
            return next(c["ok"] for c in release_report(now=now)["checks"] if c["id"]=="wb")
        self.assertTrue(wb_ok())
        for fields in ({"checked_at":now-timedelta(days=2)},{"checked_at":now+timedelta(days=1)},
                       {"checked_at":now,"price":None}, {"checked_at":now,"price":100,"discounted_price":None}):
            Product.objects.filter(pk=item.pk).update(**fields)
            self.assertFalse(wb_ok())


    def test_require_ready_for_owner_is_separate_from_go(self):
        with self.assertRaises(CommandError):
            call_command("nosale_release_check","--require-ready-for-owner",stdout=StringIO())
        report=dict(as_of="fixture",scope="Standard",decision="READY_FOR_OWNER_DECISION",
            checks=[],external_evidence=[],historical_observations={},ready_for_owner_decision=True,public_go=False)
        with patch("billing.management.commands.nosale_release_check.release_report",return_value=report):
            call_command("nosale_release_check","--require-ready-for-owner",stdout=StringIO())
            with self.assertRaises(CommandError):
                call_command("nosale_release_check","--require-public-go",stdout=StringIO())

    def test_obsolete_tiers_and_formula_draft_do_not_satisfy_formula_rollout(self):
        from .models import StandardTierOffer, PricingFormulaRevision
        PricingFormulaRevision.objects.create(base_kopecks=59900,
            plan_coefficients={"standard":10000},
            scale_bands=[{"min_products":0,"multiplier_bps":10000}],
            expense_markup_bps=15000,tolerance_percent=15)
        StandardTierOffer.objects.filter(tier="s").update(published=True)
        report=release_report()
        check=next(c for c in report["checks"] if c["id"]=="standard_formula_rollout")
        self.assertFalse(check["ok"])
        self.assertIn("draft_revisions=1",check["evidence"])
        self.assertIn("legacy_published_bands=1",check["evidence"])
        self.assertFalse(report["public_go"])
