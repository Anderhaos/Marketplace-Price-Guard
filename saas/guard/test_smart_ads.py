from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.error import HTTPError
import io,json
from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase,TransactionTestCase,Client,override_settings
from django.urls import reverse
from django.utils import timezone
from billing import api_usage
from billing.models import AccessGrant,OwnerWBServiceSecret,WBRateWindow,MarketplaceAPIAttempt,OwnerAPIBudgetPolicy
from .models import GuardAccount,SmartAdvertisingSnapshot
from .crypto import encrypt_token
from .store_identity import wb_identity
from .test_onboarding_trial import token_for
from .test_finance_period import Response
from . import smart_ads as ads
from .wb import WBClient,WBApiError

def campaign(n=7):
    return {"advertId":n,"status":9,"currency":"RUB","settings":{"name":"Fixture campaign","paymentType":"cpm"},
        "nms":[{"nmId":123,"bids":[{"type":"search","value":65000}],"private":"do not persist"}]}

def stat(day="2026-12-01",**changes):
    return {"advertId":7,"nmId":123,"date":day,"placement":"search","conversionType":"direct",
        "currency":"RUB","sum":100,"sumPrice":500,"orders":1,"views":200,"clicks":10,**changes}

class AdsContracts(SimpleTestCase):
    def test_catalog_and_cursor(self):
        rows,nxt=ads.normalize_catalog({"adverts":[campaign()],"next":"cursor.A"})
        self.assertEqual(nxt,"cursor.A")
        self.assertEqual(rows[0]["products"][0]["bids"]["search"],"650.00")
        self.assertNotIn("private",str(rows))
        for payload in ({"adverts":[]},{"adverts":[campaign(),campaign()],"next":""},
            {"adverts":[],"next":"https://evil.example/x"},{"adverts":[campaign(True)],"next":""}):
            with self.assertRaises(ads.AdsError): ads.normalize_catalog(payload)
    def test_direct_ratio_and_separate_attribution(self):
        rows=ads.normalize_stats({"rows":[stat(),stat(conversionType="associated",sum=0,sumPrice=1000)]},
            7,"2026-11-29","2026-12-04")
        m=ads.metrics(rows)
        self.assertEqual(m[0]["drr"],Decimal("20.00"))
        self.assertEqual(m[0]["roas"],Decimal("5.00"))
        self.assertIsNone(m[1]["roas"])
        for bad in (stat(advertId=8),stat(date="2026-12-99"),stat(conversionType=[])):
            with self.assertRaises(ads.AdsError):
                ads.normalize_stats({"rows":[bad]},7,"2026-11-29","2026-12-04")
        with self.assertRaises(ads.AdsError):
            ads.normalize_stats({"rows":[stat(),stat()]},7,"2026-11-29","2026-12-04")
        missing=ads.normalize_stats({"rows":[stat(sum=None)]},7,"2026-11-29","2026-12-04")
        self.assertIsNone(ads.metrics(missing)[0]["drr"])
        self.assertEqual(ads.normalize_budget({"adverts":[{"advertId":7,"currency":"RUB","total":6000}]},7)["total_rub"],"6000.00")
    @override_settings(SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True)
    def test_generic_get_write_is_forbidden(self):
        with patch("guard.wb.urlopen") as network:
            with self.assertRaises(WBApiError):
                WBClient("synthetic")._request_to(ads.HOST,"GET","/adv/v0/start",params={"id":7})
            network.assert_not_called()
        self.assertEqual(api_usage.endpoint_label("wb",ads.HOST,ads.CAT),"advert-api:"+ads.CAT)
        self.assertEqual(api_usage.endpoint_label("wb",ads.HOST,"/adv/v0/start"),"(неизвестный метод)")

