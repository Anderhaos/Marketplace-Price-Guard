from datetime import timedelta
from unittest.mock import patch
from urllib.error import HTTPError
import io,json
from django.conf import settings
from django.test import SimpleTestCase,TransactionTestCase,override_settings,Client
from django.urls import reverse
from django.utils import timezone
from billing.models import WBRateWindow,MarketplaceAPIAttempt,OwnerWBServiceSecret,OwnerAPIBudgetPolicy
from billing import api_usage
from . import test_smart_ads as fixtures
from .test_finance_period import Response
from .test_onboarding_trial import token_for
from .models import Product,SmartAnalyticsSnapshot as Snapshot
from . import smart_analytics as a

def sample(nm,p,**changes):
    selected={"period":p["selected"],"openCount":100,"cartCount":20,"orderCount":10,
        "buyoutCount":8,"cancelCount":2,"orderSum":10000,"buyoutSum":8000,
        "conversions":{"addToCartPercent":20,"cartToOrderPercent":50,"buyoutPercent":80}}
    past={**selected,"period":p["past"],"orderCount":12}
    return {"product":{"nmId":nm,"title":"PRIVATE TITLE"},"statistic":{"selected":selected|changes,"past":past}}

def payload(ids,p):
    return {"data":{"currency":"RUB","products":[sample(n,p) for n in ids]}}

class ContractTests(SimpleTestCase):
    def test_strict_scope_period_unknown_zero(self):
        p=a.periods()
        self.assertTrue(a.valid_periods(p))
        rows=a.normalize_funnel({"data":{"currency":"RUB","products":[sample(123,p,orderCount=None,cancelCount=0)]}},[123,124],p)
        self.assertIsNone(rows[0]["selected"]["orders"])
        self.assertEqual(rows[0]["selected"]["cancels"],0)
        self.assertEqual(rows[0]["selected"]["order_amount"],"10000.00")
        self.assertNotIn("PRIVATE",str(rows))
        self.assertEqual(a.recommendation(rows[0]),"")
        for raw in (payload([999],p),payload([123,123],p),{"data":{"products":[sample(123,p,period=p["past"])]}}):
            with self.assertRaises(a.AnalyticsError): a.normalize_funnel(raw,[123,124],p)
        self.assertEqual(a.normalize_funnel(payload([],p),[123],p),[])
    def test_daily_history_missing_days_and_foreign_id(self):
        p=a.periods()["selected"]
        raw=[{"product":{"nmId":123},"history":[{"date":p["start"],"orderCount":0},
            {"date":p["end"],"orderCount":2,"buyoutCount":1}],"currency":"RUB"}]
        rows=a.normalize_history(raw,123,p)
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[0]["orders"],0)
        self.assertIsNone(rows[0]["buyouts"])
        with self.assertRaises(a.AnalyticsError): a.normalize_history(raw,999,p)
        with self.assertRaises(a.AnalyticsError):
            a.normalize_history([{**raw[0],"history":[raw[0]["history"][0]]*2}],123,p)

    def test_search_contract(self):
        item={"nmId":123,"text":"ботинки","avgPosition":{"current":3},"orders":{"current":0}}
        rows=a.normalize_search({"data":{"items":[item]}},123)
        self.assertEqual(rows[0]["orders"],0)
        self.assertIsNone(rows[0]["opens"])
        for items in ([item,item],[{**item,"nmId":999}],[{**item,"text":""}]):
            with self.assertRaises(a.AnalyticsError): a.normalize_search({"data":{"items":items}},123)

