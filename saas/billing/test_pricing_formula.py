from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import (PricingFormulaRevision, MarketplacePriceRevision, MarketplacePriceSelection,
                            OwnerTariffOffer, SubscriptionPayment, AccessGrant)
from billing.pricing_formula import calculate, exceeds_paid_volume, scheduled_read_cost, customer_workload, preview
from billing.pricing_formula_admin import PricingFormulaForm
from guard.models import GuardAccount, Product, OzonProduct


def policy(**changes):
    values=dict(base_kopecks=59900,plan_coefficients={"standard":10000,"smart":25000},
        scale_bands=[{"min_products":0,"multiplier_bps":10000},
                     {"min_products":101,"multiplier_bps":15000}],
        expense_markup_bps=15000,tolerance_percent=15)
    values.update(changes)
    return values


def rules():
    return [
        dict(method="GET",path="/api/v2/list/goods/filter",basis="response",
             selector="$.data.listGoods[*]",size=20000,price_kopecks=77,package="price"),
        dict(method="POST",path="/content/v2/get/cards/list",basis="response",
             selector="$.cards[*]",size=1000,price_kopecks=49,package="cards"),
    ]


@override_settings(SAAS_PIN_AUTH_ENABLED=False, REQUIRE_EMAIL_VERIFICATION=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class PricingFormulaTests(TestCase):
    def setUp(self):
        self.p=PricingFormulaRevision.objects.create(**policy())
        self.user=get_user_model().objects.create_user(username="seller")
        self.owner=get_user_model().objects.create_superuser(username="owner",password="test")
        self.revision=MarketplacePriceRevision.objects.create(
            effective_date=timezone.localdate(),source_sha256="b"*64,rules=rules())
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=self.revision)
        self.store=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="fixture",
            external_store_identity="a"*64,initial_sync_completed_at=timezone.now(),interval_minutes=60)
        Product.objects.bulk_create([Product(account=self.store,nm_id=i) for i in range(1,501)])

    def test_formula_exact_boundaries_unknown_and_paid_snapshot(self):
        a=calculate(self.p,plan="standard",products=100,resource_costs=[101])
        b=calculate(self.p,plan="standard",products=101,resource_costs=[101])
        self.assertEqual((a.service_kopecks,a.resource_kopecks,a.total_kopecks),(59900,152,59900))
        self.assertEqual((b.service_kopecks,b.total_kopecks),(89900,89900))
        self.assertIsNone(calculate(self.p,plan="standard",products=500,resource_costs=[1,None]).total_kopecks)
        self.assertFalse(exceeds_paid_volume(self.p,paid_products=500,observed_products=575))
        self.assertTrue(exceeds_paid_volume(self.p,paid_products=500,observed_products=576))

    def test_inclusive_scale_boundaries_and_resource_cost_independence(self):
        p=PricingFormulaRevision.objects.create(**policy(scale_bands=[
            {"min_products":n,"multiplier_bps":b}
            for n,b in ((0,10000),(101,15000),(501,20000),(1001,40000),(5001,60000))]))
        for count,expected in ((0,59900),(100,59900),(101,89900),(500,89900),
            (501,119800),(1000,119800),(1001,239600),(5000,239600),(5001,359400),(10000,359400)):
            for cost in (0,455,39480):
                with self.subTest(count=count,cost=cost):
                    r=calculate(p,plan="standard",products=count,resource_costs=[cost])
                    self.assertEqual(r.total_kopecks,expected)
                    self.assertEqual(r.total_kopecks%100,0)
        self.assertEqual(calculate(p,plan="standard",products=100,resource_costs=[455],version=1).total_kopecks,60583)
        self.assertIsNone(calculate(p,plan="standard",products=100,resource_costs=[None]).total_kopecks)

    def test_invalid_nonmonotone_and_immutable(self):
        for bad in (dict(scale_bands=[{"min_products":1,"multiplier_bps":10000}]),
                    dict(scale_bands=[{"min_products":0,"multiplier_bps":20000},
                                      {"min_products":10,"multiplier_bps":10000}]),
                    dict(plan_coefficients={"smart":10000}),dict(tolerance_percent=101)):
            with self.assertRaises(ValidationError):
                PricingFormulaRevision.objects.create(**policy(**bad))
        self.p.base_kopecks=100
        with self.assertRaises(ValidationError):
            self.p.save()
        self.p.refresh_from_db()
        self.assertEqual(self.p.base_kopecks,59900)

    def test_pooled_schedule_and_price_missing_or_changed(self):
        self.assertEqual(scheduled_read_cost(self.revision,[(100,60,1440)]),4*77+3*49)
        self.assertEqual(scheduled_read_cost(self.revision,[(50,60,1440),(50,60,1440)]),4*77+3*49)
        self.assertIsNone(scheduled_read_cost(None,[(100,60,1440)]))
        bad=rules()
        bad[0]["selector"]="$.bad[*]"
        self.revision.rules=bad
        self.assertIsNone(scheduled_read_cost(self.revision,[(100,60,1440)]))

    def test_scheduled_preview_requires_both_explicit_core_tariffs(self):
        for missing in (0, 1):
            with self.subTest(missing=missing):
                self.revision.rules = [r for i, r in enumerate(rules()) if i != missing]
                self.assertIsNone(scheduled_read_cost(self.revision, [(100,60,1440)]))
                row = preview(self.p, plan="standard", products=100,
                              workloads=[(100,60,1440)], revision=self.revision)
                self.assertIsNone(row["read_cost_kopecks"])
                self.assertIsNone(row["partial_kopecks"])
                self.assertIsNone(row["total_kopecks"])
        self.revision.rules = [dict(r, price_kopecks=0) for r in rules()]
        self.assertEqual(scheduled_read_cost(self.revision, [(100,60,1440)]), 0)

    def test_catalog_authoritative_multiple_marketplaces_and_incomplete(self):
        work=customer_workload(self.user.pk)
        self.assertEqual(work["products"],500)
        self.assertEqual(work["wb"][0][0],500)
        other=GuardAccount.objects.create(user=self.user,marketplace="ozon",token_ciphertext="fixture",
            external_store_identity="c"*64,initial_sync_completed_at=timezone.now())
        OzonProduct.objects.create(account=other,product_id=1)
        work=customer_workload(self.user.pk)
        self.assertEqual(work["products"],501)
        self.assertTrue(work["unsupported"])
        result=preview(self.p,plan="standard",products=work["products"],workloads=work["wb"],
                       revision=self.revision,unsupported=True)
        self.assertIsNotNone(result["read_cost_kopecks"])
        self.assertIsNone(result["total_kopecks"])
        other.initial_sync_completed_at=None
        other.save(update_fields=["initial_sync_completed_at"])
        self.assertIsNone(customer_workload(self.user.pk))

    def test_owner_form_preview_and_no_checkout_mutation(self):
        offer=OwnerTariffOffer.objects.create(slug="standard",name="Standard",price_kopeks=59900,enabled=True)
        url=reverse("admin:billing_pricing_formula_preview",args=[self.p.pk])
        self.client.force_login(self.user)
        self.assertNotEqual(self.client.get(url).status_code,200)
        self.client.force_login(self.owner)
        response=self.client.get(url,{"plan":"standard","customer_id":self.user.pk})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["actual"]["products"],500)
        self.assertEqual(response.context["actual"]["total_kopecks"], 89900)
        self.assertContains(response, "Standard на месяц")
        self.assertIsNotNone(response.context["forecast"]["known_kopecks"])
        self.assertEqual(response.context["forecast"]["full_cost_kopecks"], 19026)
        comparison=response.context["frequency"]
        self.assertEqual(comparison["current_minutes"],60)
        self.assertEqual(next(row["known_kopecks"] for row in comparison["rows"] if row["current"]),
                         response.context["forecast"]["known_kopecks"])
        self.assertContains(response,"Изменение общей частоты проверок")
        self.assertTrue(comparison["full_cost_available"])
        fast=self.client.get(url,{"plan":"standard","customer_id":self.user.pk,
            "scenario_minutes":10})
        self.assertEqual(fast.context["scenario_minutes"],10)
        self.assertGreater(fast.context["rows"][0]["read_cost_kopecks"],
                           response.context["rows"][0]["read_cost_kopecks"])
        self.assertEqual(fast.context["forecast"]["known_kopecks"],
                         response.context["forecast"]["known_kopecks"])
        self.assertEqual(self.client.get(url,{"plan":"standard","customer_id":self.user.pk,
            "store_id":987654}).context["frequency"]["blocker"],"store_not_in_catalogue")
        self.assertContains(response,"Прогноз API Standard по каталогу и журналу")
        self.assertEqual(self.client.post(url).status_code,405)
        data=dict(base_rub="599",plans="standard=1\nsmart=2.5",bands="0=1\n101=1.5",markup="1.5",tolerance_percent="15")
        form=PricingFormulaForm(data)
        self.assertTrue(form.is_valid(),form.errors)
        add=reverse("admin:billing_pricingformularevision_add")
        change=reverse("admin:billing_pricingformularevision_change",args=[self.p.pk])
        self.assertContains(self.client.get(add),'name="base_rub"')
        self.assertEqual(self.client.get(change).status_code,200)
        saved=self.client.post(add,{**data,"_save":"Сохранить"})
        self.assertEqual(saved.status_code,302)
        created=PricingFormulaRevision.objects.first()
        self.assertNotEqual(created.pk,self.p.pk)
        self.assertEqual(created.scale_bands[1]["multiplier_bps"],15000)
        self.assertEqual(self.client.post(change,{**data,"_save":"Сохранить"}).status_code,403)
        self.assertEqual(self.client.get(reverse("admin:billing_pricingformularevision_changelist")).status_code,200)
        staff=get_user_model().objects.create_user(username="ordinary-staff",is_staff=True)
        self.client.force_login(staff)
        self.assertNotEqual(self.client.get(add).status_code,200)
        self.assertNotEqual(self.client.get(url).status_code,200)
        form=PricingFormulaForm({**data,"plans":"standard=1\nstandard=2"})
        self.assertFalse(form.is_valid())
        offer.refresh_from_db()
        self.assertEqual(offer.price_kopeks,59900)
        self.assertEqual(SubscriptionPayment.objects.count(),0)
        self.assertEqual(AccessGrant.objects.count(),0)
