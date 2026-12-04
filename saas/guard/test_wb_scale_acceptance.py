"""Isolated Standard scale acceptance; no outbound provider traffic.

Real Django/PostgreSQL models and guard scheduler, synthetic paged WB.
Wall clock is measured for local work; due-time advances emulate separate
admitted cycles and are NOT a live throughput or SLA measurement.
"""
from datetime import timedelta
import json
from time import perf_counter
from unittest.mock import Mock,patch

from django.contrib.auth.models import User
from django.test import TestCase,override_settings
from django.utils import timezone
from billing.models import OwnerOperationsSettings
from .models import GuardAccount,Product,WBInventoryScan
from .monitor import run_due_checks
from .test_onboarding_trial import token_for
from .store_identity import wb_identity
from .wb import WBApiError


@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,
    SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class StandardScaleAcceptanceTests(TestCase):
    def test_multi_store_catalog_matrix_real_scheduler(self):
        now=timezone.now()
        old=now-timedelta(days=1)
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={
            "guard_checks_enabled":True,"wb_card_refresh_minutes":360})
        seller=User.objects.create_user("scale-seller")
        other=User.objects.create_user("scale-other")
        tokens={}
        clients={}
        records=[]
        for index,size in enumerate((50,100,500,1000,10000),1):
            # Two customers, several stores on each, overlapping article IDs.
            user=seller if index<=3 else other
            tok=token_for(kind=1,sid=f"12345678-0000-4000-8000-{index:012d}")
            key=f"synthetic-{index}"
            tokens[key]=tok
            account=GuardAccount.objects.create(user=user,marketplace="wb",token_ciphertext=key,
                external_store_identity=wb_identity(tok),enabled=True,check_requested=True,
                default_allowed_discount=25,interval_minutes=10,next_check_at=now,
                initial_sync_completed_at=old,last_check_at=old,wb_cards_refreshed_at=now)
            marker=1000+index
            wb=Mock()
            def page(offset,*,count=size,price=marker):
                n=min(1000,max(0,count-offset))
                return ([{"nmID":nm,"discount":10,"currencyIsoCode4217":"RUB",
                    "editableSizePrice":False,"sizes":[{"price":price,"discountedPrice":str(price*9/10)}]}
                    for nm in range(offset+1,offset+n+1)],offset+1000 if n==1000 else None)
            wb.get_product_page.side_effect=page
            clients[tok]=wb
            records.append((account,size,wb,marker))
        started=perf_counter()
        cycles=0
        with patch("guard.monitor.decrypt_token",side_effect=tokens.__getitem__),patch(
                "guard.monitor.WBClient",side_effect=clients.__getitem__),patch(
                "billing.wb_rate_gate.signed_profile_ready",return_value=True):
            for _ in range(12):
                if not GuardAccount.objects.filter(check_requested=True).exists():
                    break
                GuardAccount.objects.filter(check_requested=True).update(next_check_at=timezone.now())
                self.assertGreater(run_due_checks(),0)
                cycles+=1
                for account,size,wb,marker in records:
                    account.refresh_from_db()
                    if account.check_requested:
                        self.assertEqual(account.last_check_at,old)
                        self.assertLessEqual(account.next_check_at-timezone.now(),timedelta(seconds=5))
                        self.assertTrue(WBInventoryScan.objects.filter(account=account).exists())
        elapsed=perf_counter()-started
        self.assertFalse(GuardAccount.objects.filter(check_requested=True).exists())
        report=[]
        for account,size,wb,marker in records:
            account.refresh_from_db()
            self.assertEqual(Product.objects.filter(account=account,active=True).count(),size)
            self.assertEqual(Product.objects.get(account=account,nm_id=1).price,marker)
            expected=size//1000+1
            self.assertEqual(wb.get_product_page.call_count,expected)
            self.assertEqual([call.args[0] for call in wb.get_product_page.call_args_list],
                list(range(0,expected*1000,1000)))
            self.assertEqual(account.next_check_at-account.last_check_at,timedelta(minutes=10))
            wb.get_product_card_page.assert_not_called()
            wb.submit_discounts.assert_not_called()
            wb.submit_price_changes.assert_not_called()
            report.append({"products":size,"price_pages":expected})
        self.assertEqual(Product.objects.count(),sum(row["products"] for row in report))
        self.assertFalse(WBInventoryScan.objects.exists())
        print("WB_SCALE_MATRIX "+json.dumps({"db":__import__("django.db",fromlist=["connection"]).connection.vendor,
            "stores":len(records),"customers":2,"cycles":cycles,"elapsed_local_seconds":round(elapsed,3),
            "catalogs":report,"provider_network_calls":0,"completed_products":Product.objects.count()},sort_keys=True))

    def test_429_after_first_page_preserves_observations_and_provider_pause(self):
        now=timezone.now()
        old=now-timedelta(days=1)
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True,
            "wb_card_refresh_minutes":360})
        user=User.objects.create_user("scale-429")
        tok=token_for(kind=1)
        account=GuardAccount.objects.create(user=user,marketplace="wb",token_ciphertext="synthetic",
            external_store_identity=wb_identity(tok),enabled=True,check_requested=True,interval_minutes=10,default_allowed_discount=25,
            initial_sync_completed_at=old,last_check_at=old,next_check_at=now,wb_cards_refreshed_at=now)
        from .test_wb_inventory_scan import goods
        wb=Mock()
        wb.get_product_page.side_effect=[(goods(1,1000),1000),WBApiError("synthetic 429",429,7200),
            (goods(1001,1),None)]
        with patch("guard.monitor.decrypt_token",return_value=tok),patch("guard.monitor.WBClient",return_value=wb),patch(
                "billing.wb_rate_gate.signed_profile_ready",return_value=True):
            self.assertEqual(run_due_checks(),1)
            GuardAccount.objects.filter(pk=account.pk).update(next_check_at=timezone.now())
            self.assertEqual(run_due_checks(),1)
            account.refresh_from_db()
            self.assertEqual(account.last_check_at,old)
            self.assertEqual(WBInventoryScan.objects.get(account=account).next_offset,1000)
            self.assertIn("HTTP 429",account.last_error)
            self.assertGreaterEqual(account.next_check_at,timezone.now()+timedelta(seconds=7190))
            self.assertEqual(run_due_checks(),0)
            self.assertEqual(wb.get_product_page.call_count,2)
            # Simulate the passage of the provider pause, not an actual early retry.
            GuardAccount.objects.filter(pk=account.pk).update(next_check_at=timezone.now())
            self.assertEqual(run_due_checks(),1)
        account.refresh_from_db()
        self.assertGreater(account.last_check_at,old)
        self.assertEqual(Product.objects.filter(account=account,active=True).count(),1001)
        self.assertFalse(WBInventoryScan.objects.filter(account=account).exists())
        wb.submit_discounts.assert_not_called()
