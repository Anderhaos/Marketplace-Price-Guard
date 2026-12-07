from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from django.urls import reverse
from django.db import transaction
from guard.models import GuardAccount, Product
from .models import AccessGrant, OwnerTariffOffer, StandardTierOffer
from .service import create_checkout, apply_verified_event
from .standard_tiers import CatalogTooLarge
from .tochka import AcquiringUnavailable
from .plans import tariff_offers
from .marketplace_limits import selected_limits, check_connection, check_initial_import, lock_customer, TariffLimitReached
from .access import has_plan_capability

@override_settings(TOCHKA_BILLING_ENABLED=True,TOCHKA_MERCHANT_ID="merchant",
    TOCHKA_CUSTOMER_CODE="customer",SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,REQUIRE_EMAIL_VERIFICATION=False)
class StandardTiersTests(TestCase):
    def setUp(self):
        self.user=get_user_model().objects.create_user(username="tier-seller",email="seller@example.org")
        self.base=OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        OwnerTariffOffer.objects.create(slug="smart",name="Smart",price_kopeks=99000,enabled=False)
        for t,n,p in [("s",100,None),("m",1000,129000),("l",10000,399000)]:
            StandardTierOffer.objects.update_or_create(tier=t,defaults=dict(max_products=n,price_kopeks=p,published=False))
        self.bank=patch("billing.service.create_tochka_link",side_effect=lambda p:("https://merch.tochka.com/order/test",f"op-{p.pk}"))
        self.link=self.bank.start(); self.addCleanup(self.bank.stop)
    def publish(self,*tiers):
        StandardTierOffer.objects.filter(pk__in=tiers).update(published=True)
    def event(self,p,status="APPROVED"):
        return {"data":{"webhookType":"acquiringInternetPayment","operationId":p.operation_id,"paymentLinkId":str(p.pk),
            "merchantId":"merchant","customerCode":"customer","amount":str(p.amount_rubles),"status":status}}
    def test_drafts_do_not_change_standard_or_allow_m(self):
        self.assertEqual([x["slug"] for x in tariff_offers() ],["standard"])
        self.assertIsNone(selected_limits(self.user.pk))
        p=create_checkout(self.user.pk)
        self.assertEqual((p.amount_kopeks,p.standard_tier,p.standard_max_products),(59900,"",None))
        with self.assertRaises(AcquiringUnavailable):
            create_checkout(self.user.pk,plan="standard_m")
    def test_purchase_immutable_and_shared_features_refund(self):
        self.publish("s","m","l")
        self.assertEqual([x["slug"] for x in tariff_offers() ],["standard","standard_m","standard_l"])
        p=create_checkout(self.user.pk,plan="standard_m")
        self.assertEqual((p.plan,p.standard_tier,p.standard_max_products,p.amount_kopeks),("standard","m",1000,129000))
        self.assertEqual(create_checkout(self.user.pk,plan="standard_m").pk,p.pk)
        StandardTierOffer.objects.filter(pk="m").update(max_products=1200,price_kopeks=139000)
        q=create_checkout(self.user.pk,plan="standard_m")
        self.assertNotEqual(q.pk,p.pk)
        StandardTierOffer.objects.filter(pk="m").update(published=False)
        self.assertEqual(apply_verified_event(self.event(p)),"activated")
        self.assertEqual(apply_verified_event(self.event(p)),"duplicate")
        g=AccessGrant.objects.get(user=self.user)
        self.assertEqual((g.plan,g.standard_tier,g.standard_max_products),("standard","m",1000))
        self.assertEqual(selected_limits(self.user.pk).max_products,1000)
        self.assertTrue(has_plan_capability(self.user.pk,"discount_guard"))
        self.assertFalse(has_plan_capability(self.user.pk,"store_advice"))
        self.assertEqual(apply_verified_event(self.event(p,"REFUNDED")),"refunded")
        self.assertFalse(has_plan_capability(self.user.pk,"discount_guard"))
    def test_single_store_grandfather_and_initial_cap(self):
        self.publish("s")
        a=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing")
        b=GuardAccount.objects.create(user=self.user,marketplace="ozon",token_ciphertext="existing")
        c=GuardAccount.objects.create(user=self.user,marketplace="wb")
        with transaction.atomic():
            lock_customer(self.user.pk)
            check_connection(self.user.pk,a)
            check_connection(self.user.pk,b)
            with self.assertRaises(TariffLimitReached):
                check_connection(self.user.pk,c)
            check_initial_import(c,100)
            with self.assertRaises(TariffLimitReached):
                check_initial_import(c,101)
        self.assertEqual(GuardAccount.objects.filter(user=self.user,token_ciphertext__gt="").count(),2)
    def test_downgrade_and_deferred_switch(self):
        self.publish("s","m")
        a=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing",initial_sync_completed_at=timezone.now())
        Product.objects.bulk_create([Product(account=a,nm_id=i) for i in range(1,102)])
        with self.assertRaises(CatalogTooLarge):
            create_checkout(self.user.pk)
        self.link.assert_not_called()
        p=create_checkout(self.user.pk,plan="standard_m")
        old=AccessGrant.objects.create(user=self.user,source="admin",source_ref="old-tier",plan="standard",ends_at=timezone.now()+timedelta(days=2))
        self.assertEqual(apply_verified_event(self.event(p)),"activated")
        new=AccessGrant.objects.get(source="payment")
        self.assertEqual(new.starts_at,old.ends_at)
        self.assertIsNone(selected_limits(self.user.pk).max_products)
        self.assertEqual(selected_limits(self.user.pk).max_stores,1)
        self.assertFalse(next(x for x in tariff_offers(self.user.pk) if x["slug"]=="standard")["can_buy"])
    def test_seller_cannot_publish_or_create_second_slot(self):
        self.publish("s")
        GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing")
        self.client.force_login(self.user)
        response=self.client.post(reverse("stores"),{"name":"new"})
        self.assertIn(response.status_code,(302,403))
        self.assertEqual(GuardAccount.objects.filter(user=self.user).count(),1)
        response=self.client.get(reverse("admin:billing_standardtieroffer_changelist"))
        self.assertIn(response.status_code,(302,403))
