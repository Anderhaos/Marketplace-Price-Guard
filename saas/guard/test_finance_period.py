"""Synthetic current Finance period: real durable admission, mocked HTTP only."""
import io
import json
from datetime import date,timedelta
from unittest.mock import patch
from urllib.error import HTTPError

from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client,SimpleTestCase,TransactionTestCase,override_settings
from django.urls import reverse
from django.utils import timezone
from billing import api_usage,wb_rate_gate
from billing.models import AccessGrant,OwnerWBServiceSecret,MarketplaceAPIAttempt,WBRateWindow,OwnerAPIBudgetPolicy
from .crypto import encrypt_token
from .finance import FinanceUnavailable,BASE_URL
from .finance_period import (MODE,PATH,FIELDS,normalize_period_page,period_bounds,
    fetch_period_page,require_base_finance_token)
from .models import GuardAccount,FinanceSnapshot,FinanceRateGate
from .store_identity import wb_identity
from .test_onboarding_trial import token_for

def sample(report=10,rrd=1,**changes):
    return {"reportId":report,"rrdId":rrd,"nmId":123,"currency":"RUB",
        "docTypeName":"Продажа","sellerOperName":"Продажа","quantity":1,
        "rrDate":"2026-11-29","retailAmount":"800","forPay":"650.00","commissionPercent":10,
        "ppvzSalesCommission":"80","deliveryService":"50","rebillLogisticCost":"1.349",
        "returnAmount":0,"paidStorage":"0","srid":"PRIVATE ORDER","sellerFinanceName":"PRIVATE NAME",**changes}

class Response:
    def __init__(self,status,rows=None,headers=None):
        self.status=status
        self.headers=headers or {}
        self.payload=json.dumps(rows).encode() if rows is not None else b""
    def __enter__(self):return self
    def __exit__(self,*_):return False
    def read(self,n):return self.payload[:n]


class PeriodContractTests(SimpleTestCase):
    def test_strict_cursor_and_multi_report_fields(self):
        rows=normalize_period_page([sample(10,1),sample(11,2,sellerOperName="PRIVATE ADJUSTMENT",
            quantity=None,deliveryService=None,rebillLogisticCost="0e-999999")])
        self.assertEqual([r["report_id"] for r in rows],[10,11])
        self.assertEqual(rows[0]["operation"],"sale")
        self.assertEqual(rows[0]["commission_amount"],"80")
        self.assertEqual(rows[0]["logistics"],"50")
        self.assertEqual(rows[0]["rebill_logistics"],"1.349")
        self.assertEqual(rows[0]["reverse_delivery_count"],0)
        self.assertEqual(rows[0]["storage"],"0")
        self.assertEqual(rows[1]["operation"],"unknown")
        self.assertIsNone(rows[1]["quantity"])
        self.assertIsNone(rows[1]["logistics"])
        self.assertEqual(rows[1]["rebill_logistics"],"0")
        self.assertNotIn("PRIVATE",json.dumps(rows))
        self.assertFalse(rows[0]["profit_verified"])
        for raw,cursor in (([],0),([sample(rrd=2),sample(rrd=1)],0),([sample(rrd=1)],1),
                           ([sample(report=True)],0),([sample(rrd=True)],0),([sample()]*31,0)):
            with self.assertRaises(FinanceUnavailable):
                normalize_period_page(raw,after_rrd_id=cursor)

    def test_delivery_operation_is_not_goods_return(self):
        rows=normalize_period_page([sample(rrd=1,docTypeName="",sellerOperName="Доставка",
            quantity=0,deliveryAmount=0,returnAmount=1),
            sample(rrd=2,docTypeName="Возврат",sellerOperName="Возврат",
                quantity=1,deliveryAmount=0,returnAmount=0)])
        self.assertEqual(rows[0]["operation"],"logistics")
        self.assertEqual(rows[0]["document_type"],"unknown")
        self.assertEqual(rows[0]["quantity"],0)
        self.assertEqual(rows[0]["delivery_count"],0)
        self.assertEqual(rows[0]["reverse_delivery_count"],1)
        self.assertEqual(rows[1]["operation"],"return")
        self.assertEqual(rows[1]["document_type"],"return")
        self.assertEqual(rows[1]["quantity"],1)
        self.assertEqual(rows[1]["reverse_delivery_count"],0)
        self.assertFalse(any(row["profit_verified"] for row in rows))

    def test_period_range_and_no_unsigned_label(self):
        today=date(2026,12,5)
        self.assertEqual(period_bounds("2026-11-05","2026-12-04",today=today),
            (date(2026,11,5),date(2026,12,4)))
        for start,end in (("2026-10-01","2026-12-04"),("2026-12-05","2026-12-05"),
                          ("2026-12-04","2026-12-01"),("2024-01-01","2024-01-02"),("bad","2026-12-01")):
            with self.assertRaises(FinanceUnavailable):
                period_bounds(start,end,today=today)
        self.assertEqual(api_usage.endpoint_label("wb",BASE_URL,PATH),"finance-api:"+PATH)
        self.assertEqual(api_usage.endpoint_label("wb","https://content-api.wildberries.ru",PATH),"(неизвестный метод)")


