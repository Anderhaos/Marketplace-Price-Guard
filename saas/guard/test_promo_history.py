from datetime import date, datetime, timedelta, timezone as tz
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from .finance_period import MODE, normalize_period_page
from .models import FinanceSnapshot, ProductEconomics, WBManualPriceEdit
from .promo_history import period_history, compare
from . import test_promo_economics


def row(rrd, *, nm=123, op="Продажа", doc="Продажа", qty=1, **fields):
    return {"reportId":10,"rrdId":rrd,"nmId":nm,"currency":"RUB",
            "docTypeName":doc,"sellerOperName":op,"quantity":qty,
            "rrDate":"2026-12-01",**fields}


@override_settings(SAAS_WB_NETWORK_ENABLED=True,NOSALE_WB_FINANCE_ENABLED=True,
                   NOSALE_WB_FINANCE_PERIOD_READY=True)
class HistoricalContractTests(SimpleTestCase):
    def setUp(self):
        self.now=datetime(2026,12,5,12,tzinfo=tz.utc)
        self.account=SimpleNamespace(pk=7,marketplace="wb",external_store_identity="a"*64)
        self.snapshot=SimpleNamespace(account_id=7,mode=MODE,period_identity="a"*64,
            encrypted_finance_token="fixture",consented_at=self.now-timedelta(days=2),
            detail_partial=False,last_error="",locked_until=None,
            detail_fetched_at=self.now-timedelta(hours=1),
            period_start=date(2026,11,29),period_end=date(2026,12,4),
            detail_rows=normalize_period_page([
                row(1,qty=2,forPay="1600",retailPriceWithDisc="1000",commissionPercent=10,
                    deliveryService="0",rebillLogisticCost="0"),
                row(2,forPay="600",retailPriceWithDisc="800",commissionPercent=16),
                row(3,op="Возврат",doc="Возврат",forPay="-750",returnAmount=0),
                row(4,op="Доставка",doc="",qty=0,deliveryService="90",deliveryAmount=1,returnAmount=2),
                row(5,nm=None,op="Хранение",doc="",qty=0,paidStorage="99"),
                row(6,nm=999,op="Чужой вид операции",doc="",qty=0,forPay="999999")]))
    def report(self,ids=(123,)):
        return period_history(self.account,self.snapshot,set(ids),now=self.now)

    def test_observed_separate_amounts_quantity_and_unallocated(self):
        result=self.report((123,555))
        self.assertEqual(result["status"],"observed")
        self.assertEqual(result["unallocated_rows"],1)
        self.assertEqual(result["products"][555]["status"],"no_rows")
        h=result["products"][123]
        self.assertEqual(h["sales"],3)
        self.assertEqual(h["returns"],1)
        self.assertEqual(h["sale_pay"],Decimal("2200.00"))
        self.assertEqual(h["return_pay"],Decimal("-750.00"))
        self.assertEqual(h["sale_pay_per_unit"],Decimal("733.33"))
        self.assertEqual(h["seller_price_per_unit"],Decimal("933.33"))
        self.assertEqual(h["commission_pct"],Decimal("12.00"))
        self.assertEqual(h["logistics"],Decimal("90.00"))
        self.assertEqual(h["logistics_per_sale"],Decimal("30.00"))
        self.assertFalse(h["profit_verified"])
        self.assertFalse(result["profit_verified"])
        c=compare(h,SimpleNamespace(commission_pct=10,logistics_rub=50))
        self.assertEqual(c["commission"]["difference"],Decimal("2.00"))
        self.assertEqual(c["logistics"]["difference"],Decimal("-20.00"))
        self.assertIsNone(compare(h,None)["commission"]["difference"])

    def test_incomplete_stale_identity_and_invalid_snapshot(self):
        for field,value,status in (
            ("detail_partial",True,"partial"),("last_error","failed","partial"),
            ("locked_until",self.now,"partial"),("period_identity","b"*64,"unavailable"),
            ("account_id",8,"unavailable"),("encrypted_finance_token","","unavailable"),
            ("consented_at",None,"unavailable"),("mode","service","unavailable"),
            ("detail_fetched_at",self.now-timedelta(days=8),"stale"),
            ("detail_fetched_at",self.now+timedelta(seconds=1),"stale"),
            ("consented_at",self.now,"stale"),
            ("period_end",date(2026,12,5),"invalid"),("period_start","2026-11-29","invalid"),
            ("detail_rows",self.snapshot.detail_rows[::-1],"invalid"),
            ("detail_rows",[self.snapshot.detail_rows[0]]*301,"invalid"),
        ):
            with self.subTest(field=field,value=str(value)[:40]):
                with patch.object(self.snapshot,field,value):
                    result=self.report()
                    self.assertEqual(result["status"],status,result)
                    self.assertEqual(result["products"],{})
        with patch.object(self.snapshot,"period_start",date(2026,10,1)),patch.object(
                self.snapshot,"period_end",date(2026,10,15)):
            self.assertEqual(self.report()["status"],"stale")
        with self.settings(NOSALE_WB_FINANCE_PERIOD_READY=False):
            self.assertEqual(self.report()["status"],"unavailable")

    def test_ambiguous_rows_suppress_comparison(self):
        original=self.snapshot.detail_rows
        for changes in ({"currency":"USD"},{"operation":"unknown"},{"operation_date":None},
                        {"operation_date":"2026-10-01"},{"document_type":"return"},{"quantity":True},
                        {"quantity":0}):
            self.snapshot.detail_rows=[{**original[0],**changes},*original[1:]]
            h=self.report()["products"][123]
            self.assertEqual(h["status"],"ambiguous",h)
            self.assertEqual(h["excluded"],1)
            self.assertNotIn("sale_pay",h)
            self.assertEqual(compare(h,None),{})

    def test_missing_values_never_zero_or_double_counted(self):
        original=self.snapshot.detail_rows
        for changes,field in (({"for_pay":None},"sale_pay"),({"commission_pct":"NaN"},"commission_pct"),
                ({"price_with_discount":None},"seller_price_per_unit"),
                ({"logistics":"1.00"},"logistics_per_sale"),({"rebill_logistics":"1"},"logistics")):
            self.snapshot.detail_rows=[{**original[0],**changes},*original[1:]]
            h=self.report()["products"][123]
            self.assertEqual(h["status"],"observed")
            self.assertIsNone(h[field])
        self.snapshot.detail_rows=original[:3]
        h=self.report()["products"][123]
        self.assertIsNone(h["logistics"])
        self.assertIsNone(h["logistics_per_sale"])
        self.assertEqual(h["sale_pay"],Decimal("2200.00"))
        self.snapshot.detail_rows=[{**original[0],"for_pay":"0.00","commission_pct":"0"},
                                   {**original[3],"logistics":"0.00"}]
        h=self.report()["products"][123]
        self.assertEqual(h["sale_pay"],0)
        self.assertEqual(h["commission_pct"],0)
        self.assertEqual(h["logistics_per_sale"],0)


