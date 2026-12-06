"""Synthetic provider contracts; no live WB calls."""
import base64,io,json
from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch
from urllib.error import URLError,HTTPError
from django.conf import settings
from django.test import TransactionTestCase,override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import OwnerAISettings,WBRateWindow,MarketplaceAPIAttempt,OwnerAPIBudgetPolicy
from . import agent_actions as agent,smart_content as c,smart_replies as replies
from . import test_smart_ads as fixtures
from .models import Product,SmartActionProposal,SmartContentSnapshot as Snapshot,SmartReplyReceipt as Receipt
from .test_finance_period import Response
from .test_onboarding_trial import token_for

def writer_token(sid="12345678-0000-4000-8000-000000000001"):
    claims={"acc":1,"s":1<<7,"sid":sid,"exp":int((timezone.now()+timedelta(days=1)).timestamp())}
    return "header."+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")+".signature"

@override_settings(NOSALE_SMART_CONTENT_READY=True,NOSALE_SMART_REPLY_READY=True,
    NOSALE_SMART_ACTION_PROPOSALS_READY=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,
    SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class ReplyTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        fixtures.AdsSellerTests.setUp(self)
        self.url=reverse("smart_content")
        self.scope={"user_id":self.user.pk,"store_id":self.account.pk}
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"ai_enabled":True,
            "gateway_model_id":"synthetic/test","monthly_budget_kopeks":100})
        agent.set_action_consent(**self.scope,enabled=True)
        self.reader=token_for(kind=1,scopes=(1<<7)|(1<<30))
        self.writer=writer_token()
        Product.objects.create(account=self.account,nm_id=123,active=True)
        self.post("connect_feedback",consent="1",token=self.reader)
        self.row={"id":"customer-message-123","text":"Вопрос о товаре","createdDate":timezone.now().isoformat(),
            "state":"suppliersPortalSynch","answer":None,"isWarned":False,"productDetails":{"nmId":123}}
        self.text="Спасибо за обращение"

    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.account.pk,"action":action,**kw})
    def snap(self): return Snapshot.objects.get(account=self.account,kind="feedback")
    def receipt(self,pid): return Receipt.objects.get(proposal_id=pid)
    def advance(self,pid,*,sent=False):
        now=timezone.now()
        WBRateWindow.objects.all().update(next_at=now-timedelta(seconds=1))
        Receipt.objects.filter(proposal_id=pid).update(**({"sent_at":now-timedelta(seconds=10)} if sent else {"checked_at":now-timedelta(seconds=10)}))
    def draft(self,kind="questions"):
        self.row["state"]="suppliersPortalSynch" if kind=="questions" else "wbRu"
        rows=c.normalize_messages({"error":False,"data":{kind:[self.row]}},kind,123,False)
        report={"nm_id":123,"fetched_at":timezone.now().isoformat(),"rows":rows,"answered":False}
        report["draft"]=c.reply_preview(report,0,self.text)
        Snapshot.objects.filter(pk=self.snap().pk).update(encrypted_reports=c.pack({kind:report}))
    def prepare(self,kind="questions",key=None):
        return replies.prepare(**self.scope,kind=kind,revision=str(self.snap().revision),request_id=key or uuid4())
    def connect(self): replies.connect(**self.scope,token=self.writer,consent=True)
    def preflight(self,pid,row=None):
        with patch("guard.smart_replies.urlopen",return_value=Response(200,{"error":False,"data":row or self.row})) as net:
            state=replies.preflight(**self.scope,pid=pid)
            self.assertEqual(net.call_args.args[0].get_method(),"GET")
            self.assertIn("id=customer-message-123",net.call_args.args[0].full_url)
            return state
    def ready(self,kind="questions"):
        self.connect();self.draft(kind);pid=self.prepare(kind)
        self.assertEqual(self.preflight(pid),"ready");self.advance(pid)
        return pid
    def confirm(self,pid,confirmed=True): return replies.confirm(**self.scope,pid=pid,confirmed=confirmed)
    def verify(self,pid,row):
        self.advance(pid,sent=True)
        with patch("guard.smart_replies.urlopen",return_value=Response(200,{"error":False,"data":row})):
            return replies.verify(**self.scope,pid=pid)

    def test_question_send_once_and_readback(self):
        self.connect();self.draft();key=uuid4()
        pid=self.prepare(key=key)
        self.assertEqual(self.prepare(key=key),pid)
        p=SmartActionProposal.objects.get(pk=pid)
        self.assertNotIn(self.text,p.preview_token)
        self.assertNotIn(self.row["id"],str(p.rows))
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),0)
        self.assertEqual(self.preflight(pid),"ready")
        with patch("guard.smart_replies.urlopen",return_value=Response(200,{"error":False,"data":None})) as net:
            with self.assertRaises(c.ContentError): self.confirm(pid,False)
            with self.assertRaises(c.ContentError): self.confirm(pid)
            self.advance(pid)
            self.assertEqual(self.confirm(pid),"submitted")
            self.assertEqual(self.confirm(pid),"submitted")
            net.assert_called_once()
            req=net.call_args.args[0]
            self.assertEqual(req.get_method(),"PATCH")
            self.assertEqual(json.loads(req.data),{"id":self.row["id"],"answer":{"text":self.text},"state":"wbRu"})
        self.assertEqual(self.receipt(pid).state,"submitted")
        agent.set_action_consent(**self.scope,enabled=False)
        from billing.test_protection_budget import configure_reconciliation_headroom
        configure_reconciliation_headroom("GET",replies.DETAIL["questions"])
        with self.settings(NOSALE_SMART_REPLY_READY=False):
            self.assertEqual(self.verify(pid,{**self.row,"state":"wbRu","answer":{"text":self.text}}),"confirmed")
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="feedbacks-api:"+replies.DETAIL["questions"],budget_exposure_kopecks=10).count(),1)
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(method="PATCH").count(),1)

    def test_feedback_moderation_and_uncertainty(self):
        pid=self.ready("feedbacks")
        with patch("guard.smart_replies.urlopen",return_value=Response(204)) as net:
            self.assertEqual(self.confirm(pid),"submitted")
            req=net.call_args.args[0]
            self.assertEqual(req.get_method(),"POST")
            self.assertEqual(json.loads(req.data),{"id":self.row["id"],"text":self.text})
        row={**self.row,"answer":{"text":self.text,"state":"reviewRequired"}}
        self.assertEqual(self.verify(pid,row),"moderation")
        self.assertEqual(self.verify(pid,{**row,"answer":{"text":self.text,"state":"wbRu"}}),"confirmed")
        self.draft("feedbacks")
        with self.assertRaises(c.ContentError): self.prepare("feedbacks")

    def test_stale_and_cross_store(self):
        self.connect();self.draft();pid=self.prepare()
        self.assertEqual(self.preflight(pid,{**self.row,"answer":{"text":"Уже ответили"},"state":"wbRu"}),"stale")
        with patch("guard.smart_replies.urlopen") as net:
            with self.assertRaises(c.ContentError): self.confirm(pid)
            net.assert_not_called()
        self.assertEqual(self.client.post(self.url,{"store_id":self.foreign.pk,"action":"reply_confirm",
            "proposal_id":str(pid),"confirmed":"1"}).status_code,404)

    def test_unknown_not_retried_and_revocation_retains_fence(self):
        pid=self.ready()
        with patch("guard.smart_replies.urlopen",side_effect=URLError("lost")) as net:
            self.assertEqual(self.confirm(pid),"unknown")
            self.assertEqual(self.confirm(pid),"unknown")
            net.assert_called_once()
        self.post("revoke_feedback")
        self.assertFalse(Snapshot.objects.exists())
        self.assertFalse(SmartActionProposal.objects.filter(pk=pid).exists())
        self.assertEqual(Receipt.objects.get().state,"unknown")
        self.assertIsNone(Receipt.objects.get().proposal_id)

    def test_writer_scope_budget_and_disabled(self):
        with self.assertRaises(c.ContentError): replies.connect(**self.scope,token=self.reader,consent=True)
        with self.assertRaises(c.ContentError): replies.connect(**self.scope,token=writer_token("12345678-0000-4000-8000-000000000002"),consent=True)
        with self.settings(NOSALE_SMART_REPLY_READY=False):
            with self.assertRaises(c.ContentError): self.connect()
        pid=self.ready()
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
        with patch("guard.smart_replies.urlopen") as net:
            self.assertEqual(self.confirm(pid),"not_sent")
            net.assert_not_called()

    def test_write_revoke_and_expired_confirmation(self):
        pid=self.ready()
        self.post("revoke_feedback_write")
        with patch("guard.smart_replies.urlopen") as net:
            with self.assertRaises(c.ContentError): self.confirm(pid)
            net.assert_not_called()
        self.connect()
        with self.assertRaises(c.ContentError): self.confirm(pid)
        self.assertFalse(SmartActionProposal.objects.filter(pk=pid).exists())
        self.assertTrue(Receipt.objects.filter(proposal__isnull=True,state="cancelled").exists())


    def test_seller_controller_and_explicit_confirmation(self):
        self.connect();self.draft()
        self.assertContains(self.client.get(self.url),"Подготовить отправку")
        self.post("reply_prepare",kind="questions",revision=str(self.snap().revision),request_id=str(uuid4()))
        pid=SmartActionProposal.objects.get(action=replies.ACTION).pk
        self.assertContains(self.client.get(self.url),"Проверить в WB")
        with patch("guard.smart_replies.urlopen",return_value=Response(200,{"error":False,"data":self.row})):
            self.post("reply_preflight",proposal_id=str(pid))
        self.assertContains(self.client.get(self.url),"Подтверждаю отправку этого ответа")
        self.advance(pid)
        with patch("guard.smart_replies.urlopen",return_value=Response(200,{"error":False,"data":None})) as net:
            self.post("reply_confirm",proposal_id=str(pid))
            net.assert_not_called()
            self.post("reply_confirm",proposal_id=str(pid),confirmed="1")
            self.post("reply_confirm",proposal_id=str(pid),confirmed="1")
            net.assert_called_once()
        self.assertContains(self.client.get(self.url),"Принято API, требуется проверка")
        self.assertContains(self.client.get(self.url),"Проверить результат")
