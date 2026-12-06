from datetime import timedelta
import json
from unittest.mock import patch
from django.conf import settings
from django.test import SimpleTestCase,TransactionTestCase,override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import WBRateWindow,MarketplaceAPIAttempt,OwnerWBServiceSecret,OwnerAPIBudgetPolicy
from . import smart_fulfillment as f
from . import smart_analytics as a
from . import test_smart_ads as fixtures
from .crypto import encrypt_token
from .models import Product,SmartAnalyticsSnapshot,SmartFulfillmentSnapshot as Snapshot
from .test_finance_period import Response
from .test_onboarding_trial import token_for


def stock(nm=123):
    return {"data":{"items":[{"nmID":nm,"isDeleted":False,"metrics":{
        "stockCount":0,"ordersCount":10,"availability":"deficient",
        "avgStockTurnover":{"days":2,"hours":5}}}]}}


class FulfillmentContractTests(SimpleTestCase):
    def test_inventory_unknown_and_foreign(self):
        rows=f.normalize_stock(stock(),123)
        self.assertEqual(rows[0]["stock"],0)
        self.assertIsNone(rows[0]["buyouts"])
        self.assertEqual(rows[0]["turnover"],"2 д. 5 ч.")
        self.assertEqual(f.normalize_stock({"data":{"items":[]}},123),[])
        with self.assertRaises(f.FulfillmentError):
            f.normalize_stock(stock(999),123)
        raw={"data":{"items":[{"nmId":123,"chrtId":5,"warehouseId":-999999,"quantity":3}]}}
        self.assertEqual(f.normalize_warehouses(raw,123)[0]["stock"],3)
        raw["data"]["items"]*=2
        with self.assertRaises(f.FulfillmentError):
            f.normalize_warehouses(raw,123)

    def test_order_and_supply_minimization(self):
        now=timezone.now()
        period={"start":(now-timedelta(days=1)).isoformat(),"end":now.isoformat()}
        row={"nmId":123,"srid":"secret-order","updatedAt":now.isoformat(),"status":"buyout","isMp":False,
             "destinationCity":"private-city","sellerPrice":999}
        raw={"data":{"snapshotTime":now.isoformat(),"orders":[row]}}
        rows,stamp,n=f.normalize_orders(raw,123,period)
        self.assertEqual(n,1)
        self.assertEqual(rows[0]["count"],1)
        self.assertNotIn("secret-order",str(rows))
        self.assertNotIn("private-city",str(rows))
        raw["data"]["orders"]*=2
        with self.assertRaises(f.FulfillmentError):
            f.normalize_orders(raw,123,period)
        supplies=f.normalize_supplies([{"supplyID":7,"preorderID":3,"statusID":2,"phone":"private-phone"}])
        self.assertEqual(supplies[0]["status"],"Запланирована")
        self.assertNotIn("private-phone",str(supplies))
        with self.assertRaises(f.FulfillmentError):
            f.normalize_supplies([{"supplyID":7}]*2)


