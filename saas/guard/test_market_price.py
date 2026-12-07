from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.urls import reverse
from unittest.mock import patch
from billing.models import AccessGrant
from .market_price import parse_response, assess, watch, run_due, GEO
from .models import GuardAccount, Product, MarketPriceSettings, MarketPriceQuery

def fixture():
    return {"plan":"paid", "query":"крем 50 мл", "geo":GEO, "count":6, "products":[
        {"id":i,"supplier_id":supplier,"name":name,"brand":"Example","price":p}
        for i,supplier,name,p in [(1,1,"Крем 50 мл",350),(2,2,"Крем 50 мл",100),(3,3,"Крем 50 мл",200),
            (4,4,"Крем 50 мл",300),(5,5,"Крем 100 мл",999),(6,1,"Крем 50 мл",999)]]}

class MarketAssessmentTests(SimpleTestCase):
    def test_comparable_buyers_price_and_stale(self):
        now=timezone.now()
        s=SimpleNamespace(query="крем 50 мл", rows=parse_response(fixture(),"крем 50 мл"), observed_at=now)
        p=SimpleNamespace(title="Крем 50 мл",nm_id=1)
        result=assess(s,p,now)
        self.assertEqual((result["low"],result["high"],result["count"],result["state"],result["delta"]),
            (Decimal("150"),Decimal("250"),3,"above",Decimal("100")))
        self.assertIsNone(assess(s,p,now+timedelta(hours=25)))
        self.assertIsNone(assess(s,SimpleNamespace(title="Крем 50 мл",nm_id=99),now))
        s.rows=s.rows[:3]
        self.assertIsNone(assess(s,p,now))
    def test_demo_and_mismatched_region_rejected(self):
        for key,value in [("plan","demo"),("geo","other"),("count",50)]:
            data=fixture();data[key]=value
            with self.assertRaises(ValueError):
                parse_response(data,"крем 50 мл")

class MarketWorkerTests(TestCase):
    def setUp(self):
        self.user=get_user_model().objects.create_user(username="market-test")
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb")
        self.product=Product.objects.create(account=self.account,nm_id=1,title="Крем 50 мл")
        now=timezone.now()
        AccessGrant.objects.create(user=self.user,source="admin",source_ref="market-test",plan="standard",
            starts_at=now-timedelta(days=1),ends_at=now+timedelta(days=2))
    def test_disabled_no_network_and_shared_queue(self):
        first=watch(self.product)
        other=Product.objects.create(account=self.account,nm_id=10,title="КРЕМ 50 мл")
        self.assertEqual(watch(other).pk,first.pk)
        with patch("guard.market_price.fetch") as fetch:
            self.assertFalse(run_due()); fetch.assert_not_called()
        MarketPriceSettings.objects.create(pk=1,enabled=True,licence_confirmed=True,encrypted_key="test",daily_limit=1)
        with patch("guard.market_price.decrypt_token",return_value="test"), patch("guard.market_price.fetch",return_value=parse_response(fixture(),"крем 50 мл")) as fetch:
            self.assertTrue(run_due())
            self.assertFalse(run_due())
            fetch.assert_called_once()
        self.assertEqual(MarketPriceQuery.objects.count(),1)
        self.assertEqual(MarketPriceSettings.objects.get(pk=1).quota_used,1)
    def test_owner_scope_and_disabled_view(self):
        url=reverse("market_price",args=[self.account.pk,1])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code,404)
        other=get_user_model().objects.create_user(username="market-other")
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code,404)
