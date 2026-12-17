from unittest.mock import patch
from datetime import timedelta
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from django.conf import settings
from django.db import connections,close_old_connections
from django.db.models import Sum
from django.test import TestCase,TransactionTestCase,override_settings
from django.utils import timezone
from .api_usage import Scope,attempt,optional_work,is_optional_request,use_scope,reconciliation_work,UsageUnavailable
from .api_budget import BudgetDenied,ProtectionBudgetDenied,optional_ceiling,budget_summary,month_start
from .models import OwnerAPIBudgetPolicy,MarketplacePriceRevision,MarketplacePriceSelection,MarketplaceAPIAttempt
from .marketplace_policy_forms import BudgetForm
from .test_api_usage import rule

PRICE="https://discounts-prices-api.wildberries.ru"
CARD="https://content-api.wildberries.ru"
ADS="https://advert-api.wildberries.ru"
READ="/api/v2/list/goods/filter"
CARDS="/content/v2/get/cards/list"
CAT="/api/advert/v3/adverts"
SCOPE=Scope(1,1,"a"*64)

@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_WB_NETWORK_ENABLED=False)
class ProtectionBudgetTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        revision=MarketplacePriceRevision.objects.create(marketplace="wb",source_sha256="d"*64,
            effective_date=timezone.localdate(),rules=[
                rule("GET",READ,"test",10,10,"call"),
                rule("POST",CARDS,"test",10,10,"call"),
                rule("GET",CAT,"test",10,10,"call")])
        MarketplacePriceSelection.objects.create(marketplace="wb",revision=revision)
        self.policy,_=OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={
            "enabled":True,"service_kopecks":100,"protection_reserve_percent":40})
    def send(self,host=ADS,method="GET",path=CAT,body=None,scope=SCOPE):
        with attempt("wb",method,host,path,body,scope=scope,signed=True) as cap:
            cap.response(200,{})
    def test_core_headroom_and_no_bypass_via_shared_endpoint(self):
        for _ in range(5): self.send()
        self.send(CARD,"POST",CARDS,{"settings":{"filter":{"textSearch":"1"}}})
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),6)
        for args in ((ADS,"GET",CAT,None),(CARD,"POST",CARDS,{"settings":{"filter":{"textSearch":"1"}}})):
            with self.assertRaises(ProtectionBudgetDenied): self.send(*args)
        with optional_work():
            with self.assertRaises(ProtectionBudgetDenied): self.send(PRICE,"GET",READ)
        # Shared full card listing, ordinary price refresh, readback outside
        # optional context, each still admitted up to the original cap.
        self.send(CARD,"POST",CARDS,{"settings":{"filter":{"withPhoto":-1}}})
        for _ in range(3): self.send(PRICE,"GET",READ)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),10)
        with self.assertRaises(BudgetDenied): self.send(PRICE,"GET",READ)
        self.assertEqual(budget_summary(self.policy)["optional_remaining"],0)
    def test_reconciliation_read_cannot_bypass_hard_cap_or_leak_context(self):
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(protection_reserve_percent=100,service_kopecks=10)
        with self.assertRaises(ProtectionBudgetDenied): self.send()
        with use_scope(SCOPE):
            with self.assertRaises(UsageUnavailable):
                with reconciliation_work(SCOPE,(ADS,"GET","/adv/v0/pause")):
                    self.fail("Write must never gain reconciliation headroom")
            with reconciliation_work(SCOPE,(ADS,"GET",CAT)):
                with self.assertRaises(ProtectionBudgetDenied):
                    self.send(scope=Scope(2,2,"b"*64))
                self.send()
                with self.assertRaises(BudgetDenied): self.send()
            with self.assertRaises(ProtectionBudgetDenied): self.send()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(service_kopecks=100,emergency_stop=True)
        with use_scope(SCOPE),reconciliation_work(SCOPE,(ADS,"GET",CAT)):
            with self.assertRaises(BudgetDenied): self.send()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

    def test_customer_store_caps_and_policy_off(self):
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(customer_kopecks=30,store_kopecks=20)
        self.send()
        with self.assertRaises(ProtectionBudgetDenied): self.send()
        self.send(PRICE,"GET",READ)
        with self.assertRaises(ProtectionBudgetDenied): self.send(scope=Scope(1,2,"b"*64))
        self.send(PRICE,"GET",READ,scope=Scope(1,2,"b"*64))
        self.send(scope=Scope(2,3,"c"*64))
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(protection_reserve_percent=0,customer_kopecks=None,store_kopecks=None)
        self.send()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),5)
    def test_concurrent_optional_cannot_consume_reserved_headroom(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS=="default":
            self.skipTest("Independent concurrent locks require PostgreSQL")
        def worker(n):
            close_old_connections()
            try:
                self.send(scope=Scope(n+1,n+1,format(n+1,"064x")))
                return True
            except ProtectionBudgetDenied:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=8) as pool:
            result=list(pool.map(worker,range(24)))
        self.assertEqual(sum(result),6)
        for _ in range(4): self.send(PRICE,"GET",READ)
        self.assertEqual(MarketplaceAPIAttempt.objects.aggregate(n=Sum("budget_exposure_kopecks"))["n"],100)
    def test_month_boundary_preserves_pending_and_late_completion(self):
        start = month_start()
        self.send(PRICE,"GET",READ)
        row = MarketplaceAPIAttempt.objects.get()
        row.started_at = start-timedelta(seconds=1)
        row.finished_at = None
        row.status = None
        row.units = None
        row.outcome = "pending"
        row.save()
        # One previous-month pending reserve consumes current cap/headroom.
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(service_kopecks=10,
            protection_reserve_percent=0)
        self.assertEqual(budget_summary(self.policy)["carryover"],10)
        with self.assertRaises(BudgetDenied):
            self.send(PRICE,"GET",READ)
        # A definitive completion in the new period remains counted.
        row.status=200
        row.units=1
        row.outcome="ok"
        row.finished_at=start
        row.save()
        with self.assertRaises(BudgetDenied):
            self.send(PRICE,"GET",READ)
        # A completed request wholly before the period doesn't use new cap.
        row.finished_at=start-timedelta(microseconds=1)
        row.save()
        self.assertEqual(budget_summary(self.policy)["carryover"],0)
        self.send(PRICE,"GET",READ)

    def test_unbounded_prior_receipt_blocks_affected_store_without_global_cap(self):
        self.send(PRICE,"GET",READ)
        row=MarketplaceAPIAttempt.objects.get()
        row.started_at=month_start()-timedelta(seconds=1)
        row.finished_at=row.started_at
        row.status=None
        row.units=None
        row.outcome="transport_unknown"
        row.budget_exposure_kopecks=None
        row.save()
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(service_kopecks=None,
            customer_kopecks=None,store_kopecks=100,protection_reserve_percent=0)
        with self.assertRaisesMessage(BudgetDenied,"переходящий расход"):
            self.send(PRICE,"GET",READ)
        # Different verified store must not inherit that store's liability.
        self.send(PRICE,"GET",READ,scope=Scope(1,2,"b"*64))

    def test_invalid_policy_blocks_optional_only(self):
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(service_kopecks=None)
        with self.assertRaises(ProtectionBudgetDenied): self.send()
        self.send(PRICE,"GET",READ)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

