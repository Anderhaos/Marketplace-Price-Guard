from datetime import timedelta
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from billing.models import (AccessGrant, MarketplaceAPIAttempt, MarketplacePriceRevision,
                            MarketplacePriceSelection, OwnerOperationsSettings)
from billing.pricing_formula import customer_workload
from billing.resource_forecast import standard_forecast
from guard.models import GuardAccount, Product, WBPriorityAllocation


def rule(method,path,package,size,price,basis,selector=""):
    return dict(method=method,path=path,package=package,size=size,price_kopecks=price,basis=basis,selector=selector)


class ResourceForecastTests(TestCase):
    def setUp(self):
        self.now=timezone.now()
        self.user=get_user_model().objects.create_user(username="forecast")
        self.other=get_user_model().objects.create_user(username="other")
        self.store=GuardAccount.objects.create(user=self.user,marketplace="wb",interval_minutes=60,
            token_ciphertext="fixture",external_store_identity="a"*64,initial_sync_completed_at=self.now)
        Product.objects.bulk_create([Product(account=self.store,nm_id=i) for i in range(1,101)])
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"wb_card_refresh_minutes":1440})
        self.rules=[
            rule("GET","/api/v2/list/goods/filter","price",20000,77,"response","$.data.listGoods[*]"),
            rule("POST","/api/v2/list/goods/filter","price",20000,77,"response","$.data.listGoods[*]"),
            rule("POST","/api/v2/upload/task","price",20000,77,"request","$.data[*]"),
            rule("POST","/content/v2/get/cards/list","cards",5000,49,"response","$.cards[*]"),
            rule("GET","/api/v1/calendar/promotions","calendar",10,45,"call"),
            rule("GET","/api/v1/calendar/promotions/details","calendar",10,45,"call"),
        ]
        self.revision=MarketplacePriceRevision.objects.create(effective_date=timezone.localdate(),
            source_sha256="b"*64,rules=self.rules)
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=self.revision)

    def receipt(self,index,units,**kwargs):
        r=self.rules[index]
        host="content-api:" if r["package"]=="cards" else "dp-calendar-api:" if r["package"]=="calendar" else "discounts-prices-api:"
        v=dict(request_id=uuid4(),started_at=self.now-timedelta(minutes=1),finished_at=self.now,
            customer_id=self.user.pk,store_id=self.store.pk,provider_store_key=self.store.external_store_identity,
            marketplace="wb",method=r["method"],endpoint=host+r["path"],classification="paid",
            revision_id=self.revision.pk,package=r["package"],package_size=r["size"],
            package_price_kopecks=r["price_kopecks"],units=units,estimated_max_units=units,
            status=200,outcome="ok",budget_exposure_kopecks=r["price_kopecks"])
        v.update(kwargs)
        return MarketplaceAPIAttempt.objects.create(**v)

    def forecast(self,revision="current"):
        return standard_forecast(customer_workload(self.user.pk),
             self.revision if revision=="current" else revision,now=self.now)

    def test_real_wb_quote_without_infrastructure_or_bank(self):
        from .formula_checkout import prepare_standard_quote, record_formula_snapshot, FormulaQuoteUnavailable
        from .models import PricingFormulaRevision, SubscriptionPayment
        from .test_pricing_formula import policy
        draft = PricingFormulaRevision.objects.create(**policy())
        def quote():
            return prepare_standard_quote(self.user.pk, draft, now=self.now)
        initial, digest = quote()
        self.assertEqual(initial["resource_cost_kopecks"], 4*77 + 49 + 3*45)
        self.assertEqual(initial["amount_kopecks"], 59900)
        self.assertEqual(quote()[1], digest)
        payment = SubscriptionPayment.objects.create(user=self.user, amount_kopeks=59900)
        snap = record_formula_snapshot(payment.pk, self.user.pk, draft, digest)
        self.assertEqual(snap.payload, initial)
        self.receipt(2, 20000)
        changed, new_digest = quote()
        self.assertNotEqual(new_digest, digest)
        self.assertEqual(changed["resource_cost_kopecks"], 492 + 77)
        self.assertEqual(changed["amount_kopecks"], initial["amount_kopecks"])
        self.receipt(2, None, estimated_max_units=None)
        with self.assertRaises(FormulaQuoteUnavailable):
            quote()
        snap.refresh_from_db()
        self.assertEqual(snap.payload, initial)

    def test_wb_quote_ignores_ozon_without_affecting_connected_catalogue(self):
        from .formula_checkout import prepare_standard_quote, FormulaQuoteUnavailable
        from .models import PricingFormulaRevision
        from .test_pricing_formula import policy
        from guard.models import OzonProduct
        draft = PricingFormulaRevision.objects.create(**policy())
        def quote():
            return prepare_standard_quote(self.user.pk, draft, now=self.now)
        initial = quote()
        ozon = GuardAccount.objects.create(user=self.user, marketplace="ozon",
            token_ciphertext="fixture", external_store_identity="d"*64)
        self.assertEqual(quote(), initial)
        ozon.initial_sync_completed_at = self.now
        ozon.save(update_fields=["initial_sync_completed_at"])
        OzonProduct.objects.create(account=ozon, product_id=1)
        self.assertEqual(customer_workload(self.user.pk)["products"], 101)
        self.assertEqual(quote(), initial)
        self.assertEqual(initial[0]["products"], 100)
        self.store.token_ciphertext = ""
        self.store.save(update_fields=["token_ciphertext"])
        with self.assertRaises(FormulaQuoteUnavailable):
            quote()
        self.assertTrue(OzonProduct.objects.filter(account=ozon).exists())

    def test_schedule_history_max_and_cross_method_pooling(self):
        self.receipt(0,100)
        self.receipt(2,20000)
        for _ in range(2):
            self.receipt(4,1)
        for _ in range(11):
            self.receipt(5,1)
        # Tenant and provider isolation, plus old rows outside the interval.
        self.receipt(2,999999,customer_id=self.other.pk)
        self.receipt(2,999999,provider_store_key="c"*64)
        self.receipt(2,999999,started_at=self.now-timedelta(days=31))
        result=self.forecast()
        self.assertEqual(result["attempts"],15)
        amounts={p["package"]:p["units"] for p in result["packages"]}
        self.assertEqual(amounts,{"price":92000,"cards":3000,"calendar":41})
        self.assertEqual(result["known_kopecks"],5*77+49+5*45)
        self.assertEqual(result["planned_kopecks"],4*77+49+3*45)
        self.assertEqual(result["full_cost_kopecks"],result["known_kopecks"])

    def test_pending_unknown_shape_and_current_repricing(self):
        self.receipt(2,None,status=None,outcome="transport_unknown",estimated_max_units=500)
        self.receipt(2,None,status=200,estimated_max_units=None)
        self.receipt(2,400,status=429)
        self.receipt(5,None,status=None,outcome="transport_unknown",estimated_max_units=None,
                     classification="unknown",revision_id=None)
        old=self.revision
        changed=[dict(r) for r in self.rules]
        changed[2]["selector"]="$.different[*]"
        new=MarketplacePriceRevision.objects.create(effective_date=timezone.localdate(),
            source_sha256="d"*64,rules=changed)
        result=self.forecast(new)
        self.assertTrue(any("upload/task" in s for s in result["unknown_methods"]))
        self.assertEqual({p["package"]:p["units"] for p in result["packages"]}["price"],72000)
        result=self.forecast(old)
        self.assertEqual({p["package"]:p["units"] for p in result["packages"]}["price"],72500)
        self.assertTrue(result["unknown_methods"])
        self.assertIsNone(self.forecast(None)["known_kopecks"])

    def test_frequency_comparison_matches_forecast_and_preserves_settings(self):
        from billing.frequency_forecast import compare
        from billing.models import PricingFormulaRevision, SubscriptionPayment
        from billing.test_pricing_formula import policy
        draft=PricingFormulaRevision.objects.create(**policy())
        self.store.interval_minutes=10
        self.store.save(update_fields=["interval_minutes"])
        self.receipt(0,100)
        work=customer_workload(self.user.pk)
        actual=standard_forecast(work,self.revision,now=self.now)
        report=compare(draft,work,self.revision,now=self.now)
        rows={r["minutes"]:r for r in report["rows"]}
        self.assertIn(10,rows)
        self.assertTrue(rows[10]["current"])
        self.assertEqual(rows[10]["known_kopecks"],actual["known_kopecks"])
        self.assertEqual(rows[10]["delta_kopecks"],0)
        self.assertGreater(rows[10]["known_kopecks"],rows[30]["known_kopecks"])
        self.assertGreater(rows[30]["known_kopecks"],rows[60]["known_kopecks"])
        self.assertLess(rows[60]["delta_kopecks"],0)
        self.assertTrue(all(r["total_kopecks"] == r["partial_kopecks"] for r in rows.values()))
        self.assertEqual(actual["full_cost_blockers"], [])
        self.assertFalse(report["commercial_change"])
        self.assertEqual(compare(draft,work,self.revision,store_id=987654,now=self.now)["rows"],[])
        self.store.refresh_from_db()
        self.assertEqual(self.store.interval_minutes,10)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)
        self.assertFalse(SubscriptionPayment.objects.exists())

    def test_frequency_comparison_keeps_priority_and_other_store_load(self):
        from billing.frequency_forecast import compare
        from billing.models import PricingFormulaRevision
        from billing.test_pricing_formula import policy
        draft=PricingFormulaRevision.objects.create(**policy())
        other=GuardAccount.objects.create(user=self.user,marketplace="wb",interval_minutes=60,
            token_ciphertext="fixture",external_store_identity="d"*64,initial_sync_completed_at=self.now)
        Product.objects.create(account=other,nm_id=1001)
        grant=AccessGrant.objects.create(user=self.user,plan="standard",source="payment",
            source_ref="compare-fixture",starts_at=self.now-timedelta(days=1),ends_at=self.now+timedelta(days=30))
        WBPriorityAllocation.objects.create(account=self.store,grant=grant,
            provider_identity=self.store.external_store_identity,enabled=True,
            max_products=2,min_minutes=5,monthly_surcharge_kopecks=100,approval_ref="fixture")
        Product.objects.filter(account=self.store,nm_id__in=[1,2]).update(priority_interval_minutes=30)
        work=customer_workload(self.user.pk)
        report=compare(draft,work,self.revision,store_id=self.store.pk,now=self.now)
        rows={r["minutes"]:r for r in report["rows"]}
        def price_units(row):
            return next(p["units"] for p in row["packages"] if p["package"]=="price")
        self.assertEqual(price_units(rows[60]),72000+2*1440+720)
        self.assertEqual(price_units(rows[30]),144000+720)
        self.assertEqual(price_units(rows[120]),36000+2*1440+720)
        self.assertEqual(Product.objects.filter(account=self.store,priority_interval_minutes=30).count(),2)
        self.assertEqual(GuardAccount.objects.get(pk=other.pk).interval_minutes,60)

    def test_priority_and_shadow_no_budget_mutation(self):
        grant=AccessGrant.objects.create(user=self.user,plan="standard",source="payment",
            source_ref="forecast-fixture",starts_at=self.now-timedelta(days=1),ends_at=self.now+timedelta(days=30))
        WBPriorityAllocation.objects.create(account=self.store,grant=grant,
            provider_identity=self.store.external_store_identity,enabled=True,
            max_products=2,min_minutes=5,monthly_surcharge_kopecks=100,approval_ref="fixture")
        Product.objects.filter(account=self.store,nm_id__in=[1,2]).update(priority_interval_minutes=5)
        # A future provider charge is not inferred from a local reservation.
        self.receipt(0,100,started_at=self.now)
        self.receipt(0,100,started_at=self.now)
        result=self.forecast()
        self.assertEqual({p["package"]:p["units"] for p in result["packages"]}["price"],72000+2*8640)
        self.assertEqual(result["shadow_kopecks"],77)
        self.assertEqual(result["hard_reserve_kopecks"],154)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),2)
        self.assertEqual(result["full_cost_kopecks"],result["known_kopecks"])