@override_settings(NOSALE_SMART_ANALYTICS_READY=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True,
    SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class AnalyticsTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        fixtures.AdsSellerTests.setUp(self)
        self.token=token_for(kind=1,scopes=(1<<2)|(1<<30))
        self.url=reverse("smart_analytics")
        Product.objects.create(account=self.account,nm_id=123,active=True)
    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.account.pk,"action":action,**kw})
    def connect(self): return self.post("connect",consent="1",token=self.token)
    def snap(self): return Snapshot.objects.get(account=self.account)
    def advance(self):
        now=timezone.now()-timedelta(seconds=1)
        WBRateWindow.objects.all().update(next_at=now)
        Snapshot.objects.all().update(next_at=now)
    def test_consent_scope_and_downgrade(self):
        self.post("connect",consent="0",token=self.token)
        self.post("connect",consent="1",token=token_for(kind=1,scopes=(1<<2)|(1<<30),sid="12345678-0000-4000-8000-000000000002"))
        self.assertFalse(Snapshot.objects.exists())
        self.connect()
        self.assertNotIn(self.token,self.snap().encrypted_token)
        self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
        strict=Client(enforce_csrf_checks=True);strict.force_login(self.user)
        self.assertEqual(strict.post(self.url,{"store_id":self.account.pk,"action":"refresh"}).status_code,403)
        self.grant.plan="standard";self.grant.save(update_fields=["plan"])
        self.assertEqual(self.post("refresh").status_code,403)
        self.assertContains(self.client.get(self.url,{"store_id":self.account.pk}),"Отключить и удалить данные")
        self.post("revoke")
        self.assertFalse(Snapshot.objects.exists())
    def test_pages_bound_owned_cohort_missing_and_search_jam(self):
        Product.objects.bulk_create([Product(account=self.account,nm_id=n,active=True) for n in range(124,175)])
        Product.objects.create(account=self.foreign,nm_id=999,active=True)
        self.connect()
        def response(req,**kw):
            b=json.loads(req.data)
            self.assertNotIn(999,b["nmIds"])
            return Response(200,payload(b["nmIds"],{"selected":b["selectedPeriod"],"past":b["pastPeriod"]}))
        with patch("guard.smart_analytics.urlopen",side_effect=response) as net:
            self.post("refresh")
            self.assertEqual(self.snap().offset,50)
            self.assertFalse(self.snap().complete)
            self.post("more");net.assert_called_once()
            self.advance()
            self.post("more",offset=999)
            self.assertTrue(self.snap().complete)
            self.assertEqual(len(self.snap().rows),52)
            self.assertEqual(self.snap().offset,52)
            self.assertEqual(json.loads(net.call_args.args[0].data)["nmIds"],[173,174])
            self.assertContains(self.client.get(self.url),"Заказов меньше прошлого периода")
            self.advance()
            self.post("search",nm_id=123)
            self.post("search",nm_id=999,jam="1")
            self.assertEqual(net.call_count,2)
            net.side_effect=HTTPError(a.HOST+a.SEARCH,402,"payment",{},io.BytesIO(b""))
            self.post("search",nm_id=123,jam="1")
            self.assertIn("Джем",self.snap().last_error)
            self.assertFalse(self.snap().search)
            self.advance();net.side_effect=None
            net.return_value=Response(200,{"data":{"items":[{"nmId":123,"text":"ботинки","orders":{"current":2}}]}})
            self.post("search",nm_id=123,jam="1")
            req=net.call_args.args[0]
            self.assertEqual(req.full_url,a.HOST+a.SEARCH)
            self.assertEqual(json.loads(req.data)["nmIds"],[123])
            self.assertEqual(json.loads(req.data)["limit"],20)
            self.assertEqual(self.snap().search["rows"][0]["orders"],2)
            self.assertContains(self.client.get(self.url),"ботинки")
            self.advance()
            net.return_value=Response(200,[{"product":{"nmId":123},"history":[{"date":a.periods()["selected"]["end"],"orderCount":2}]}])
            self.post("history",nm_id=123)
            self.assertEqual(net.call_args.args[0].full_url,a.HOST+a.HISTORY)
            self.assertEqual(self.snap().history["rows"][0]["orders"],2)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),5)
        self.assertTrue(all(x.signed for x in MarketplaceAPIAttempt.objects.all()))
    def test_no_unsigned_budget_and_revocation_race(self):
        self.connect()
        with patch("guard.smart_analytics.urlopen") as net:
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=False)
            self.post("refresh")
            self.advance()
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=True)
            OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
            self.post("refresh")
            net.assert_not_called()
            self.advance()
            OwnerAPIBudgetPolicy.objects.filter(pk=1).update(emergency_stop=False)
            def revoked(req,**kw):
                Snapshot.objects.filter(account=self.account).delete()
                b=json.loads(req.data)
                return Response(200,payload(b["nmIds"],{"selected":b["selectedPeriod"],"past":b["pastPeriod"]}))
            net.side_effect=revoked
            self.post("refresh")
            self.assertFalse(Snapshot.objects.exists())
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
    def test_mcp_projection_owner_gate_and_revoke(self):
        from billing.models import OwnerMCPSettings,OwnerMCPAdapter
        from nosale_mcp.server import _read_allowed
        from nosale_mcp.client import definitions,validated_request,MCPToolUnavailable
        from nosale_mcp.adapters import wb
        from guard.smart_chat import _read_answer
        self.connect()
        with patch("guard.smart_analytics.urlopen",return_value=Response(200,payload([123],a.periods()))):
            self.post("refresh")
        claims={"user_id":self.user.pk,"store_id":self.account.pk}
        # TransactionTestCase flush does not re-run seed migrations.
        policy,_=OwnerMCPSettings.objects.update_or_create(pk=1,defaults={"enabled":True,
            "wb_enabled":True,"wb_analytics_enabled":False})
        OwnerMCPAdapter.objects.update_or_create(slug="wb",defaults={"enabled":True})
        self.assertFalse(policy.allows("wb_analytics"))
        with self.assertRaises(PermissionError): _read_allowed(claims,"wb_analytics",wb.analytics,limit=1)
        policy.wb_analytics_enabled=True;policy.save(update_fields=["wb_analytics_enabled"])
        self.assertIn("wb_analytics",[x["function"]["name"] for x in definitions("wb",policy=policy)])
        with self.assertRaises(MCPToolUnavailable): validated_request("wb_analytics",{"store_id":self.foreign.pk})
        with patch("guard.smart_analytics.urlopen") as network:
            result=_read_allowed(claims,"wb_analytics",wb.analytics,limit=1)
            self.assertEqual(result["items"][0]["selected"]["orders"],10)
            self.assertFalse(result["profit_verified"])
            self.assertIn("заказы 10 / 12",_read_answer("wb_analytics",result))
            self.assertNotIn(self.token,str(result))
            with self.assertRaises(PermissionError): _read_allowed(claims,"wb_analytics",wb.analytics,limit=6)
            self.post("revoke")
            self.assertEqual(_read_allowed(claims,"wb_analytics",wb.analytics,limit=1)["items"],[])
            network.assert_not_called()

    def test_cache_freshness_and_read_only_token(self):
        self.post("connect",consent="1",token=token_for(kind=1,scopes=1<<2))
        self.assertFalse(Snapshot.objects.exists())
        self.connect()
        with patch("guard.smart_analytics.urlopen",return_value=Response(200,payload([123],a.periods()))) as network:
            self.post("refresh")
            self.advance()
            self.post("refresh")
            network.assert_called_once()
            Snapshot.objects.filter(account=self.account).update(fetched_at=timezone.now()-timedelta(hours=3))
            self.assertNotContains(self.client.get(self.url),"Заказов меньше прошлого периода")
            self.post("refresh")
            self.assertEqual(network.call_count,2)
            self.advance()
            network.return_value=Response(200,[{"product":{"nmId":123},"history":[{"date":a.periods()["selected"]["end"],"orderCount":2}]}])
            self.post("history",nm_id=123)
            self.advance()
            self.post("history",nm_id=123)
            self.assertEqual(network.call_count,3)
            snap=self.snap()
            old={**snap.history,"fetched_at":(timezone.now()-timedelta(hours=3)).isoformat()}
            Snapshot.objects.filter(pk=snap.pk).update(history=old)
            self.assertContains(self.client.get(self.url),"Свежесть истории не подтверждена.")
            self.post("history",nm_id=123)
            self.assertEqual(network.call_count,4)

    def test_partial_and_stale_no_recommendation(self):
        self.connect()
        with patch("guard.smart_analytics.urlopen",return_value=Response(200,payload([],a.periods()))):
            self.post("refresh")
        self.assertFalse(self.snap().complete)
        self.assertEqual(self.snap().rows,[])
        self.assertContains(self.client.get(self.url),"Неполная выборка")
        self.advance()
        with patch("guard.smart_analytics.urlopen",return_value=Response(200,payload([123],a.periods()))):
            self.post("refresh")
        self.assertContains(self.client.get(self.url),"Заказов меньше прошлого периода")
        Snapshot.objects.filter(account=self.account).update(fetched_at=timezone.now()-timedelta(days=2))
        self.assertNotContains(self.client.get(self.url),"Заказов меньше прошлого периода")
        Product.objects.filter(account=self.account,nm_id=123).update(active=False)
        self.assertNotContains(self.client.get(self.url),"WB 123")
