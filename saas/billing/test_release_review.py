from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from nosale_mcp import runtime_evidence as host
from .release_readiness import release_report
from .release_review import _valid, current_review


class ReleaseReviewTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        stamp = int(self.now.timestamp())
        self.row = dict(version=1, sha="a"*40, accepted_at=stamp, verified_at=stamp-1,
            ci_run=1, review_comment=2, rollback_comment=3, runtime_comment=4,
            reviewer_id=5, implementer_id=6, checks={"django-tests": "success",
            "postgres-tests": "success", "browser-e2e": "success",
            "independent_review": "approved", "rollback": "verified", "runtime": "verified"})
        self.status = dict(status="observed", public_health="pass",
            services={k: {"health":"healthy"} for k in host.SERVICES},
            release=dict(checkout_sha="a"*40, tracked_source_verified_at=stamp-1))

    def test_strict_operator_record(self):
        self.assertTrue(_valid(self.row))
        for change in (dict(reviewer_id=6), dict(version=True), dict(sha="main"),
                       dict(checks={}), dict(unexpected="secret"), dict(accepted_at=1),
                       dict(runtime_comment=False), dict(ci_run=-1)):
            self.assertFalse(_valid({**self.row, **change}))

    def test_source_and_health_are_required_and_go_stays_separate(self):
        with patch.object(host, "_read", return_value=(self.row, None)), \
                patch.object(host, "read_status", return_value=self.status):
            report = release_report(now=self.now)
            proof = next(r for r in report["external_evidence"] if r["id"]=="ci_and_review")
            self.assertEqual(proof["status"], "operator_attested")
            self.assertTrue(proof["satisfied"])
            self.assertFalse(report["public_go"])
            self.status["release"]["checkout_sha"] = "b"*40
            self.assertIsNone(current_review(self.now))
            self.status["release"]["checkout_sha"] = "a"*40
            self.status["public_health"] = "fail"
            self.assertIsNone(current_review(self.now))
            self.status["public_health"] = "pass"
            self.status["release"]["tracked_source_verified_at"] = None
            self.assertIsNone(current_review(self.now))

    def test_selected_policy_requires_matching_paid_quote_and_fresh_provider(self):
        from django.contrib.auth import get_user_model
        from .models import (OwnerTariffOffer, MarketplacePriceRevision, MarketplacePriceSelection,
                             PricingFormulaRevision, StandardFormulaSelection, SubscriptionPayment)
        from .test_pricing_formula import policy
        from .test_resource_forecast import rule
        from .formula_checkout import prepare_standard_quote, record_formula_snapshot
        from guard.models import GuardAccount, Product
        user = get_user_model().objects.create_user(username="pilot")
        OwnerTariffOffer.objects.create(slug="standard", name="Standard",
            price_kopeks=59900, enabled=True)
        seller = GuardAccount.objects.create(user=user, marketplace="wb",
            interval_minutes=60, token_ciphertext="fixture", external_store_identity="b"*64,
            initial_sync_completed_at=self.now)
        Product.objects.create(account=seller, nm_id=1)
        provider = MarketplacePriceRevision.objects.create(effective_date=timezone.localdate(),
            source_sha256="b"*64, rules=[
                rule("GET","/api/v2/list/goods/filter","price",20000,77,"response","$.data.listGoods[*]"),
                rule("POST","/content/v2/get/cards/list","cards",5000,49,"response","$.cards[*]"),
                rule("GET","/api/v1/calendar/promotions","calendar",10,45,"call")])
        MarketplacePriceSelection.objects.create(marketplace="wb", revision=provider)
        draft = PricingFormulaRevision.objects.create(**policy())
        StandardFormulaSelection.objects.create(revision=draft)
        def passed():
            report = release_report()
            self.assertFalse(report["public_go"])
            return next(c["ok"] for c in report["checks"] if c["id"]=="standard_formula_rollout")
        self.assertFalse(passed())
        quote, digest = prepare_standard_quote(user.pk, draft)
        payment = SubscriptionPayment.objects.create(user=user, amount_kopeks=quote["amount_kopecks"])
        record_formula_snapshot(payment.pk, user.pk, draft, digest)
        self.assertFalse(passed())
        SubscriptionPayment.objects.filter(pk=payment.pk).update(status="paid", paid_at=timezone.now())
        self.assertTrue(passed())
        MarketplacePriceSelection.objects.filter(marketplace="wb").delete()
        self.assertFalse(passed())
