from datetime import timedelta
from urllib.error import URLError

from django.conf import settings
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from .api_usage import Scope, attempt
from .models import MarketplaceAPIAttempt, OwnerAPIBudgetPolicy, MarketplacePriceSelection, MarketplacePriceRevision
from .package_projection import projection
from .queue_simulation import simulate
from .test_api_usage import price_revision, WB, PRICE, UPLOAD, CALENDAR
from .api_budget import BudgetDenied

class QueueTests(SimpleTestCase):
    def test_exact_pages_and_base_cadence(self):
        for size in (50,100,500,1000,10000):
            with self.subTest(size=size):
                result=simulate([size],72)
                pages=size//1000+1
                self.assertEqual(result["calls"],result["completed"]*pages + result["calls"]%pages)
                self.assertLessEqual(result["completed"],72)
                self.assertEqual(result["max_first_minutes"],(pages-1)*16)
                self.assertEqual(result["min_completed"],result["max_completed"])
                faster=simulate([size],72,signed=True)
                self.assertGreaterEqual(faster["completed"],result["completed"])
        self.assertEqual(simulate([100],72)["completed"],72)
        self.assertEqual(simulate([1000],72)["completed"],40)
        self.assertEqual(simulate([10000],72)["completed"],8)

    def test_shared_rate_and_fairness_with_mixed_catalogue(self):
        sizes=[50,100,500,1000,10000]*200
        a=simulate(sizes,72,signed=True)
        self.assertEqual(a,simulate(sizes,72,signed=True))
        self.assertLessEqual(a["calls"],123429)
        self.assertGreater(a["completed"],0)
        self.assertGreater(a["unachieved"],0)
        self.assertEqual(a["stores_without_scan"],0)
        self.assertGreater(a["min_completed"],0)
        self.assertGreater(a["max_queue_wait_seconds"],0)

    def test_bounds_and_empty_catalogue(self):
        self.assertEqual(simulate([0],1)["calls"],1)
        for sizes,reads in (([],1),([0]*1001,1),([100001],1),([1],0),([1],1441)):
            with self.assertRaises(ValueError):
                simulate(sizes,reads)

@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_WB_NETWORK_ENABLED=False)
class PackageProjectionTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        self.revision=price_revision()
        self.scope=Scope(101,201)
    def read(self,limit=1000):
        return attempt("wb","GET",WB,PRICE,scope=self.scope,params={"limit":limit})
    def test_pool_known_and_pending_even_if_budget_disabled(self):
        for _ in range(2):
            with self.read() as cap:
                cap.response(200,{"data":{"listGoods":[{}]*1000}})
        with self.assertRaises(URLError):
            with self.read():
                raise URLError("synthetic")
        r=projection()
        self.assertEqual(r["observed_cost"],77)
        self.assertEqual(r["projected_cost"],77)
        self.assertEqual(r["missing_units"],1)
        self.assertFalse(r["incomplete"])
        self.assertEqual(r["rows"][0]["upper"],3000)
        # Observation mode records a conservative amount for every bounded
        # request, including an uncertain response; pooled cost stays separate.
        self.assertEqual(r["rows"][0]["unreserved"],0)
        self.assertEqual(r["rows"][0]["hard_reserve"],231)
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(estimated_max_units=1000).count(),3)
    def test_hard_cap_unchanged_and_non2xx_zero(self):
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"enabled":True,"service_kopecks":77})
        with self.read() as cap:
            cap.response(503)
        self.assertEqual(projection()["projected_cost"],0)
        with self.read() as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        with self.assertRaises(BudgetDenied):
            with self.read():
                self.fail("A pooled projection is not a hard-cap allowance")
        self.assertEqual(projection()["rows"][0]["hard_reserve"],77)
    def test_unknown_price_unbounded_and_overrun_fail_closed_projection(self):
        with self.read(1) as cap:
            cap.response(200,{"data":{"listGoods":[{},{}]}})
        with attempt("wb","GET",WB,PRICE,scope=self.scope) as cap:
            cap.response(200,{"unexpected":[]})
        with attempt("wb","GET",WB,"/not-in-registry",scope=self.scope) as cap:
            cap.response(200,{})
        r=projection()
        self.assertIsNone(r["projected_cost"])
        self.assertEqual((r["unknown_price"],r["unbounded"],r["exceeded"]),(1,1,1))
        self.assertEqual(r["observed_cost"],77)
    def test_distinct_revision_and_calendar_month(self):
        with self.read() as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        rev=MarketplacePriceRevision.objects.create(marketplace="wb",source_sha256="a"*64,
            effective_date=timezone.localdate(),rules=self.revision.rules)
        MarketplacePriceSelection.objects.filter(marketplace="wb").update(revision=rev)
        with self.read() as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        self.assertEqual(projection()["projected_cost"],154)
        from .api_budget import month_start
        MarketplaceAPIAttempt.objects.filter(revision_id=self.revision.pk).update(started_at=month_start()-timedelta(seconds=1))
        self.assertEqual(projection()["projected_cost"],77)
    def test_request_count_and_call_count_share_only_matching_package(self):
        with self.read() as cap:
            cap.response(200,{"data":{"listGoods":[{}]}})
        with attempt("wb","POST",WB,UPLOAD,{"data":[{},{}]},scope=self.scope) as cap:
            cap.response(200,{})
        with attempt("wb","GET","https://dp-calendar-api.wildberries.ru",CALENDAR,scope=self.scope) as cap:
            cap.response(200,{})
        r=projection()
        self.assertEqual(r["projected_cost"],122)
        self.assertEqual(dict((x["package"],x["observed"]) for x in r["rows"]),{"calendar":1,"card_price":3})


class TierMatrixTests(SimpleTestCase):
    def test_owner_configured_caps_prices_and_queue(self):
        from types import SimpleNamespace
        from .api_scenario import standard_tier_matrix
        from .test_api_scenario import RULES, VALUES
        tiers=[SimpleNamespace(tier=t,max_products=n,price_kopeks=p,published=False)
            for t,n,p in [("s",100,None),("m",1000,129000),("l",10000,399000)]]
        results=standard_tier_matrix(RULES,{**VALUES,"stores":100,"price_reads":72},tiers,59900)
        self.assertEqual([x["price"] for x in results],["599.00","1290.00","3990.00"])
        self.assertEqual([x["products"] for x in results],[100,1000,10000])
        self.assertTrue(all(not x["published"] for x in results))
        self.assertEqual([x["queue"][0]["completed"] for x in results],[7200,4000,800])
        self.assertEqual([x["queue"][0]["requested"] for x in results],[7200,7200,7200])
        self.assertGreater(float(results[2]["package_cost"]),float(results[0]["package_cost"]))
        self.assertTrue(all(x["package_cost"] is None for x in standard_tier_matrix(None,VALUES,tiers,59900)))