@override_settings(NOSALE_SMART_FULFILLMENT_READY=True,NOSALE_SMART_ANALYTICS_READY=True,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True,SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class FulfillmentSellerTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        fixtures.AdsSellerTests.setUp(self)
        self.url=reverse("smart_fulfillment")
        self.analytics_token=token_for(kind=1,scopes=(1<<2)|(1<<30))
        self.supply_token=token_for(kind=1,scopes=(1<<10)|(1<<30))
        self.source=SmartAnalyticsSnapshot.objects.create(account=self.account,identity=self.account.external_store_identity,
            encrypted_token=encrypt_token(self.analytics_token),consented_at=timezone.now())
        Product.objects.create(account=self.account,nm_id=123,active=True)

    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.account.pk,"action":action,**kw})

    def advance(self):
        now=timezone.now()-timedelta(seconds=1)
        Snapshot.objects.all().update(next_at=now)
        WBRateWindow.objects.all().update(next_at=now)

    def test_stock_scope_cache_and_cascade(self):
        self.post("connect_analytics",consent="0")
        self.assertFalse(Snapshot.objects.exists())
        self.post("connect_analytics",consent="1")
        self.assertEqual(Snapshot.objects.get().encrypted_token,"")
        self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
        with patch("guard.smart_fulfillment.urlopen",return_value=Response(200,stock())) as net:
            self.post("stock_wb",nm_id=999)
            net.assert_not_called()
            self.post("stock_wb",nm_id=123)
            req=net.call_args.args[0]
            self.assertEqual(req.full_url,f.HOST+f.STOCK)
            self.assertEqual(json.loads(req.data)["stockType"],"wb")
            self.assertEqual(req.get_header("X-client-secret"),"fixture-secret")
            self.assertContains(self.client.get(self.url),"Проверьте потребность в поставке FBW.")
            self.advance();self.post("stock_wb",nm_id=123)
            net.assert_called_once()
            self.post("stock_mp",nm_id=123)
            self.assertEqual(net.call_count,2)
            self.assertEqual(json.loads(net.call_args.args[0].data)["stockType"],"mp")
            self.assertContains(self.client.get(self.url),"Проверьте доступность товара на собственных складах.")
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),2)
        Product.objects.filter(account=self.account,nm_id=123).update(active=False)
        self.assertNotContains(self.client.get(self.url),"Проверьте потребность в поставке FBW.")
        self.source.delete()
        self.assertFalse(Snapshot.objects.exists())

    def test_supply_permission_and_revocation_during_read(self):
        self.post("connect_supplies",consent="1",token=self.analytics_token)
        self.assertFalse(Snapshot.objects.exists())
        self.post("connect_supplies",consent="1",token=self.supply_token)
        self.assertEqual(Snapshot.objects.get().kind,"supplies")
        self.assertNotIn(self.supply_token,Snapshot.objects.get().encrypted_token)
        with patch("guard.smart_fulfillment.urlopen",return_value=Response(200,[{"supplyID":7,"statusID":2,"phone":"private"}])) as net:
            self.post("supplies")
            self.assertIn("limit=100",net.call_args.args[0].full_url)
            self.assertContains(self.client.get(self.url),"Запланирована")
            self.assertNotContains(self.client.get(self.url),"private")
            self.advance()
            Snapshot.objects.all().update(last_error="retry")
            def revoke(req,**kw):
                Snapshot.objects.all().delete()
                return Response(200,[{"supplyID":9,"statusID":5}])
            net.side_effect=revoke
            self.post("supplies")
            self.assertFalse(Snapshot.objects.exists())

    def test_no_unsigned_and_standard(self):
        self.post("connect_analytics",consent="1")
        OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=False)
        with patch("guard.smart_fulfillment.urlopen") as net:
            self.post("warehouses",nm_id=123)
            net.assert_not_called()
        self.grant.plan="standard";self.grant.save(update_fields=["plan"])
        self.assertEqual(self.post("stock_wb",nm_id=123).status_code,403)
        self.assertContains(self.client.get(self.url),"Отключить остатки")
        self.post("revoke_analytics")
        self.assertFalse(Snapshot.objects.exists())


    def test_orders_partial_and_status_changes(self):
        self.post("connect_analytics",consent="1")
        period=a.periods()["selected"]
        row={"nmId":123,"srid":"order-a","updatedAt":period["end"]+"T12:00:00+03:00",
             "status":"order","isMp":True,"destinationCity":"private-city"}
        def response():
            return Response(200,{"data":{"snapshotTime":timezone.now().isoformat(),"orders":[row]}})
        with patch("guard.smart_fulfillment.urlopen",side_effect=lambda *args,**kw:response()) as net:
            self.post("orders",nm_id=123)
            report=Snapshot.objects.get().reports["orders"]
            self.assertTrue(report["partial"])
            self.assertEqual(report["rows"][0]["status"],"Заказ")
            self.assertNotIn("order-a",str(report))
            self.assertNotIn("private-city",str(report))
            self.assertEqual(json.loads(net.call_args.args[0].data)["pagination"],{"offset":0,"limit":100})
            self.advance()
            Snapshot.objects.all().update(last_error="refresh")
            row["status"]="buyout"
            self.post("orders",nm_id=123)
            self.assertEqual(Snapshot.objects.get().reports["orders"]["rows"][0]["status"],"Выкуп")
            self.advance()
            Snapshot.objects.all().update(last_error="refresh")
            OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
            self.post("orders",nm_id=123)
            self.assertEqual(net.call_count,2)
            self.assertNotEqual(Snapshot.objects.get().last_error,"")

    def test_order_paging_server_snapshot_and_changed_response(self):
        self.post("connect_analytics",consent="1")
        period=a.periods()["selected"]
        stamp=timezone.now().isoformat()
        row={"nmId":123,"srid":"order-a","updatedAt":period["end"]+"T12:00:00+03:00",
             "status":"order","isMp":True}
        with patch("guard.smart_fulfillment.urlopen",return_value=Response(200,{"data":{"snapshotTime":stamp,"orders":[row]}})) as net:
            self.post("orders",nm_id=123)
            self.assertTrue(Snapshot.objects.get().reports["orders"]["has_next"])
            self.advance()
            self.post("next_orders",nm_id=999,offset=999,snapshot_time="forged")
            body=json.loads(net.call_args.args[0].data)
            self.assertEqual(body["nmIds"],[123])
            self.assertEqual(body["pagination"],{"offset":100,"limit":100,"snapshotTime":stamp})
            self.assertEqual(Snapshot.objects.get().reports["orders"]["offset"],100)
            self.advance()
            net.return_value=Response(200,{"data":{"snapshotTime":(timezone.now()-timedelta(minutes=1)).isoformat(),"orders":[]}})
            self.post("next_orders")
            self.assertEqual(Snapshot.objects.get().reports["orders"]["offset"],100)
            self.assertIn("изменил снимок",Snapshot.objects.get().last_error)

    def test_supplies_page_offset_is_server_owned(self):
        self.post("connect_supplies",consent="1",token=self.supply_token)
        rows=[{"supplyID":n,"statusID":2} for n in range(1,101)]
        with patch("guard.smart_fulfillment.urlopen",return_value=Response(200,rows)) as net:
            self.post("supplies")
            self.advance()
            net.return_value=Response(200,[{"supplyID":101,"statusID":2}])
            self.post("next_supplies",offset=900)
            self.assertIn("offset=100",net.call_args.args[0].full_url)
            report=Snapshot.objects.get().reports["supplies"]
            self.assertEqual(report["offset"],100)
            self.assertFalse(report["has_next"])
            self.advance()
            self.post("next_supplies")
            self.assertEqual(net.call_count,2)
            self.post("prev_supplies")
            self.assertIn("offset=0",net.call_args.args[0].full_url)
