"""Synthetic advertising pause: real proposal, receipt, rate and budget DBs."""
from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch
from urllib.error import HTTPError,URLError
import io
from django.conf import settings
from django.test import TransactionTestCase,override_settings,Client
from django.utils import timezone
from billing.models import OwnerAISettings,WBRateWindow,MarketplaceAPIAttempt,OwnerAPIBudgetPolicy
from . import test_smart_ads as fixtures
from . import smart_ad_pause as pause,smart_ads as ads,agent_actions as agent
from .models import SmartActionProposal,SmartAdPauseReceipt as Receipt,SmartAdvertisingSnapshot
from .test_finance_period import Response

@override_settings(NOSALE_SMART_ADS_READY=True,NOSALE_SMART_ADS_PAUSE_READY=True,
    NOSALE_SMART_ACTION_PROPOSALS_READY=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,
    SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class PauseTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        fixtures.AdsSellerTests.setUp(self)
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"ai_enabled":True,
            "gateway_model_id":"synthetic/test","monthly_budget_kopeks":100})
        self.scope={"user_id":self.user.pk,"store_id":self.account.pk}
        agent.set_action_consent(**self.scope,enabled=True)
        self.client.post(self.url,{"store_id":self.account.pk,"action":"connect","consent":"1","token":self.token})
        rows,_=ads.normalize_catalog({"adverts":[fixtures.campaign()],"next":""})
        SmartAdvertisingSnapshot.objects.filter(account=self.account).update(campaigns=rows,complete=True,fetched_at=timezone.now())

    def prepare(self,key=None,**kw):
        return pause.prepare(**(self.scope|{"campaign":7,"request_id":key or uuid4()}|kw))
    def preflight(self,pid):
        with patch("guard.smart_ads.urlopen",return_value=Response(200,{"adverts":[fixtures.campaign()],"next":""})) as net:
            self.assertEqual(pause.preflight(**self.scope,pid=pid),"ready")
            self.assertIn("advertIds=7",net.call_args.args[0].full_url)
    def advance(self,pid,*,sent=False):
        now=timezone.now()
        WBRateWindow.objects.all().update(next_at=now-timedelta(seconds=1))
        Receipt.objects.filter(proposal_id=pid).update(**({"sent_at":now-timedelta(minutes=3)} if sent else {"checked_at":now-timedelta(seconds=80)}))
    def confirm(self,pid,value=True):
        return pause.confirm(**self.scope,pid=pid,confirmed=value)
    def receipt(self,pid): return Receipt.objects.get(proposal_id=pid)
    def ready(self):
        pid=self.prepare(); self.preflight(pid); self.advance(pid); return pid

    def test_explicit_approval_single_send_actual_readback(self):
        key=uuid4()
        pid=self.prepare(key)
        self.assertEqual(self.prepare(key),pid)
        with self.assertRaises(ads.AdsError): self.prepare()
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),0)
        p=SmartActionProposal.objects.get(pk=pid)
        self.assertEqual(p.rows,[{"id":7,"status":9,"payment":"cpm","currency":"RUB","nm_ids":[123]}])
        self.assertNotIn("Fixture campaign",str(p.rows))
        self.assertNotIn("650.00",str(p.rows))
        self.preflight(pid)
        with patch("guard.smart_ad_pause.urlopen") as network:
            with self.assertRaises(ads.AdsError): self.confirm(pid,False)
            with self.assertRaises(ads.AdsError): self.confirm(pid)
            network.assert_not_called()
            self.advance(pid)
            network.return_value=Response(200,None)
            self.assertEqual(self.confirm(pid),"submitted")
            self.assertEqual(self.confirm(pid),"submitted")
            network.assert_called_once()
            req=network.call_args.args[0]
            self.assertEqual(req.full_url,ads.HOST+"/adv/v0/pause?id=7")
            self.assertEqual(req.get_method(),"GET")
            self.assertEqual(req.get_header("X-client-secret"),"fixture-secret")
            self.assertIsNotNone(SmartActionProposal.objects.get(pk=pid).approved_at)
        self.assertEqual(self.receipt(pid).state,"submitted")
        self.advance(pid,sent=True)
        agent.set_action_consent(**self.scope,enabled=False)
        row=fixtures.campaign();row["status"]=11
        from billing.test_protection_budget import configure_reconciliation_headroom
        configure_reconciliation_headroom("GET",ads.CAT)
        with self.settings(NOSALE_SMART_ADS_PAUSE_READY=False),patch(
                "guard.smart_ads.urlopen",return_value=Response(200,{"adverts":[row],"next":""})):
            self.assertEqual(pause.verify(**self.scope,pid=pid),"confirmed")
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="advert-api:"+ads.CAT,budget_exposure_kopecks=10).count(),1)
        self.assertEqual(SmartAdvertisingSnapshot.objects.get(account=self.account).campaigns[0]["status"],11)
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="advert-api:/adv/v0/pause").count(),1)

    def test_uncertain_send_no_retry_and_status_mismatch(self):
        pid=self.ready()
        with patch("guard.smart_ad_pause.urlopen",side_effect=URLError("lost")) as network:
            self.assertEqual(self.confirm(pid),"unknown")
            self.assertEqual(self.confirm(pid),"unknown")
            with self.assertRaises(ads.AdsError): self.prepare()
            network.assert_called_once()
        self.advance(pid,sent=True)
        with patch("guard.smart_ads.urlopen",return_value=Response(200,{"adverts":[fixtures.campaign()],"next":""})):
            self.assertEqual(pause.verify(**self.scope,pid=pid),"unknown")
        with self.assertRaises(ads.AdsError): pause.cancel(**self.scope,pid=pid)
        with self.assertRaises(ads.AdsError): self.prepare()
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="advert-api:/adv/v0/pause").count(),1)

    def test_429_and_budget_denial_never_repeat(self):
        pid=self.ready()
        with patch("guard.smart_ad_pause.urlopen",side_effect=HTTPError(ads.HOST+pause.PATH,429,"rate",
                {"X-Ratelimit-Retry":"300"},io.BytesIO(b""))) as network:
            self.assertEqual(self.confirm(pid),"rejected")
            with self.assertRaises(ads.AdsError): self.confirm(pid)
            network.assert_called_once()
        self.assertTrue(all(w.next_at>=timezone.now()+timedelta(seconds=295) for w in WBRateWindow.objects.all()))
        attempt=MarketplaceAPIAttempt.objects.get(endpoint="advert-api:/adv/v0/pause")
        self.assertEqual(attempt.status,429)
        self.assertEqual(attempt.outcome,"http_error")
        self.advance(pid)
        other=self.ready()
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
        with patch("guard.smart_ad_pause.urlopen") as network:
            self.assertEqual(self.confirm(other),"not_sent")
            network.assert_not_called()
        self.assertFalse(WBRateWindow.objects.filter(pending_request__isnull=False).exists())

    def test_changed_campaign_and_revocation(self):
        pid=self.prepare()
        row=fixtures.campaign(); row["status"]=11
        with patch("guard.smart_ads.urlopen",return_value=Response(200,{"adverts":[row],"next":""})):
            self.assertEqual(pause.preflight(**self.scope,pid=pid),"stale")
        self.advance(pid)
        pid=self.ready()
        self.client.post(self.url,{"store_id":self.account.pk,"action":"revoke"})
        self.assertEqual(self.receipt(pid).state,"cancelled")
        with patch("guard.smart_ad_pause.urlopen") as network:
            with self.assertRaises(ads.AdsError): self.confirm(pid)
            network.assert_not_called()
        self.assertFalse(SmartAdvertisingSnapshot.objects.exists())

    def test_gate_scope_cancellation_and_readonly(self):
        with self.settings(NOSALE_SMART_ADS_PAUSE_READY=False):
            with self.assertRaises(ads.AdsError): self.prepare()
        with self.settings(SAAS_WB_READ_ONLY=True):
            with self.assertRaises(ads.AdsError): self.prepare()
        with self.assertRaises(agent.ActionUnavailable): self.prepare(store_id=self.foreign.pk)
        pid=self.ready()
        agent.set_action_consent(**self.scope,enabled=False)
        with patch("guard.smart_ad_pause.urlopen") as network:
            with self.assertRaises(agent.ActionUnavailable): self.confirm(pid)
            network.assert_not_called()
        pause.cancel(**self.scope,pid=pid)
        self.assertEqual(self.receipt(pid).state,"cancelled")

    def test_pre_send_rechecks_consent_and_no_orphan_resend(self):
        pid=self.ready()
        original=pause._send
        def revoked(*args,**kwargs):
            agent.set_action_consent(**self.scope,enabled=False)
            return original(*args,**kwargs)
        with patch("guard.smart_ad_pause._send",side_effect=revoked),patch("guard.smart_ad_pause.urlopen") as network:
            self.assertEqual(self.confirm(pid),"not_sent")
            network.assert_not_called()
        agent.set_action_consent(**self.scope,enabled=True)
        self.advance(pid)
        pid=self.ready()
        with patch("guard.smart_ad_pause.urlopen",side_effect=URLError("lost")):
            self.assertEqual(self.confirm(pid),"unknown")
        SmartActionProposal.objects.filter(pk=pid).delete()
        self.assertTrue(Receipt.objects.filter(proposal__isnull=True,state="unknown",identity=self.account.external_store_identity).exists())
        with self.assertRaises(ads.AdsError): self.prepare()

    def test_http_confirmation_and_csrf(self):
        pid=self.prepare()
        args={"store_id":self.account.pk,"proposal_id":pid}
        page=self.client.get(self.url,{"store_id":self.account.pk})
        self.assertContains(page,"Проверить WB")
        strict=Client(enforce_csrf_checks=True);strict.force_login(self.user)
        self.assertEqual(strict.post(self.url,{**args,"action":"pause_confirm","confirmed":"1"}).status_code,403)
        self.preflight(pid);self.advance(pid)
        with patch("guard.smart_ad_pause.urlopen") as network:
            self.assertEqual(self.client.post(self.url,{**args,"action":"pause_confirm"}).status_code,302)
            network.assert_not_called()
            self.client.post(self.url,{**args,"action":"pause_cancel"})
        self.assertEqual(self.receipt(pid).state,"cancelled")