@override_settings(NOSALE_SMART_ADS_READY=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True,
    SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class AdsSellerTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        self.user=User.objects.create_user("ads-seller",password="test")
        other=User.objects.create_user("ads-other")
        self.foreign=GuardAccount.objects.create(user=other)
        price=token_for(kind=1)
        self.token=token_for(kind=1,scopes=1<<6)
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",
            token_ciphertext=encrypt_token(price),external_store_identity=wb_identity(price),initial_sync_completed_at=timezone.now())
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="ads",plan="smart",
            starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerWBServiceSecret.objects.update_or_create(pk=1,defaults={"encrypted_secret":encrypt_token("fixture-secret"),"enabled":True})
        self.client.force_login(self.user)
        self.url=reverse("smart_ads")
    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.account.pk,"action":action,**kw})
    def connect(self):
        return self.post("connect",consent="1",token=self.token)
    def snap(self):
        return SmartAdvertisingSnapshot.objects.get(account=self.account)
    def advance(self):
        now=timezone.now()-timedelta(seconds=1)
        WBRateWindow.objects.all().update(next_at=now)
        SmartAdvertisingSnapshot.objects.all().update(next_at=now)
    def test_consent_scope_and_revocation(self):
        self.post("connect",consent="0",token=self.token)
        self.post("connect",consent="1",token=token_for(kind=1,scopes=1<<6,sid="12345678-0000-4000-8000-000000000002"))
        self.assertFalse(SmartAdvertisingSnapshot.objects.exists())
        with self.settings(NOSALE_SMART_ADS_READY=False): self.assertEqual(self.connect().status_code,403)
        self.assertEqual(self.connect().status_code,302)
        self.assertNotIn(self.token,self.snap().encrypted_token)
        self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
        self.assertEqual(self.post("refresh",store_id=self.foreign.pk).status_code,404)
        strict=Client(enforce_csrf_checks=True);strict.force_login(self.user)
        self.assertEqual(strict.post(self.url,{"store_id":self.account.pk,"action":"refresh"}).status_code,403)
        self.grant.plan="standard";self.grant.save(update_fields=["plan"])
        page=self.client.get(self.url,{"store_id":self.account.pk})
        self.assertContains(page,"Отключить и удалить данные")
        self.assertNotContains(page,"Обновить кампании")
        self.assertEqual(self.post("refresh").status_code,403)
        self.post("revoke")
        self.assertFalse(SmartAdvertisingSnapshot.objects.exists())
    def test_catalog_stats_budget_and_cooldown(self):
        self.connect()
        with patch("guard.smart_ads.urlopen") as network:
            network.return_value=Response(200,{"adverts":[campaign()],"next":"cursor.A"})
            self.post("refresh")
            self.assertFalse(self.snap().complete)
            req=network.call_args.args[0]
            self.assertIn(ads.CAT,req.full_url)
            self.assertEqual(req.get_header("X-client-secret"),"fixture-secret")
            self.post("more"); network.assert_called_once()
            self.advance()
            network.return_value=Response(200,{"adverts":[campaign(8)],"next":""})
            self.post("more",cursor="forged")
            self.assertIn("next=cursor.A",network.call_args.args[0].full_url)
            self.assertTrue(self.snap().complete)
            self.assertEqual(len(self.snap().campaigns),2)
            self.advance()
            self.post("stats",campaign=999)
            self.assertEqual(network.call_count,2)
            from zoneinfo import ZoneInfo
            day=(timezone.now().astimezone(ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)).isoformat()
            network.return_value=Response(200,{"rows":[stat(day)]})
            self.post("stats",campaign=7)
            self.assertEqual(self.snap().stats["campaign"],7)
            self.assertIn("advertIds=7",network.call_args.args[0].full_url)
            self.advance()
            network.return_value=Response(200,{"adverts":[{"advertId":7,"currency":"RUB","total":6000}]})
            self.post("budget",campaign=7)
            self.assertEqual(self.snap().budget["total_rub"],"6000.00")
            req=network.call_args.args[0]
            self.assertEqual(req.get_method(),"POST")
            self.assertEqual(json.loads(req.data),{"advertIds":[7]})
            page=self.client.get(self.url,{"store_id":self.account.pk})
            self.assertContains(page,"Fixture campaign")
            self.assertContains(page,"6000")
            self.assertNotContains(page,self.token)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),4)
        self.assertTrue(all(x.signed for x in MarketplaceAPIAttempt.objects.all()))
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
    def test_no_unsigned_and_budget_stop(self):
        self.connect()
        with patch("guard.smart_ads.urlopen") as network:
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=False)
            self.post("refresh")
            self.advance()
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=True)
            OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
            self.post("refresh")
            network.assert_not_called()
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())
    def test_429_cursor_loop_and_revocation_race(self):
        self.connect()
        with patch("guard.smart_ads.urlopen") as network:
            network.side_effect=HTTPError(ads.HOST+ads.CAT,429,"rate",{"X-Ratelimit-Retry":"300"},io.BytesIO(b""))
            self.post("refresh")
            self.assertTrue(all(w.next_at>=timezone.now()+timedelta(seconds=295) for w in WBRateWindow.objects.all()))
            self.assertFalse(self.snap().complete)
            self.advance();network.side_effect=None
            network.return_value=Response(200,{"adverts":[campaign()],"next":"cursor.A"})
            self.post("refresh")
            self.advance()
            network.return_value=Response(200,{"adverts":[campaign(8)],"next":"cursor.A"})
            self.post("more")
            self.assertEqual(len(self.snap().campaigns),1)
            self.assertFalse(self.snap().complete)
            self.advance()
            def revoked(*a,**kw):
                SmartAdvertisingSnapshot.objects.filter(account=self.account).delete()
                return Response(200,{"adverts":[campaign()],"next":""})
            network.side_effect=revoked
            self.post("refresh")
            self.assertFalse(SmartAdvertisingSnapshot.objects.exists())
