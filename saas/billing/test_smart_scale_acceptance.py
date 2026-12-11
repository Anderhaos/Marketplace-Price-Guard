"""Smart shared admission and owner-report scale acceptance, zero provider traffic.

Real DB transactions/locks and accounting primitives. No seller API requests,
no live quotas or throughput claims. Existing Standard catalogue scheduler matrix
remains independently exercised by guard.test_wb_scale_acceptance.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io,json
from time import perf_counter
from urllib.error import HTTPError,URLError
from uuid import uuid4

from django.conf import settings
from django.db import connection,connections,close_old_connections
from django.db.models import Sum
from django.test import TestCase,TransactionTestCase,override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from . import api_budget,api_usage,wb_rate_gate
from .models import (MarketplaceAPIAttempt,MarketplacePriceRevision,MarketplacePriceSelection,
    OwnerAPIBudgetPolicy,WBRateWindow)
from .smart_readiness import smart_report,METHODS
from .test_api_usage import rule

PRICE=("https://discounts-prices-api.wildberries.ru","GET","/api/v2/list/goods/filter")
ADS=("https://advert-api.wildberries.ru","GET","/api/advert/v3/adverts")
AD_PAUSE=("https://advert-api.wildberries.ru","GET","/adv/v0/pause")
ANALYTICS=("https://seller-analytics-api.wildberries.ru","POST","/api/analytics/v3/sales-funnel/products")
STOCK=("https://seller-analytics-api.wildberries.ru","POST","/api/v2/stocks-report/products/products")
FEEDBACK=("https://feedbacks-api.wildberries.ru","GET","/api/v1/questions")
REPLY=("https://feedbacks-api.wildberries.ru","PATCH","/api/v1/questions")

def scope(n):
    return api_usage.Scope(n//5+1,n+1,format(n+1,"064x"))

def reserve(contract,n,now):
    host,method,path=contract
    return wb_rate_gate.reserve("base",host,method,path,scope(n),signed=True,now=now)

@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_WB_NETWORK_ENABLED=False,
    SAAS_WB_READ_ONLY=False,SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_WB_SIGNED_PRICE_PROFILE_READY=False,
    NOSALE_SMART_ADS_READY=True,NOSALE_SMART_ADS_PAUSE_READY=True,
    NOSALE_SMART_ANALYTICS_READY=True,NOSALE_SMART_FULFILLMENT_READY=True,
    NOSALE_SMART_CONTENT_READY=True,NOSALE_SMART_REPLY_READY=True)
class SmartAdmissionScaleTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}

    def test_concurrent_mixed_service_groups_and_provider_pause(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS=="default":
            self.skipTest("Independent concurrent locks require PostgreSQL")
        now=timezone.now()
        contracts=(PRICE,ADS,AD_PAUSE,ANALYTICS,STOCK,FEEDBACK,REPLY)
        groups=("prices","advertising","advertising","analytics","analytics","feedback","feedback")
        # 28 simultaneous synthetic admissions across 6 customers and 28 stores.
        # All are reservations only; never invoke a transport.
        def worker(n):
            close_old_connections()
            index=n%len(contracts)
            try:
                result=reserve(contracts[index],n,now)
                return groups[index],result,n
            except wb_rate_gate.RateDeferred:
                return groups[index],None,n
            finally:
                connections.close_all()
        start=perf_counter()
        with ThreadPoolExecutor(max_workers=8) as executor:
            rows=list(executor.map(worker,range(28)))
        winners=[(g,r,n) for g,r,n in rows if r is not None]
        self.assertCountEqual([g for g,_,_ in winners],["prices","advertising","analytics","feedback"])
        self.assertEqual(WBRateWindow.objects.filter(pending_request__isnull=False).count(),8)
        analytics=next(r for g,r,_ in winners if g=="analytics")
        for group,r,_ in winners:
            wb_rate_gate.observe(r,429 if group=="analytics" else 200,
                {"Retry-After":"600"} if group=="analytics" else {},now=now)
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
        self.assertTrue(all(x>=now+timedelta(seconds=605) for x in
            WBRateWindow.objects.filter(pk__in=analytics.keys).values_list("next_at",flat=True)))
        # Analytics/fulfillment share the provider pause even on a different store.
        for contract in (ANALYTICS,STOCK):
            with self.assertRaises(wb_rate_gate.RateDeferred):
                reserve(contract,100,now+timedelta(seconds=100))
        # Standard price traffic has an independent rate group; not a claim
        # of priority under the global monetary cap.
        price=reserve(PRICE,101,now+timedelta(seconds=100))
        wb_rate_gate.observe(price,200,{},now=now+timedelta(seconds=100))
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),0)
        print("SMART_RATE_SCALE "+json.dumps({"workers":8,"admission_requests":28,
            "stores":28,"customers":6,"admitted":len(winners),"deferred":28-len(winners),
            "provider_network_calls":0,"elapsed_local_seconds":round(perf_counter()-start,3)},sort_keys=True))

    def test_global_budget_mixed_contention_and_unknown_outcome(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS=="default":
            self.skipTest("Independent concurrent locks require PostgreSQL")
        # Synthetic catalogue: exact prices are test values, not WB tariffs.
        contracts=(PRICE,ADS,ANALYTICS,FEEDBACK)
        revision=MarketplacePriceRevision.objects.create(marketplace="wb",source_sha256="c"*64,
            effective_date=timezone.localdate(),rules=[
                rule(method,path,"test_pool",10,10,"call") for _,method,path in contracts])
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=revision)
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"enabled":True,"service_kopecks":30})
        def worker(n):
            close_old_connections()
            host,method,path=contracts[n%len(contracts)]
            try:
                with api_usage.attempt("wb",method,host,path,scope=scope(n),signed=True) as cap:
                    cap.response(200,{})
                return True
            except api_budget.BudgetDenied:
                return False
            finally:
                connections.close_all()
        start=perf_counter()
        with ThreadPoolExecutor(max_workers=8) as executor:
            admitted=list(executor.map(worker,range(32)))
        self.assertEqual(sum(admitted),3)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),3)
        self.assertEqual(MarketplaceAPIAttempt.objects.aggregate(n=Sum("budget_exposure_kopecks"))["n"],30)
        self.assertEqual(set(MarketplaceAPIAttempt.objects.values_list("units",flat=True)),{1})
        self.assertEqual(len(set(MarketplaceAPIAttempt.objects.values_list("provider_store_key",flat=True))),3)
        # Another complete package reserve is deliberately conservative, even
        # if the three known units fit in the same actual package.
        self.assertEqual(api_usage.usage_report()["package_liability_rub"],"0.10")
        with self.assertRaises(api_budget.BudgetDenied):
            with api_usage.attempt("wb","GET",PRICE[0],PRICE[2],scope=scope(99),signed=True):
                self.fail("Over-budget request must not reach transport")
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(service_kopecks=40)
        host,method,path=ADS
        with self.assertRaises(URLError):
            with api_usage.attempt("wb",method,host,path,scope=scope(99),signed=True):
                raise URLError("synthetic transport loss")
        unknown=MarketplaceAPIAttempt.objects.get(store_id=100)
        self.assertEqual((unknown.outcome,unknown.status,unknown.units,unknown.budget_exposure_kopecks),
                         ("transport_unknown",None,None,10))
        with self.assertRaises(api_budget.BudgetDenied):
            with api_usage.attempt("wb",method,host,path,scope=scope(100),signed=True):
                self.fail("Unknown result must retain its reservation")
        # Known HTTP failure releases only its own reserve.
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(service_kopecks=50)
        for status in (429,503):
            with self.assertRaises(HTTPError):
                with api_usage.attempt("wb",method,host,path,scope=scope(101),signed=True):
                    raise HTTPError(host+path,status,"synthetic",{},io.BytesIO())
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(status__in=(429,503),budget_exposure_kopecks=0).count(),2)
        self.assertEqual(MarketplaceAPIAttempt.objects.aggregate(n=Sum("budget_exposure_kopecks"))["n"],40)
        report=smart_report()
        self.assertFalse(report["public_go"])
        row=next(x for x in report["methods"] if x["endpoint"]=="advert-api:"+path)
        self.assertEqual(row["limited"],1)
        self.assertGreaterEqual(row["unknown"],1)
        print("SMART_BUDGET_SCALE "+json.dumps({"workers":8,"initial_requests":32,"initial_admitted":3,
            "initial_denied":29,"held_unknown_kopecks":10,"provider_network_calls":0,
            "elapsed_local_seconds":round(perf_counter()-start,3)},sort_keys=True))

class SmartReportScaleTests(TestCase):
    def test_bounded_owner_report_10000_attempts_50_stores(self):
        now=timezone.now()
        count=10000
        expected={"attempts":0,"signed_ok":0,"unknown":0,"limited":0}
        def observations():
            for i in range(count):
                _,host,method,path,_=METHODS[i%len(METHODS)]
                variant=i%5
                status=200 if variant in (0,1,2) else 429 if variant==3 else None
                outcome="ok" if variant in (0,1) else "business_error" if variant==2 else "http_error" if variant==3 else "transport_unknown"
                signed=variant!=1
                expected["attempts"]+=1
                expected["signed_ok"]+=int(variant==0)
                expected["unknown"]+=int(variant==4)
                expected["limited"]+=int(variant==3)
                yield MarketplaceAPIAttempt(request_id=uuid4(),started_at=now-timedelta(seconds=i),
                    marketplace="wb",endpoint=host+":"+path,method=method,customer_id=i%10+10001,
                    store_id=i%50+10001,provider_store_key=format(i%50+1,"064x"),classification="paid",
                    package="test",package_size=100,package_price_kopecks=10,
                    units=None if variant==4 else 0 if variant==3 else 1,signed=signed,status=status,
                    outcome=outcome,budget_exposure_kopecks=0 if variant==3 else 10)
        MarketplaceAPIAttempt.objects.bulk_create(observations(),batch_size=250)
        # No Ozon, stale or unknown endpoint can be included in this registry.
        _,host,method,path,_=METHODS[0]
        for market,stamp,label in (("ozon",now,host+":"+path),("wb",now-timedelta(days=31),host+":"+path),
                ("wb",now,"(неизвестный метод)")):
            MarketplaceAPIAttempt.objects.create(request_id=uuid4(),started_at=stamp,marketplace=market,
                endpoint=label,method=method,status=200)
        start=perf_counter()
        with CaptureQueriesContext(connection) as queries:
            report=smart_report(now=now)
        self.assertLessEqual(len(queries),40,"Owner report must not query per seller or receipt")
        self.assertEqual(len(report["methods"]),len(METHODS))
        actual={k:sum(row[k] for row in report["methods"]) for k in expected}
        self.assertEqual(actual,expected)
        self.assertFalse(report["public_go"])
        self.assertNotIn("customer_id",json.dumps(report))
        self.assertNotIn("provider_store_key",json.dumps(report))
        print("SMART_REPORT_SCALE "+json.dumps({"db":connection.vendor,"stores":50,"customers":10,
            "attempts":count,"queries":len(queries),"provider_network_calls":0,
            "elapsed_local_seconds":round(perf_counter()-start,3)},sort_keys=True))
