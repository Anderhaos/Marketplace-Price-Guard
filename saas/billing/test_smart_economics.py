from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase,RequestFactory,override_settings
from django.utils import timezone
from .models import MarketplacePriceRevision,MarketplacePriceSelection,OwnerTariffOffer,OwnerAISettings,OwnerAPIBudgetPolicy
from .smart_economics import scenario_context,SmartScenarioForm,calculate
from .api_price_console import price_catalog

def rule(method,path,package,size,price,basis="call",selector=""):
    return {"method":method,"path":path,"package":package,"size":size,"price_kopecks":price,"basis":basis,"selector":selector}

class SmartEconomicsTests(TestCase):
    def setUp(self):
        self.v={"customers":2,"stores":1,"products":150,"price_reads":1,"card_reads":1,
            "write_units":0,"price_kopeks":299000,"chat_calls":2,"voice_calls":1,
            "ai_cost":25,"voice_cost":10,"infra":1000,"fees_bps":100}
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"smart_reserve_kopeks":100,"monthly_budget_kopeks":10000})
        self.rules=[rule("GET","/api/v2/list/goods/filter","prices",20000,77,"response","$.data.listGoods[*]"),
            rule("POST","/content/v2/get/cards/list","cards",5000,49,"response","$.cards[*]"),
            rule("GET","/api/v1/question","feedback",10,45),rule("PATCH","/api/v1/questions","feedback",10,45)]
    def select(self,rules):
        revision=MarketplacePriceRevision.objects.create(marketplace="wb",effective_date=timezone.localdate(),
            source_sha256="b"*64,rules=rules)
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=revision)
        return revision
    def test_pooled_packages_and_conservative_reserve(self):
        self.select(self.rules)
        data=scenario_context()
        for row in data["methods"]:
            if row["endpoint"]=="feedbacks-api:/api/v1/question" or (row["endpoint"]=="feedbacks-api:/api/v1/questions" and row["method"]=="PATCH"):
                self.v[row["id"]+"_calls"]=3
        result=calculate(data,self.v)
        self.assertEqual(result["api_rub"],"2.65")
        self.assertEqual(result["api_reserve_rub"],"110.40")
        self.assertEqual(next(p for p in result["packages"] if p["label"]=="feedback")["count"],2)
        self.assertEqual(result["expenses_rub"],"73.65")
        self.assertEqual(result["remainder_rub"],"5906.35")
        self.assertFalse(result["public_go"])
    def test_unknown_cost_or_input_never_zero_total(self):
        data=scenario_context()
        result=calculate(data,self.v)
        self.assertIsNone(result["api_rub"]);self.assertIsNone(result["remainder_rub"])
        self.select(self.rules)
        data=scenario_context()
        row=next(x for x in data["methods"] if x["endpoint"]=="feedbacks-api:/api/v1/feedback")
        self.v[row["id"]+"_calls"]=1
        result=calculate(data,self.v)
        self.assertIsNone(result["api_rub"]);self.assertIsNone(result["api_reserve_rub"])
        self.v.pop(row["id"]+"_calls");self.v["infra"]=None
        result=calculate(data,self.v)
        self.assertIsNotNone(result["api_rub"]);self.assertIsNone(result["expenses_rub"])
    def test_entity_estimate_requires_units_and_separate_bound(self):
        self.select(self.rules+[rule("GET","/api/v1/feedbacks","reviews",100,500,"response","$.data.feedbacks[*]")])
        data=scenario_context();row=next(x for x in data["methods"] if x["endpoint"]=="feedbacks-api:/api/v1/feedbacks");key=row["id"]
        self.v[key+"_calls"]=10
        form=SmartScenarioForm(self.v,context=data)
        self.assertFalse(form.is_valid());self.assertIn(key+"_units",form.errors)
        self.v[key+"_units"]=2
        form=SmartScenarioForm(self.v,context=data);self.assertTrue(form.is_valid(),form.errors)
        result=calculate(data,form.cleaned_data)
        self.assertIsNotNone(result["api_rub"]);self.assertIsNone(result["api_reserve_rub"])
        self.v[key+"_maximum"]=1
        self.assertFalse(SmartScenarioForm(self.v,context=data).is_valid())
        self.v[key+"_maximum"]=20
        form=SmartScenarioForm(self.v,context=data);self.assertTrue(form.is_valid(),form.errors)
        self.assertTrue(calculate(data,form.cleaned_data)["unproven_bound"])
    def test_budget_and_voice_limits(self):
        self.select(self.rules)
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"enabled":True,"store_kopecks":1,"emergency_stop":True})
        data=scenario_context();result=calculate(data,self.v)
        self.assertTrue(any("магазин" in x for x in result["violations"]))
        self.assertTrue(any("остановлены" in x for x in result["violations"]))
        self.assertTrue(result["unchecked"])
    @override_settings(STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
        "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
    def test_owner_calculator_no_mutations(self):
        owner=get_user_model().objects.create_superuser(username="scenario-owner@local.invalid",password="test")
        seller=get_user_model().objects.create_user(username="scenario-seller@local.invalid")
        req=RequestFactory().post("/?tab=simulation&kind=smart",{"_panel":"smart-scenario",**self.v})
        req.user=seller;self.assertEqual(price_catalog(req).status_code,403)
        req.user=owner
        from django.contrib.messages.storage.fallback import FallbackStorage
        req.session={};req._messages=FallbackStorage(req)
        with patch("guard.wb.WBClient") as wb:
            response=price_catalog(req)
        wb.assert_not_called();self.assertContains(response,"Результат сценария")
        self.assertFalse(OwnerTariffOffer.objects.filter(slug="smart",enabled=True).exists())
        self.assertFalse(MarketplacePriceSelection.objects.exists())
        req=RequestFactory().post("/?tab=simulation&kind=smart",{"_panel":"save-budget"})
        req.user=owner;self.assertEqual(price_catalog(req).status_code,400)


    def test_scale_matrix_matches_current_pagination_including_empty_tail(self):
        self.select(self.rules)
        data=scenario_context()
        for products in (50,100,500,1000,10000):
            with self.subTest(products=products):
                result=calculate(data,{**self.v,"customers":1,"stores":1,"products":products})
                prices,cards=result["lines"][:2]
                self.assertEqual(prices["calls"],30*(products//1000+1))
                self.assertEqual(cards["calls"],30*(products//100+1))
                self.assertEqual(prices["units"],30*products)
                self.assertEqual(cards["units"],30*products)
                self.assertFalse(result["public_go"])