class ProtectionFormTests(TestCase):
    def test_form_and_nested_context(self):
        data={"enabled":"on","service_kopecks":100,"warning_percent":80,"protection_reserve_percent":40,"confirm":"on"}
        self.assertTrue(BudgetForm(data).is_valid())
        self.assertFalse(BudgetForm({**data,"service_kopecks":""}).is_valid())
        self.assertFalse(BudgetForm({**data,"protection_reserve_percent":101}).is_valid())
        self.assertEqual(optional_ceiling(101,40),60)
        self.assertFalse(is_optional_request(PRICE,"GET",READ,None))
        with optional_work():
            with optional_work(): self.assertTrue(is_optional_request(PRICE,"GET",READ,None))
            self.assertTrue(is_optional_request(PRICE,"GET",READ,None))
        self.assertFalse(is_optional_request(PRICE,"GET",READ,None))

    def test_denied_queued_smart_job_does_not_stop_base_scheduler(self):
        from django.contrib.auth import get_user_model
        from guard.models import GuardAccount,WBManualPriceEdit
        from guard.manual_price_edits import process_manual
        from guard.wb import WBProtectionBudgetDeferred
        account=GuardAccount.objects.create(user=get_user_model().objects.create_user("priority-seller"))
        # Marker is already present on Smart promo rows and remains even if
        # proposal is missing. Mock only phase boundary, real DB state change.
        job=WBManualPriceEdit.objects.create(pk=uuid4(),account=account,state="queued",
            rows=[{"smart_promo_economics":1}],rules_version=account.rules_version,
            credential_digest="a"*64,expires_at=timezone.now())
        def denied(*a,**kw):
            self.assertTrue(is_optional_request(PRICE,"GET",READ,None))
            raise WBProtectionBudgetDeferred("synthetic")
        with patch("guard.manual_price_edits._process_manual_phase",side_effect=denied):
            self.assertIsNone(process_manual(account,object(),token="synthetic"))
        job.refresh_from_db();self.assertEqual(job.state,"failed")
        self.assertFalse(is_optional_request(PRICE,"GET",READ,None))


def configure_reconciliation_headroom(method,path):
    """Synthetic price revision for real adapter readback regression.
    Reserve 100% of hard cap: ordinary optional paid calls must be denied.
    Existing already-sent fixture receipts were made before cap activation.
    """
    revision=MarketplacePriceRevision.objects.create(marketplace="wb",source_sha256="e"*64,
        effective_date=timezone.localdate(),rules=[rule(method,path,"test_readback",100,10,"call")])
    MarketplacePriceSelection.objects.update_or_create(marketplace="wb",defaults={"revision":revision})
    OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"enabled":True,"service_kopecks":10,
        "protection_reserve_percent":100})
