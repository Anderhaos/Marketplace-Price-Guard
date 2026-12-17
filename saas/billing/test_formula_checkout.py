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
from .service import apply_verified_event, create_formula_checkout, create_checkout
from .tochka import InvalidWebhook, AcquiringUnavailable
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
            self.assertEqual(q["amount_kopecks"],59900)
            self.assertEqual(q["version"],2)
            self.assertEqual(q["resource_charge_kopecks"],0)
            self.assertEqual(q["resource_cost_kopecks"],201)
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
        self.assertEqual(paid_volume_status(grant,116)["paid_amount_kopecks"],59900)
        self.assertIsNone(paid_volume_status(grant,None))
        self.assertIsNone(paid_volume_status(grant,116,now=grant.ends_at+timedelta(seconds=1)))
        self.assertEqual(apply_verified_event(self.event(payment,"REFUNDED")),"refunded")
        grant.refresh_from_db()
        self.assertIsNone(paid_volume_status(grant,116))

    def test_legacy_additive_snapshot_keeps_original_bank_amount(self):
        from .formula_checkout import validate_snapshot
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture):
            q,_=self.quote()
        legacy={**q,"version":1,"resource_charge_kopecks":302,"amount_kopecks":60202}
        payment=self.invoice(legacy)
        snap=FormulaPaymentSnapshot.objects.create(payment=payment,policy=self.policy,
            provider_revision=self.revision,payload=legacy,fingerprint=fingerprint(legacy))
        validate_snapshot(snap)
        self.assertEqual(apply_verified_event(self.event(payment)),"activated")
        self.assertEqual(paid_volume_status(AccessGrant.objects.get(user=self.user),100)["paid_amount_kopecks"],60202)
        self.assertEqual(apply_verified_event(self.event(payment,"REFUNDED")),"refunded")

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

    @override_settings(TOCHKA_BILLING_ENABLED=True)
    def test_formula_adapter_records_snapshot_before_bank_and_reuses_link(self):
        from .models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",
                                        price_kopeks=59900,enabled=True)
        Product.objects.create(account=self.store,nm_id=101)
        def bank(payment):
            snapshot=FormulaPaymentSnapshot.objects.get(payment=payment)
            self.assertEqual(snapshot.payload["amount_kopecks"],payment.amount_kopeks)
            self.assertEqual(payment.amount_kopeks,89900)
            return "https://merch.tochka.com/order/test",f"op-{payment.pk}"
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=bank) as link:
            _,digest=self.quote()
            p=create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint=digest)
            self.assertEqual(create_formula_checkout(self.user.pk,policy=self.policy,
                             expected_fingerprint=digest).pk,p.pk)
            link.assert_called_once()
            self.assertFalse(AccessGrant.objects.exists())
            self.assertEqual(apply_verified_event(self.event(p)),"activated")
            previous=AccessGrant.objects.get(user=self.user)
            # New catalogue below prior size: renew at its new calculation
            # (cross a scale boundary; expenses do not change price within a band).
            Product.objects.filter(account=self.store,nm_id__gt=50).update(active=False)
            with patch("billing.formula_checkout.standard_forecast",return_value={
                    **self.complete_fixture,"full_cost_kopecks":100,
                    "full_cost_source_fingerprint":"d"*64}):
                q2,digest2=self.quote()
                self.assertLess(q2["amount_kopecks"],p.amount_kopeks)
                link.side_effect=lambda p:("https://merch.tochka.com/order/test",f"op-{p.pk}")
                renewal=create_formula_checkout(self.user.pk,policy=self.policy,
                                                expected_fingerprint=digest2)
            self.assertEqual(renewal.amount_kopeks,q2["amount_kopecks"])
            self.assertEqual(apply_verified_event(self.event(renewal)),"activated")
            next_grant=AccessGrant.objects.get(source_ref=f"nosale:tochka:{renewal.pk}")
            self.assertEqual(next_grant.starts_at,previous.ends_at)
            previous.refresh_from_db()
            self.assertIsNone(previous.revoked_at)
            p.refresh_from_db()
            self.assertEqual(p.amount_kopeks,89900)
            self.assertEqual(FormulaPaymentSnapshot.objects.get(payment=renewal).payload["products"],50)

    @override_settings(TOCHKA_BILLING_ENABLED=True)
    def test_formula_adapter_rejects_stale_unknown_or_conflicting_quote(self):
        from .models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        with patch("billing.service.create_tochka_link") as bank:
            with self.assertRaises(FormulaQuoteUnavailable):
                create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint="0"*64)
            with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture):
                q,digest=self.quote()
                with self.assertRaises(FormulaQuoteUnavailable):
                    create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint="0"*64)
                self.assertFalse(SubscriptionPayment.objects.exists())
                SubscriptionPayment.objects.create(user=self.user,amount_kopeks=59900,
                    link_expires_at=timezone.now()+timedelta(minutes=30),
                    operation_id="legacy-op",payment_url="https://merch.tochka.com/order/legacy")
                with self.assertRaises(FormulaQuoteUnavailable):
                    create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint=digest)
            bank.assert_not_called()
        self.assertFalse(FormulaPaymentSnapshot.objects.exists())

    @override_settings(TOCHKA_BILLING_ENABLED=True)
    def test_formula_adapter_timeout_persists_snapshot_and_blocks_resend(self):
        from .models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=AcquiringUnavailable("timeout")) as bank:
            _,digest=self.quote()
            with self.assertRaises(AcquiringUnavailable):
                create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint=digest)
            p=SubscriptionPayment.objects.get()
            self.assertEqual(p.status,"failed")
            self.assertEqual(p.formula_snapshot.fingerprint,digest)
            with self.assertRaises(FormulaQuoteUnavailable):
                create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint=digest)
            bank.assert_called_once()
        self.assertEqual(apply_verified_event(self.event(p)),"activated")

    @override_settings(TOCHKA_BILLING_ENABLED=True)
    def test_legacy_checkout_does_not_reuse_formula_invoice_at_equal_price(self):
        from .models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=lambda p:(
                 "https://merch.tochka.com/order/test",f"op-{p.pk}")) as bank:
            _,digest=self.quote()
            formula=create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint=digest)
            # The fixed route must neither reinterpret the formula link nor
            # issue a parallel payable Standard invoice.
            with self.assertRaises(FormulaQuoteUnavailable):
                create_checkout(self.user.pk)
            self.assertEqual(bank.call_count,1)
            SubscriptionPayment.objects.filter(pk=formula.pk).update(
                link_expires_at=timezone.now()-timedelta(seconds=1))
            legacy=create_checkout(self.user.pk)
            self.assertNotEqual(formula.pk,legacy.pk)
            self.assertFalse(FormulaPaymentSnapshot.objects.filter(payment=legacy).exists())
            self.assertEqual(bank.call_count,2)

    @override_settings(TOCHKA_BILLING_ENABLED=True)
    def test_bank_approval_during_link_creation_is_not_overwritten(self):
        from .models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        def bank(payment):
            self.assertTrue(FormulaPaymentSnapshot.objects.filter(payment=payment).exists())
            self.assertEqual(apply_verified_event(self.event(payment)),"activated")
            raise AcquiringUnavailable("response lost after approval")
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=bank):
            _,digest=self.quote()
            with self.assertRaises(AcquiringUnavailable):
                create_formula_checkout(self.user.pk,policy=self.policy,expected_fingerprint=digest)
        payment=SubscriptionPayment.objects.get()
        self.assertEqual(payment.status,"paid")
        self.assertEqual(AccessGrant.objects.filter(user=self.user,revoked_at__isnull=True).count(),1)
