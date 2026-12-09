from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import (AccessGrant, FormulaPaymentSnapshot, MarketplacePriceRevision,
                     MarketplacePriceSelection, PricingFormulaRevision, SubscriptionPayment)
from .formula_checkout import (FormulaQuoteUnavailable, fingerprint, paid_volume_status,
                               prepare_standard_quote, record_formula_snapshot)
from .service import apply_verified_event
from .tochka import InvalidWebhook
from guard.models import GuardAccount, Product


@override_settings(TOCHKA_MERCHANT_ID="merchant", TOCHKA_CUSTOMER_CODE="customer")
class FormulaCheckoutTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="formula-buyer")
        self.other = get_user_model().objects.create_user(username="formula-other")
        self.policy = PricingFormulaRevision.objects.create(base_kopecks=59900,
            plan_coefficients={"standard":10000},
            scale_bands=[{"min_products":0,"multiplier_bps":10000},
                         {"min_products":101,"multiplier_bps":15000}],
            expense_markup_bps=15000, tolerance_percent=15)
        self.revision = MarketplacePriceRevision.objects.create(
            effective_date=timezone.localdate(), source_sha256="b"*64, rules=[])
        MarketplacePriceSelection.objects.create(marketplace="wb", revision=self.revision)
        self.store = GuardAccount.objects.create(user=self.user, marketplace="wb",
            token_ciphertext="fixture", external_store_identity="a"*64,
            initial_sync_completed_at=timezone.now(), interval_minutes=60)
        Product.objects.bulk_create([Product(account=self.store,nm_id=i) for i in range(1,101)])
        self.complete_fixture = dict(known_kopecks=100,full_cost_kopecks=201,
            full_cost_source_fingerprint="c"*64,unknown_methods=[],excluded_methods=[],
            unsupported=False,truncated=False)

    def quote(self):
        return prepare_standard_quote(self.user.pk,self.policy)

    def invoice(self, q):
        return SubscriptionPayment.objects.create(user=self.user,amount_kopeks=q["amount_kopecks"])

    def event(self,p,status="APPROVED"):
        return {"data":{"webhookType":"acquiringInternetPayment","operationId":f"op-{p.pk}",
            "paymentLinkId":str(p.pk),"merchantId":"merchant","customerCode":"customer",
            "amount":str(p.amount_rubles),"status":status}}

    def test_real_current_cost_source_cannot_issue_complete_quote(self):
        with patch("billing.service.create_tochka_link") as bank:
            with self.assertRaises(FormulaQuoteUnavailable):
                self.quote()
        bank.assert_not_called()
        self.assertEqual(SubscriptionPayment.objects.count(),0)
        self.assertEqual(FormulaPaymentSnapshot.objects.count(),0)

    def test_complete_source_fixture_snapshot_and_active_paid_baseline(self):
        # Synthetic cost evidence validates the contract, not provider charges.
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture):
            q,digest=self.quote()
            self.assertEqual(q["amount_kopecks"],60202)
            self.assertEqual(fingerprint(q),digest)
            payment=self.invoice(q)
            snap=record_formula_snapshot(payment.pk,self.user.pk,self.policy,digest)
            self.assertEqual(record_formula_snapshot(payment.pk,self.user.pk,self.policy,digest).pk,snap.pk)
        with self.assertRaises(ValidationError):
            snap.save()
        self.assertEqual(apply_verified_event(self.event(payment)),"activated")
        self.assertEqual(apply_verified_event(self.event(payment)),"duplicate")
        grant=AccessGrant.objects.get(user=self.user)
        self.assertFalse(paid_volume_status(grant,115)["exceeds"])
        self.assertTrue(paid_volume_status(grant,116)["exceeds"])
        # A new draft must not reprice or reset the paid baseline.
        PricingFormulaRevision.objects.create(base_kopecks=90000,
            plan_coefficients={"standard":10000},
            scale_bands=[{"min_products":0,"multiplier_bps":10000}],
            expense_markup_bps=10000,tolerance_percent=50)
        self.assertTrue(paid_volume_status(grant,116)["exceeds"])
        self.assertEqual(paid_volume_status(grant,116)["paid_amount_kopecks"],60202)
        self.assertIsNone(paid_volume_status(grant,None))
        self.assertIsNone(paid_volume_status(grant,116,now=grant.ends_at+timedelta(seconds=1)))
        self.assertEqual(apply_verified_event(self.event(payment,"REFUNDED")),"refunded")
        grant.refresh_from_db()
        self.assertIsNone(paid_volume_status(grant,116))

    def test_partial_or_changed_quote_never_persists(self):
        for changes in (dict(full_cost_kopecks=None),dict(full_cost_source_fingerprint=None),
                        dict(unknown_methods=["GET x"]),dict(truncated=True),
                        dict(excluded_methods=["GET y"]),dict(full_cost_kopecks=99)):
            with patch("billing.formula_checkout.standard_forecast",
                       return_value={**self.complete_fixture,**changes}):
                with self.assertRaises(FormulaQuoteUnavailable):
                    self.quote()
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture):
            q,digest=self.quote()
            payment=self.invoice(q)
            Product.objects.create(account=self.store,nm_id=101)
            with self.assertRaises(FormulaQuoteUnavailable):
                record_formula_snapshot(payment.pk,self.user.pk,self.policy,digest)
            with self.assertRaises(SubscriptionPayment.DoesNotExist):
                record_formula_snapshot(payment.pk,self.other.pk,self.policy,digest)
            q2,digest2=self.quote()
            self.assertNotEqual(digest,digest2)
            self.assertGreater(q2["amount_kopecks"],q["amount_kopecks"])
            with self.assertRaises(ValidationError):
                record_formula_snapshot(payment.pk,self.user.pk,self.policy,digest2)
        self.assertFalse(FormulaPaymentSnapshot.objects.exists())

    def test_corrupted_snapshot_blocks_approval_but_not_refund(self):
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture):
            q,digest=self.quote()
            payment=self.invoice(q)
            snap=record_formula_snapshot(payment.pk,self.user.pk,self.policy,digest)
        FormulaPaymentSnapshot.objects.filter(pk=snap.pk).update(fingerprint="0"*64)
        with self.assertRaises(InvalidWebhook):
            apply_verified_event(self.event(payment))
        self.assertFalse(AccessGrant.objects.exists())
        self.assertEqual(apply_verified_event(self.event(payment,"REFUNDED")),"refunded")
