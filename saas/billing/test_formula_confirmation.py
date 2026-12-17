from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.core import signing
from django.template.loader import render_to_string

from .test_formula_checkout import FormulaCheckoutTests
from .models import (OwnerTariffOffer, StandardFormulaSelection, SubscriptionPayment,
                     FormulaPaymentSnapshot, FormulaCheckoutConfirmation, AccessGrant)
from .formula_confirmation import SALT, verify_confirmation
from .formula_checkout import FormulaQuoteUnavailable
from .plans import tariff_offers
from .service import create_checkout, apply_verified_event
from guard.models import Product
from django.utils import timezone
from datetime import timedelta
from .tochka import AcquiringUnavailable


@override_settings(TOCHKA_BILLING_ENABLED=True, SAAS_PIN_AUTH_ENABLED=False,
                   REQUIRE_EMAIL_VERIFICATION=False)
class FormulaConfirmationTests(FormulaCheckoutTests):
    def select(self):
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",
                                        price_kopeks=59900,enabled=True)
        OwnerTariffOffer.objects.create(slug="smart",name="Smart",
                                        price_kopeks=99000,enabled=False)
        StandardFormulaSelection.objects.create(revision=self.policy, pilot_user_ids=[self.user.pk])
        self.client.force_login(self.user)

    def offer(self):
        return next(x for x in tariff_offers(self.user.pk) if x["slug"]=="standard")

    def test_pilot_rechecks_membership_after_confirmation_and_never_falls_back(self):
        self.select()
        with patch("billing.formula_checkout.standard_forecast", return_value=self.complete_fixture), \
                patch("billing.service.create_tochka_link") as bank:
            token = self.offer()["formula_confirmation"]
            self.assertTrue(token)
            self.assertFalse(tariff_offers(self.other.pk)[0]["can_buy"])
            StandardFormulaSelection.objects.update(pilot_user_ids=[])
            self.assertFalse(self.offer()["can_buy"])
            self.client.post(reverse("billing_checkout"),
                             {"plan":"standard", "formula_confirmation":token})
            with self.assertRaises(FormulaQuoteUnavailable):
                create_checkout(self.user.pk)
            bank.assert_not_called()
        self.assertFalse(SubscriptionPayment.objects.exists())

    def test_selection_not_seeded_and_unknown_cost_not_fixed_price(self):
        self.assertFalse(StandardFormulaSelection.objects.exists())
        self.select()
        self.assertFalse(self.offer()["can_buy"])
        self.assertIsNone(self.offer()["price_rub"])
        with patch("billing.service.create_tochka_link") as bank:
            with self.assertRaises(FormulaQuoteUnavailable):
                create_checkout(self.user.pk)
            self.client.post(reverse("billing_checkout"),{"plan":"standard"})
            bank.assert_not_called()
        self.assertFalse(SubscriptionPayment.objects.exists())

    def test_same_exact_price_on_both_purchase_forms_and_confirmed_checkout(self):
        self.select()
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=lambda p:(
                 "https://merch.tochka.com/order/test", f"op-{p.pk}")) as bank:
            offer=self.offer()
            self.assertEqual(offer["price_kopeks"],59900)
            token=offer["formula_confirmation"]
            for template,context in (
                ("billing/payment_options.html",{"tariff_offers":[offer],"billing_enabled":True}),
                ("guard/trial_expired_dialog.html",{"seller_trial_offers":[offer],"seller_trial_payment_available":True}),
            ):
                html=render_to_string(template,context)
                self.assertIn('name="formula_confirmation"',html)
                self.assertIn(token,html)
                self.assertIn("синхронизация WB включена",html)
                self.assertNotIn("599,00",html)
            response=self.client.post(reverse("billing_checkout"),{"plan":"standard","formula_confirmation":token})
            self.assertEqual(response.status_code,302)
            payment=SubscriptionPayment.objects.get()
            self.assertEqual(payment.amount_kopeks,59900)
            self.assertTrue(FormulaPaymentSnapshot.objects.filter(payment=payment).exists())
            self.assertIn("checkout=1",response.url)
            bank.assert_called_once()

    def test_foreign_stale_tampered_expired_and_withdrawn_confirmation(self):
        self.select()
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link") as bank:
            token=self.offer()["formula_confirmation"]
            with self.assertRaises(FormulaQuoteUnavailable):
                verify_confirmation(token,self.other.pk,self.policy)
            with self.assertRaises(FormulaQuoteUnavailable):
                verify_confirmation(token+"x",self.user.pk,self.policy)
            with patch("billing.formula_confirmation.MAX_AGE",-1):
                with self.assertRaises(FormulaQuoteUnavailable):
                    verify_confirmation(token,self.user.pk,self.policy)
            Product.objects.create(account=self.store,nm_id=101)
            self.client.post(reverse("billing_checkout"),{"plan":"standard","formula_confirmation":token})
            self.client.post(reverse("billing_checkout"),{"plan":"standard_m","formula_confirmation":token})
            StandardFormulaSelection.objects.all().delete()
            self.client.post(reverse("billing_checkout"),{"plan":"standard","formula_confirmation":token})
            bank.assert_not_called()
            self.assertFalse(SubscriptionPayment.objects.exists())

    def test_consumed_confirmation_replay_after_approval_cannot_buy_renewal(self):
        self.select()
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=lambda p:(
                 "https://merch.tochka.com/order/test", f"op-{p.pk}")) as bank:
            token=self.offer()["formula_confirmation"]
            second=self.offer()["formula_confirmation"]
            self.assertNotEqual(token,second)
            def post(value):
                return self.client.post(reverse("billing_checkout"),
                    {"plan":"standard","formula_confirmation":value})
            first=post(token)
            self.assertEqual(post(second).url,first.url)
            payment=SubscriptionPayment.objects.get()
            self.assertEqual(FormulaCheckoutConfirmation.objects.filter(payment=payment).count(),2)
            self.assertEqual(apply_verified_event(self.event(payment)),"activated")
            # Even a new catalogue size cannot turn replay into a new purchase.
            Product.objects.create(account=self.store,nm_id=101)
            self.assertEqual(post(token).url,first.url)
            self.assertEqual(post(second).url,first.url)
            self.assertEqual(SubscriptionPayment.objects.count(),1)
            bank.assert_called_once()
            renewal=post(self.offer()["formula_confirmation"])
            self.assertNotEqual(renewal.url,first.url)
            self.assertEqual(bank.call_count,2)
            self.assertEqual(SubscriptionPayment.objects.count(),2)
            self.assertEqual(AccessGrant.objects.count(),1)

    def test_consumed_failed_or_refunded_confirmation_is_never_resent(self):
        self.select()
        with patch("billing.formula_checkout.standard_forecast",return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link",side_effect=AcquiringUnavailable("timeout")) as bank:
            token=self.offer()["formula_confirmation"]
            data={"plan":"standard","formula_confirmation":token}
            self.client.post(reverse("billing_checkout"),data)
            payment=SubscriptionPayment.objects.get()
            SubscriptionPayment.objects.filter(pk=payment.pk).update(
                link_expires_at=timezone.now()-timedelta(seconds=1))
            self.client.post(reverse("billing_checkout"),data)
            bank.assert_called_once()
            self.assertEqual(apply_verified_event(self.event(payment)),"activated")
            self.assertEqual(apply_verified_event(self.event(payment,"REFUNDED")),"refunded")
            self.client.post(reverse("billing_checkout"),data)
            bank.assert_called_once()
            self.assertEqual(SubscriptionPayment.objects.count(),1)
            self.assertEqual(AccessGrant.objects.filter(revoked_at__isnull=True).count(),0)

    def test_operator_pilot_dry_run_apply_and_freeze(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from .public_standard import public_standard_context
        cmd = "billing.management.commands.nosale_standard_rollout."
        source = "https://github.com/Anderhaos/Marketplace-Price-Guard/issues/12#issuecomment-456"
        opts = dict(revision=self.policy.pk, owner_decision=source)
        self.select()
        StandardFormulaSelection.objects.all().delete()
        checks = [dict(id=k, ok=True) for k in ("security","owner","wb","offers",
            "bank_fiscal","wb_secret","wb_price_catalog")]
        with patch(cmd+"current_review", return_value={"source":"fixture"}), \
             patch(cmd+"release_report", return_value=dict(checks=checks,ready_for_owner_decision=False)), \
             patch("billing.formula_checkout.standard_forecast", return_value=self.complete_fixture), \
             patch("billing.service.create_tochka_link") as bank:
            call_command("nosale_standard_rollout","pilot",seller=[self.user.pk],**opts)
            self.assertFalse(StandardFormulaSelection.objects.exists())
            call_command("nosale_standard_rollout","pilot",seller=[self.user.pk],apply=True,**opts)
            self.assertTrue(self.offer()["can_buy"])
            self.assertFalse(public_standard_context()["public_standard_formula"])
            with self.assertRaises(CommandError):
                call_command("nosale_standard_rollout","public",apply=True,**opts)
            with patch(cmd+"release_report", return_value=dict(ready_for_owner_decision=True)):
                with self.assertRaises(CommandError):
                    call_command("nosale_standard_rollout","public",apply=True,**opts)
                call_command("nosale_standard_rollout","public",apply=True,
                             revision=self.policy.pk,owner_decision=source+"7")
                self.assertTrue(public_standard_context()["public_standard_formula"])
            call_command("nosale_standard_rollout","freeze",apply=True,**opts)
            self.assertFalse(self.offer()["can_buy"])
            self.assertFalse(StandardFormulaSelection.objects.get().public)
            bank.assert_not_called()