@override_settings(SAAS_WB_NETWORK_ENABLED=True,NOSALE_WB_FINANCE_ENABLED=True,
    NOSALE_WB_FINANCE_PERIOD_READY=True,SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class PeriodSellerTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        self.user=User.objects.create_user("period-seller",password="test")
        self.other=User.objects.create_user("period-other")
        self.price_token=token_for(kind=1)
        self.token=token_for(kind=1,scopes=1<<13)
        self.store=GuardAccount.objects.create(user=self.user,marketplace="wb",
            token_ciphertext=encrypt_token(self.price_token),external_store_identity=wb_identity(self.price_token),
            initial_sync_completed_at=timezone.now())
        self.foreign=GuardAccount.objects.create(user=self.other,marketplace="wb")
        AccessGrant.objects.create(user=self.user,source="admin",source_ref="period",
            plan="standard",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerWBServiceSecret.objects.update_or_create(pk=1,defaults={
            "encrypted_secret":encrypt_token("fixture-registration-secret"),"enabled":True})
        self.client.force_login(self.user)
        self.url=reverse("finance_audit")
        self.start,self.end="2026-11-23","2026-11-29"

    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.store.pk,"action":action,**kw})

    def connect(self,**kw):
        return self.post("connect",**{"finance_consent":"yes","finance_token":self.token,**kw})

    def snapshot(self):
        return FinanceSnapshot.objects.get(account=self.store)

    def fetch(self,cursor=0):
        with api_usage.use_scope(api_usage.scope_for(self.store)):
            return fetch_period_page(self.store,self.token,self.start,self.end,cursor)

    def reset_windows_for_fixture(self):
        # Only synthetic time advancement; real implementation never resets a quota.
        before=timezone.now()-timedelta(seconds=1)
        FinanceRateGate.objects.all().update(next_allowed_at=before)
        FinanceSnapshot.objects.all().update(next_refresh_at=before)
        WBRateWindow.objects.all().update(next_at=before)

    def test_base_consent_identity_gate_and_no_legacy_fallback(self):
        bad=token_for(kind=1,scopes=1<<13,sid="12345678-0000-4000-8000-000000000002")
        for kwargs in ({"finance_consent":"no"},{"finance_token":bad},{"finance_token":self.price_token},
                       {"finance_token":token_for(kind=3,scopes=1<<13)}):
            self.connect(**kwargs)
            self.assertFalse(FinanceSnapshot.objects.exists())
        with self.settings(NOSALE_WB_FINANCE_PERIOD_READY=False):
            self.connect()
            self.assertFalse(FinanceSnapshot.objects.exists())
        self.assertEqual(self.connect().status_code,302)
        snap=self.snapshot()
        self.assertEqual(snap.mode,MODE)
        self.assertEqual(snap.period_identity,self.store.external_store_identity)
        self.assertNotIn(self.token,snap.encrypted_finance_token)
        with patch("guard.finance.build_opener") as opener:
            self.post("refresh")
            self.post("detail",report_id="10")
            self.post("period_refresh",date_from="bad",date_to=self.end)
            self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
            self.assertEqual(self.connect(store_id=self.foreign.pk).status_code,404)
            page=self.client.get(self.url,{"store_id":self.store.pk})
            self.assertContains(page,"Операции за период")
            self.assertNotContains(page,self.token)
            self.assertIn("no-store",page["Cache-Control"])
            opener.assert_not_called()
        secure=Client(enforce_csrf_checks=True)
        secure.force_login(self.user)
        self.assertEqual(secure.post(self.url,{"store_id":self.store.pk,"action":"period_refresh"}).status_code,403)
        with self.settings(NOSALE_WB_FINANCE_PERIOD_READY=False):
            self.post("revoke")
        self.assertFalse(FinanceSnapshot.objects.exists())

    def test_fixed_signed_transport_receipt_and_provider_rate(self):
        with patch("guard.finance.build_opener") as factory:
            factory.return_value.open.return_value=Response(200,[sample()])
            rows,partial=self.fetch()
            self.assertTrue(partial)
            self.assertEqual(rows[0]["logistics"],"50")
            req=factory.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url,BASE_URL+PATH)
            self.assertEqual(req.get_method(),"POST")
            self.assertEqual(req.get_header("Authorization"),self.token)
            self.assertEqual(req.get_header("X-client-secret"),"fixture-registration-secret")
            body=json.loads(req.data)
            self.assertEqual(body,{"dateFrom":self.start,"dateTo":self.end,"period":"weekly",
                "limit":30,"rrdId":0,"fields":list(FIELDS)})
            self.assertNotIn("srid",body["fields"])
            with self.assertRaises(FinanceUnavailable):
                self.fetch()
            factory.return_value.open.assert_called_once()
        receipt=MarketplaceAPIAttempt.objects.get(endpoint="finance-api:"+PATH)
        self.assertTrue(receipt.signed)
        self.assertEqual(receipt.provider_store_key,self.store.external_store_identity)
        self.assertEqual(receipt.status,200)
        self.assertEqual(WBRateWindow.objects.count(),2)
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
        self.reset_windows_for_fixture()
        with patch("guard.finance.build_opener") as factory:
            factory.return_value.open.side_effect=HTTPError(BASE_URL+PATH,429,"rate",{"X-Ratelimit-Retry":"300"},io.BytesIO(b""))
            with self.assertRaises(FinanceUnavailable):
                self.fetch()
        self.assertTrue(all(w.next_at>=timezone.now()+timedelta(seconds=295) for w in WBRateWindow.objects.all()))
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())

    def test_no_unsigned_budget_or_missing_scope_network(self):
        with patch("guard.finance.build_opener") as factory:
            with self.assertRaises(FinanceUnavailable):
                fetch_period_page(self.store,self.token,self.start,self.end)
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=False)
            with self.assertRaises(FinanceUnavailable):
                self.fetch()
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=True)
            OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
            with self.assertRaises(FinanceUnavailable):
                self.fetch()
            factory.assert_not_called()
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
        with self.settings(NOSALE_WB_FINANCE_PERIOD_READY=False):
            with self.assertRaises(FinanceUnavailable):
                self.fetch()

    def test_manual_pages_server_cursor_and_204_only_completion(self):
        self.connect()
        with patch("guard.finance.build_opener") as factory:
            opener=factory.return_value.open
            opener.return_value=Response(200,[sample(10,1),sample(11,2)])
            self.post("period_refresh",date_from=self.start,date_to=self.end,rrdId=999)
            snap=self.snapshot()
            self.assertEqual(snap.period_start.isoformat(),self.start)
            self.assertEqual(len(snap.detail_rows),2)
            self.assertTrue(snap.detail_partial)
            self.assertEqual(json.loads(opener.call_args.args[0].data)["rrdId"],0)
            self.post("period_more")
            opener.assert_called_once()
            self.reset_windows_for_fixture()
            opener.return_value=Response(200,[sample(11,3)])
            self.post("period_more",date_from="2024-01-29",date_to="2024-01-30",rrdId=999)
            self.assertEqual(json.loads(opener.call_args.args[0].data)["rrdId"],2)
            self.assertEqual(json.loads(opener.call_args.args[0].data)["dateFrom"],self.start)
            self.assertEqual(len(self.snapshot().detail_rows),3)
            self.reset_windows_for_fixture()
            opener.return_value=Response(200,[])
            self.post("period_more")
            self.assertTrue(self.snapshot().detail_partial)
            self.assertEqual(len(self.snapshot().detail_rows),3)
            self.reset_windows_for_fixture()
            opener.return_value=Response(204)
            self.post("period_more")
            self.assertFalse(self.snapshot().detail_partial)
            self.assertEqual(len(self.snapshot().detail_rows),3)
            count=opener.call_count
            self.reset_windows_for_fixture()
            self.post("period_more")
            self.assertEqual(opener.call_count,count)
        page=self.client.get(self.url)
        self.assertContains(page,"WB вернул 204")
        self.assertContains(page,"Логистика: 50")
        self.assertNotContains(page,"PRIVATE")
        self.assertFalse(self.snapshot().reports)

    def test_revocation_rotation_and_identity_change_do_not_publish(self):
        self.connect()
        def revoked(*args,**kw):
            FinanceSnapshot.objects.filter(account=self.store).delete()
            return Response(200,[sample()])
        with patch("guard.finance.build_opener") as factory:
            factory.return_value.open.side_effect=revoked
            self.post("period_refresh",date_from=self.start,date_to=self.end)
        self.assertFalse(FinanceSnapshot.objects.exists())
        self.connect()
        self.reset_windows_for_fixture()
        def changed(*args,**kw):
            GuardAccount.objects.filter(pk=self.store.pk).update(external_store_identity="b"*64)
            return Response(200,[sample()])
        with patch("guard.finance.build_opener") as factory:
            factory.return_value.open.side_effect=changed
            self.post("period_refresh",date_from=self.start,date_to=self.end)
        self.assertFalse(self.snapshot().detail_rows)
        page=self.client.get(self.url)
        self.assertNotContains(page,"Операции за период")
        self.assertContains(page,"Отключить и удалить")
