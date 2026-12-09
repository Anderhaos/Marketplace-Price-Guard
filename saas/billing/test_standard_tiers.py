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
from .standard_tiers import CatalogTooLarge, CatalogUnknown
from .tochka import AcquiringUnavailable
from .plans import tariff_offers
from .marketplace_limits import selected_limits, check_connection, check_initial_import, lock_customer, TariffLimitReached, CatalogLimitReached, remember_catalog_rejection, checkout_catalog_size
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
        GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing",initial_sync_completed_at=timezone.now())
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

    def test_unknown_and_rejected_catalogue_cannot_buy_undersized_band(self):
        self.publish("s","m","l")
        with self.assertRaises(CatalogUnknown):
            create_checkout(self.user.pk,plan="standard_m")
        account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing")
        with self.assertRaises(CatalogUnknown):
            create_checkout(self.user.pk)
        try:
            with transaction.atomic():
                lock_customer(self.user.pk)
                check_initial_import(account,501)
        except CatalogLimitReached as error:
            remember_catalog_rejection(account,error)
        account.refresh_from_db()
        self.assertEqual(checkout_catalog_size(self.user.pk),501)
        self.assertEqual(account.catalog_required_products,501)
        self.assertFalse(Product.objects.filter(account=account).exists())
        with self.assertRaises(CatalogTooLarge):
            create_checkout(self.user.pk)
        self.link.assert_not_called()
        p=create_checkout(self.user.pk,plan="standard_m")
        self.assertEqual(apply_verified_event(self.event(p)),"activated")
        with transaction.atomic():
            lock_customer(self.user.pk)
            check_initial_import(account,501)
        account.refresh_from_db()
        self.assertIsNone(account.catalog_required_products)
    def test_expired_trial_payment_message_distinguishes_catalog_block(self):
        self.publish("s")
        GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing",
            catalog_required_products=501,catalog_required_at=timezone.now(),last_error="Catalog limit")
        from django.template.loader import render_to_string
        from django.test import RequestFactory
        from guard.context_processors import notification_count
        AccessGrant.objects.create(user=self.user,source="trial",source_ref="tier-expired",
            plan="standard",starts_at=timezone.now()-timedelta(days=30),ends_at=timezone.now()-timedelta(days=1))
        request=RequestFactory().get("/")
        request.user=self.user
        request.session={}
        context=notification_count(request)
        self.assertFalse(context["seller_trial_payment_available"])
        self.assertTrue(context["seller_trial_acquiring_configured"])
        html=render_to_string("guard/trial_expired_dialog.html",context)
        self.assertIn("Нет доступного для оплаты предложения",html)
        self.assertNotIn("Эквайринг ещё подключается",html)

    def test_owner_form_confirm_and_published_price_admin(self):
        from .admin import StandardTierOfferForm
        s=StandardTierOffer.objects.get(pk="s")
        data={"tier":"s","max_products":100,"published":"on","price_rub":""}
        self.assertFalse(StandardTierOfferForm(data,instance=s).is_valid())
        form=StandardTierOfferForm({**data,"confirm_publication":"on"},instance=s)
        self.assertTrue(form.is_valid(),form.errors)
        form.save()
        m=StandardTierOffer.objects.get(pk="m")
        data={"tier":"m","max_products":1000,"published":"on","price_rub":"1290","confirm_publication":"on"}
        form=StandardTierOfferForm(data,instance=m)
        self.assertTrue(form.is_valid(),form.errors)
        form.save()
        self.assertEqual(StandardTierOffer.objects.get(pk="m").price_kopeks,129000)
        self.assertEqual(self.base.price_kopeks,59900)

    @override_settings(SAAS_PIN_AUTH_ENABLED=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True)
    def test_blocked_initial_catalog_shows_upgrade_link(self):
        self.publish("s","m")
        account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing",
            catalog_required_products=501,catalog_required_at=timezone.now(),last_error="Catalog limit")
        from django.test import RequestFactory
        from django.contrib.sessions.middleware import SessionMiddleware
        from django.contrib.messages.storage.fallback import FallbackStorage
        from guard.views import dashboard
        request=RequestFactory().get("/")
        request.user=self.user
        SessionMiddleware(lambda r:None).process_request(request)
        request.session["mpno_selected_store_id"]=account.pk
        request._messages=FallbackStorage(request)
        response=dashboard(request)
        self.assertContains(response,"Каталог больше лимита тарифа")
        self.assertContains(response,reverse("subscription"))

    def test_checkout_catalog_excludes_disconnected_and_wrong_market_rows(self):
        from guard.models import OzonProduct
        connected=GuardAccount.objects.create(user=self.user,marketplace="wb",
            token_ciphertext="existing",initial_sync_completed_at=timezone.now())
        disconnected=GuardAccount.objects.create(user=self.user,marketplace="wb")
        Product.objects.create(account=connected,nm_id=1)
        Product.objects.create(account=disconnected,nm_id=2)
        OzonProduct.objects.create(account=connected,product_id=3)
        self.assertEqual(checkout_catalog_size(self.user.pk),1)

    def test_partial_or_reconnecting_catalog_cannot_create_checkout(self):
        self.publish("s")
        account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="existing")
        Product.objects.create(account=account,nm_id=1)
        self.assertIsNone(checkout_catalog_size(self.user.pk))
        with self.assertRaises(CatalogUnknown):
            create_checkout(self.user.pk)
        GuardAccount.objects.filter(pk=account.pk).update(catalog_required_products=10)
        self.assertIsNone(checkout_catalog_size(self.user.pk))
        GuardAccount.objects.filter(pk=account.pk).update(
            initial_sync_completed_at=timezone.now(),wb_reconnecting=True)
        self.assertIsNone(checkout_catalog_size(self.user.pk))
        with self.assertRaises(CatalogUnknown):
            create_checkout(self.user.pk)
        self.link.assert_not_called()