@override_settings(NOSALE_SMART_PROMO_ECONOMICS_READY=True, SAAS_ACCESS_ENFORCED=True,
    SAAS_PIN_AUTH_ENABLED=False,SAAS_WB_NETWORK_ENABLED=True,NOSALE_WB_FINANCE_ENABLED=True,
    NOSALE_WB_FINANCE_PERIOD_READY=True,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class HistoricalSellerTests(TestCase):
    def setUp(self):
        test_promo_economics.PromoEconomicsTests.setUp(self)
        self.store.external_store_identity="a"*64
        self.store.save(update_fields=["external_store_identity"])
        from zoneinfo import ZoneInfo
        day=timezone.now().astimezone(ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)
        self.history=FinanceSnapshot.objects.create(account=self.store,mode=MODE,
            period_identity=self.store.external_store_identity,encrypted_finance_token="synthetic",
            consented_at=self.now,detail_fetched_at=self.now,detail_partial=False,
            period_start=day-timedelta(days=6),period_end=day,
            detail_rows=normalize_period_page([
                row(1,forPay="675",retailPriceWithDisc="800",commissionPercent=12,rrDate=day.isoformat()),
                row(2,op="Доставка",doc="",qty=0,deliveryService="70",rrDate=day.isoformat())]))
        self.client.post(self.url,{"store_id":self.store.pk,"action":"save_costs","nm_id":123,
            "revision":"new",**self.values})
        self.record=ProductEconomics.objects.get(product=self.p)
        self.revision=self.record.revision

    def get(self):
        return self.client.get(self.url,{"store_id":self.store.pk})

    def test_smart_comparison_read_only_and_revocation(self):
        with patch("guard.finance.build_opener",side_effect=AssertionError("No WB Finance network")),patch(
                "guard.wb.urlopen",side_effect=AssertionError("No WB network")),patch(
                "guard.ai_gateway.build_opener",side_effect=AssertionError("No AI network")):
            response=self.get()
            self.assertContains(response,"К перечислению за проданные товары")
            self.assertContains(response,"675")
            row=response.context["rows"][0]
            self.assertEqual(row["comparison"]["commission"]["difference"],Decimal("2.00"))
            self.assertEqual(row["comparison"]["logistics"]["difference"],Decimal("20.00"))
            self.assertEqual(row["assessment"]["after"]["contribution"],Decimal("220.00"))
            self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
            self.history.detail_partial=True
            self.history.save(update_fields=["detail_partial"])
            self.assertContains(self.get(),"Сравнение расходов недоступно.")
            self.assertNotContains(self.get(),"К перечислению за проданные товары")
            self.history.detail_partial=False
            self.history.save(update_fields=["detail_partial"])
            self.assertEqual(self.client.post(reverse("finance_audit"),{"store_id":self.store.pk,"action":"revoke"}).status_code,302)
            self.assertNotContains(self.get(),"К перечислению за проданные товары")
            self.record.refresh_from_db()
            self.assertEqual(self.record.revision,self.revision)
            self.assertEqual(self.record.logistics_rub,50)
            self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_gate_and_foreign_identity_hide_history(self):
        with self.settings(NOSALE_WB_FINANCE_PERIOD_READY=False):
            self.assertNotContains(self.get(),"К перечислению за проданные товары")
        self.history.period_identity="b"*64
        self.history.save(update_fields=["period_identity"])
        self.assertNotContains(self.get(),"К перечислению за проданные товары")
        self.grant.plan="standard"
        self.grant.save(update_fields=["plan"])
        self.assertEqual(self.get().status_code,403)
