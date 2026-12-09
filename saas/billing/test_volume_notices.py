from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from guard.models import GuardAccount, Product
from guard.notifications_feed import notification_page, unread_notification_groups
from push.models import NotificationPreference, PushMessage, PushSubscription, PushDelivery
from .models import (AccessGrant, FormulaPaymentSnapshot, MarketplacePriceRevision,
                     MarketplacePriceSelection, OwnerOperationsSettings,
                     OwnerTariffOffer, PricingFormulaRevision, SubscriptionPayment)
from .formula_checkout import prepare_standard_quote, record_formula_snapshot
from .service import apply_verified_event
from .volume_notices import queue_paid_volume_notices


@override_settings(TOCHKA_MERCHANT_ID="merchant", TOCHKA_CUSTOMER_CODE="customer",
                   SAAS_PIN_AUTH_ENABLED=False)
class PaidVolumeNoticeTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="volume-seller")
        self.other = User.objects.create_user(username="volume-other")
        self.policy = PricingFormulaRevision.objects.create(base_kopecks=59900,
            plan_coefficients={"standard":10000},
            scale_bands=[{"min_products":0,"multiplier_bps":10000}],
            expense_markup_bps=15000,tolerance_percent=15)
        revision = MarketplacePriceRevision.objects.create(effective_date=timezone.localdate(),
            source_sha256="b"*64,rules=[])
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=revision)
        self.store = GuardAccount.objects.create(user=self.user,marketplace="wb",
            token_ciphertext="fixture",external_store_identity="a"*64,
            initial_sync_completed_at=timezone.now(),interval_minutes=60)
        Product.objects.bulk_create([Product(account=self.store,nm_id=i) for i in range(1,101)])
        self.synthetic_cost = dict(known_kopecks=100,full_cost_kopecks=201,
            full_cost_source_fingerprint="c"*64,unknown_methods=[],excluded_methods=[],
            unsupported=False,truncated=False)
        self.payment,self.grant = self.pay()
        self.now = timezone.now()

    def pay(self):
        # Synthetic cost source exercises the verified ledger contract only.
        with patch("billing.formula_checkout.standard_forecast",return_value=self.synthetic_cost):
            q,digest = prepare_standard_quote(self.user.pk,self.policy)
            p = SubscriptionPayment.objects.create(user=self.user,amount_kopeks=q["amount_kopecks"])
            record_formula_snapshot(p.pk,self.user.pk,self.policy,digest)
        self.assertEqual(apply_verified_event(self.event(p)),"activated")
        return p,AccessGrant.objects.get(source_ref=f"nosale:tochka:{p.pk}")

    def event(self,p,status="APPROVED"):
        return {"data":{"webhookType":"acquiringInternetPayment","operationId":f"op-{p.pk}",
            "paymentLinkId":str(p.pk),"merchantId":"merchant","customerCode":"customer",
            "amount":str(p.amount_rubles),"status":status}}

    def grow(self,n):
        Product.objects.bulk_create([Product(account=self.store,nm_id=i) for i in range(101,n+1)])

    def test_exact_tolerance_dedup_and_isolated_inbox_without_billing_mutation(self):
        self.grow(115)
        self.assertEqual(queue_paid_volume_notices(now=self.now),0)
        Product.objects.create(account=self.store,nm_id=116)
        before=list(AccessGrant.objects.values())
        with patch("guard.wb.WBClient") as wb, patch("billing.service.create_tochka_link") as bank:
            self.assertEqual(queue_paid_volume_notices(now=self.now),1)
            self.assertEqual(queue_paid_volume_notices(now=self.now),0)
            wb.assert_not_called()
            bank.assert_not_called()
        msg=PushMessage.objects.get(volume_grant=self.grant)
        self.assertEqual(msg.user_id,self.user.pk)
        self.assertEqual(msg.kind,"volume")
        self.assertIn("115",msg.body)
        self.assertIn("116",msg.body)
        self.assertEqual(unread_notification_groups(self.user),1)
        self.assertEqual(unread_notification_groups(self.other),0)
        self.assertEqual(notification_page(self.user)["notification_counts"]["reports"],1)
        self.assertEqual(before,list(AccessGrant.objects.values()))
        self.assertEqual(SubscriptionPayment.objects.count(),1)

    def test_unknown_catalogue_future_grant_and_refund_do_not_notify(self):
        self.grow(116)
        GuardAccount.objects.filter(pk=self.store.pk).update(wb_reconnecting=True)
        self.assertEqual(queue_paid_volume_notices(now=self.now),0)
        GuardAccount.objects.filter(pk=self.store.pk).update(wb_reconnecting=False)
        new_payment,new_grant=self.pay()
        self.assertGreaterEqual(new_grant.starts_at,self.grant.ends_at)
        # Old grant is still the paid baseline; no future grant notice.
        self.assertEqual(queue_paid_volume_notices(now=self.now),1)
        self.assertFalse(PushMessage.objects.filter(volume_grant=new_grant).exists())
        self.assertEqual(apply_verified_event(self.event(new_payment,"REFUNDED")),"refunded")
        self.assertEqual(queue_paid_volume_notices(now=new_grant.starts_at+timedelta(seconds=1)),0)

    def test_preferences_and_new_period_notice(self):
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"instant_events_enabled":True})
        NotificationPreference.objects.create(user=self.user,instant_enabled=False)
        PushSubscription.objects.create(user=self.user,endpoint="https://fcm.googleapis.com/fcm/send/fixture",
                                        p256dh="fixture",auth="fixture")
        self.grow(116)
        self.assertEqual(queue_paid_volume_notices(now=self.now),1)
        self.assertEqual(PushDelivery.objects.count(),0)
        _,renewal=self.pay()
        Product.objects.bulk_create([Product(account=self.store,nm_id=i) for i in range(117,135)])
        NotificationPreference.objects.filter(user=self.user).update(instant_enabled=True)
        # 116 * 1.15 = 133.4; 134 exceeds the newly paid baseline.
        self.assertEqual(queue_paid_volume_notices(now=renewal.starts_at+timedelta(seconds=1)),1)
        self.assertEqual(PushMessage.objects.filter(kind="volume").count(),2)
        self.assertEqual(PushDelivery.objects.filter(message__volume_grant=renewal).count(),1)

    def test_legacy_and_corrupt_snapshot_are_not_paid_baselines(self):
        self.grow(116)
        FormulaPaymentSnapshot.objects.filter(payment=self.payment).update(fingerprint="0"*64)
        legacy=SubscriptionPayment.objects.create(user=self.other,amount_kopeks=59900)
        apply_verified_event(self.event(legacy))
        self.assertEqual(queue_paid_volume_notices(now=timezone.now()),0)
        self.assertFalse(PushMessage.objects.exists())

    def test_effective_smart_and_disabled_notifications_suppress_notice(self):
        self.grow(116)
        smart=AccessGrant.objects.create(user=self.user,source="admin",source_ref="smart-fixture",
            plan="smart",starts_at=self.now-timedelta(minutes=1),ends_at=self.now+timedelta(days=1))
        self.assertEqual(queue_paid_volume_notices(now=self.now),0)
        smart.delete()
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,
                                        enabled=True,features=["discount_guard"])
        self.assertEqual(queue_paid_volume_notices(now=self.now),0)
        self.assertFalse(PushMessage.objects.exists())
