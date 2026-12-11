from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant
from .models import GuardAccount, Product, ProductEconomics, PromotionSnapshot, FinanceSnapshot, WBManualPriceEdit
from .promo_economics import assess, campaign_candidates, inputs, scenario, minimum_price
from .test_manual_price_edits import facts
from .wb_price_floor import snapshot_price_facts


@override_settings(NOSALE_SMART_PROMO_ECONOMICS_READY=True, SAAS_ACCESS_ENFORCED=True,
    SAAS_PIN_AUTH_ENABLED=False, SAAS_WB_NETWORK_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class PromoEconomicsTests(TestCase):
    def setUp(self):
        self.now=timezone.now()
        self.user=User.objects.create_user("econ-seller",password="test")
        self.other=User.objects.create_user("econ-other")
        self.store=GuardAccount.objects.create(user=self.user,default_allowed_discount=25)
        self.foreign=GuardAccount.objects.create(user=self.other)
        self.p=Product.objects.create(account=self.store,nm_id=123,title="Own item",price=1000,
            discounted_price=900,current_discount=10,price_floor_rub=750,
            wb_price_facts=snapshot_price_facts(facts(123)),checked_at=self.now)
        self.p2=Product.objects.create(account=self.foreign,nm_id=123,title="PRIVATE FOREIGN",
            price=1000,discounted_price=900,current_discount=10)
        ProductEconomics.objects.create(product=self.p2,cost_rub=999)
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="econ",
            plan="smart",starts_at=self.now-timedelta(days=1),ends_at=self.now+timedelta(days=1))
        self.ev={"nm_id":123,"current":"900.00","planned":"800.00","currency":"RUB",
                 "wb_discount":10,"plan_discount":20}
        self.campaign={"id":7,"type":"regular","name":"Regular","starts_at":(self.now-timedelta(days=1)).isoformat(),
            "ends_at":(self.now+timedelta(days=1)).isoformat(),"candidates_checked_at":self.now.isoformat(),
            "candidates":{"mode":"eligible","matched_count":1,"possibly_incomplete":False,"matched":[self.ev]}}
        self.snap=PromotionSnapshot.objects.create(account=self.store,fetched_at=self.now,
            completed_at=self.now,partial=False,promotions=[self.campaign,{"id":8,"type":"auto"}])
        self.client.force_login(self.user)
        self.url=reverse("promo_economics",args=[7])
        self.values={"cost_rub":"400","commission_pct":"10","logistics_rub":"50",
            "returns_rub":"20","other_rub":"30","target_margin_pct":"15"}

    def get(self):
        return self.client.get(self.url,{"store_id":self.store.pk})

    def save(self,**changes):
        return self.client.post(self.url,{"store_id":self.store.pk,"action":"save_costs","nm_id":123,
            "revision":"new",**self.values,**changes})

    def record(self):
        return ProductEconomics.objects.get(product=self.p)

    def evaluate(self,record=None,ev=None,complete=True,now=None):
        return assess(self.p,ev or self.ev,record,self.campaign,self.snap,complete,now=now or timezone.now())

    def test_scenario_calculation_and_guard_bound(self):
        self.assertEqual(self.save().status_code,302)
        record=self.record()
        result=self.evaluate(record)
        self.assertTrue(result["recommended"],result)
        self.assertEqual(result["before"]["contribution"],Decimal("310.00"))
        self.assertEqual(result["after"]["contribution"],Decimal("220.00"))
        self.assertEqual(result["after"]["margin"],Decimal("27.50"))
        self.assertEqual(result["max_discount"],25)
        self.assertFalse(result["profit_verified"])
        self.assertEqual(minimum_price(inputs(record)),Decimal("666.68"))
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_explicit_zero_vs_unknown_and_rounding(self):
        self.save(returns_rub="",other_rub="0")
        record=self.record()
        self.assertIsNone(record.returns_rub)
        self.assertEqual(record.other_rub,0)
        self.assertIsNone(self.evaluate(record)["after"])
        self.assertFalse(self.evaluate(record)["recommended"])
        self.save(revision=str(record.revision),returns_rub="0",other_rub="0")
        record=self.record()
        self.assertTrue(self.evaluate(record)["recommended"])
        values=inputs(record)
        values.update(cost_rub=Decimal("0"),commission_pct=Decimal("1"),
            logistics_rub=Decimal("0"),target_margin_pct=Decimal("0"))
        self.assertEqual(scenario(Decimal("1.01"),values)["commission"],Decimal("0.02"))
        values["target_margin_pct"]=Decimal("100")
        self.assertIsNone(minimum_price(values))

    def test_invalid_input_and_revision_never_overwrite(self):
        for value in ("-1","NaN","1000000001","12.345","Infinity"):
            self.assertEqual(self.save(cost_rub=value).status_code,302)
            self.assertFalse(ProductEconomics.objects.filter(product=self.p).exists())
        self.save()
        revision=self.record().revision
        self.save(cost_rub="999")
        self.assertEqual(self.record().cost_rub,400)
        self.assertEqual(self.record().revision,revision)
        self.save(revision=str(revision),cost_rub="500")
        self.assertEqual(self.record().cost_rub,500)
        self.assertNotEqual(self.record().revision,revision)

    def test_stale_partial_ambiguous_and_rule_conflicts(self):
        self.save()
        record=self.record()
        self.assertFalse(self.evaluate(record,complete=False)["recommended"])
        self.assertFalse(self.evaluate(record,ev={**self.ev,"currency":"USD"})["recommended"])
        self.assertFalse(self.evaluate(record,ev={**self.ev,"planned":"799.99"})["recommended"])
        self.assertFalse(self.evaluate(record,ev={**self.ev,"current":"899.00"})["recommended"])
        self.assertFalse(self.evaluate(record,ev={**self.ev,"wb_discount":False})["recommended"])
        self.assertFalse(self.evaluate(record,now=self.now+timedelta(minutes=21))["recommended"])
        record.updated_at=self.now-timedelta(days=31)
        self.assertFalse(self.evaluate(record)["recommended"])
        record.updated_at=self.now
        self.snap.refresh_requested=True
        self.assertFalse(self.evaluate(record)["recommended"])
        self.snap.refresh_requested=False
        self.p.price_floor_rub=850
        self.assertFalse(self.evaluate(record)["recommended"])
        self.p.price_floor_rub=750
        self.p.wb_price_facts=snapshot_price_facts(facts(123,editable=True))
        self.assertFalse(self.evaluate(record)["recommended"])

    def test_low_margin_and_malformed_campaign(self):
        self.save(cost_rub="900")
        self.assertFalse(self.evaluate(self.record())["recommended"])
        self.campaign["starts_at"]="2026-99-99T01:00:00Z"
        self.assertFalse(self.evaluate(self.record())["recommended"])
        self.campaign["candidates"]["matched"]=[self.ev,self.ev]
        self.snap.promotions=[self.campaign]
        self.assertEqual(campaign_candidates(self.snap,7)[1:],([],False))

    def test_ui_scoped_save_and_historical_only(self):
        FinanceSnapshot.objects.create(account=self.store,encrypted_finance_token="synthetic",consented_at=self.now,
            detail_fetched_at=self.now,detail_rows=[{"nm_id":123,"for_pay":"123.45","private":"PRIVATE PAYLOAD"}])
        self.save()
        with patch("guard.wb.urlopen",side_effect=AssertionError("No WB calls")),patch(
                "guard.ai_gateway.build_opener",side_effect=AssertionError("No AI calls")):
            page=self.get()
            self.assertContains(page,"Подходит по сценарию")
            self.assertContains(page,"исторических строк WB: 1")
            self.assertNotContains(page,"PRIVATE")
            self.assertNotContains(page,"123.45")
            self.assertContains(page,'name="cost_rub" value="400.00"')
            self.assertContains(self.client.get(reverse("promotion_audit")),"Рассчитать маржу")
        self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
        self.assertEqual(self.save(store_id=self.foreign.pk).status_code,404)
        self.assertEqual(self.save(nm_id=999).status_code,404)
        self.assertEqual(self.client.get(reverse("promo_economics",args=[8]),{"store_id":self.store.pk}).status_code,404)
        self.assertEqual(ProductEconomics.objects.get(product=self.p2).cost_rub,999)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        self.assertIn("no-store",page["Cache-Control"])

    def test_standard_expired_owner_csrf_and_gate(self):
        strict=Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(self.url,{"store_id":self.store.pk,"action":"save_costs"}).status_code,403)
        with self.settings(NOSALE_SMART_PROMO_ECONOMICS_READY=False):
            self.assertEqual(self.get().status_code,403)
        self.grant.plan="standard"
        self.grant.save(update_fields=["plan"])
        self.assertEqual(self.get().status_code,403)
        self.assertEqual(self.save().status_code,403)
        self.assertNotContains(self.client.get(reverse("promotion_audit")),"Рассчитать маржу")
        self.grant.plan="smart"
        self.grant.ends_at=self.now-timedelta(seconds=1)
        self.grant.save(update_fields=["plan","ends_at"])
        self.assertEqual(self.get().status_code,403)
        owner=User.objects.create_superuser("econ-owner",password="test")
        self.client.force_login(owner)
        self.assertEqual(self.get().status_code,403)
        self.assertFalse(ProductEconomics.objects.filter(product=self.p).exists())
