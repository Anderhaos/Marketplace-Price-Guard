"""Synthetic API contracts, complete preservation and durable no-retry fence."""
import base64,copy,json
from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch
from urllib.error import URLError
from django.conf import settings
from django.test import SimpleTestCase,TransactionTestCase,override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import OwnerAISettings,WBRateWindow,MarketplaceAPIAttempt,OwnerAPIBudgetPolicy
from . import agent_actions as agent,smart_content as c,smart_card_edits as edits
from . import test_smart_ads as fixtures
from .models import Product,SmartActionProposal,SmartContentSnapshot as Snapshot,SmartCardEditReceipt as Receipt
from .test_finance_period import Response
from .test_onboarding_trial import token_for

def sample(stamp=None):
    return {"nmID":123,"subjectID":7,"imtID":10,"nmUUID":"fixture-card","vendorCode":"SKU-001",
        "kizMarked":True,"needKiz":True,"brand":"Бренд","title":"Товар","description":"Описание",
        "gtin":"00001234567890","updatedAt":stamp or timezone.now().isoformat(),
        "dimensions":{"length":20,"width":10,"height":3,"weightBrutto":0.4,"isValid":True},
        "wholesale":{"enabled":False,"quantum":0},"photos":[],"video":"","tags":[],
        "characteristics":[{"id":11,"name":"Материал","value":["хлопок"]},{"id":12,"name":"Вес","value":2.5}],
        "sizes":[{"chrtID":101,"techSize":"S","wbSize":"42","skus":["00001234567890"]},
                 {"chrtID":102,"techSize":"M","wbSize":"44","skus":["00001234567891"]}],
        "documents":{"items":[{"id":"019f3c09-8c1f-7063-aee4-c45969fb2dc5","type":1,"number":"CERT",
            "productNumber":"PN","tradeName":"Товар","applicant":"ООО Тест","startDate":"2025-01-01T00:00:00Z",
            "endDate":"2027-01-01T00:00:00Z","isEndless":False,"verdict":{"verified":True},"createdAt":"2025-01-01T00:00:00Z"}],
            "excludeDocuments":False,"overallVerdict":{"status":1}}}

def schema():
    return {"error":False,"data":[{"charcID":11,"subjectID":7,"required":True,"existNamedField":False,
        "charcType":1,"maxCount":2,"unitName":"","isVariable":False},
        {"charcID":12,"subjectID":7,"required":False,"existNamedField":False,
        "charcType":4,"maxCount":0,"unitName":"г","isVariable":True}]}

def writer_token(sid="12345678-0000-4000-8000-000000000001"):
    claims={"acc":1,"s":1<<1,"sid":sid,"exp":int((timezone.now()+timedelta(days=1)).timestamp())}
    return "header."+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")+".signature"

class ContractTests(SimpleTestCase):
    def test_exact_projection_and_preservation(self):
        card=sample();rules=edits.normalize_schema(schema(),7)
        draft={"nm":123,"subject":7,"version":card["updatedAt"],"field":"description","before":"Описание","after":"Новое описание"}
        plan=edits.build_plan(card,rules,draft)
        before,after=plan["before"],plan["after"]
        self.assertEqual(after,{**before,"description":"Новое описание"})
        self.assertEqual(after["sizes"],card["sizes"])
        self.assertEqual(after["gtin"],card["gtin"])
        self.assertEqual(after["characteristics"],[{"id":11,"value":["хлопок"]},{"id":12,"value":2.5}])
        self.assertEqual(after["documents"]["items"][0]["id"],card["documents"]["items"][0]["id"])
        self.assertFalse(after["documents"]["excludeDocuments"])
        self.assertNotIn("verdict",after["documents"]["items"][0])
        self.assertNotIn("overallVerdict",after["documents"])
        self.assertNotIn("isValid",after["dimensions"])
        self.assertNotIn("subjectID",after)

    def test_fail_closed_missing_obsolete_or_unknown_fields(self):
        rules=edits.normalize_schema(schema(),7)
        variants=[]
        for key in ("sizes","kizMarked","characteristics","dimensions"):
            card=sample();card.pop(key);variants.append(card)
        card=sample();card["unknownWriteField"]=True;variants.append(card)
        card=sample();card["sizes"][1]["skus"]=card["sizes"][0]["skus"];variants.append(card)
        card=sample();card["characteristics"][0]["id"]=999;variants.append(card)
        card=sample();card["characteristics"][0]["value"]=["a","b","c"];variants.append(card)
        card=sample();card["kizMarked"]=False;variants.append(card)
        card=sample();card["wholesale"]["enabled"]=True;variants.append(card)
        card=sample();card["documents"]["items"][0]["newField"]=1;variants.append(card)
        card=sample();card["characteristics"]=card["characteristics"][1:];variants.append(card)
        for card in variants:
            with self.assertRaises(c.ContentError): edits.project(card,rules)
        raw=schema();raw["data"][0]["existNamedField"]=True
        with self.assertRaises(c.ContentError): edits.project(sample(),edits.normalize_schema(raw,7))

    def test_error_page_not_proof_of_attribution_or_absence(self):
        now=timezone.now()
        row={"updatedAt":now.isoformat(),"vendorCodes":["SKU-001"],"errors":{"SKU-001":["err"]}}
        raw={"error":False,"data":{"items":[row],"cursor":{"next":True}}}
        self.assertEqual(edits.related_error_count(raw,"SKU-001",now-timedelta(seconds=1)),1)
        self.assertEqual(edits.related_error_count(raw,"SKU-001",now+timedelta(seconds=1)),0)
        self.assertEqual(edits.related_error_count(raw,"different",now-timedelta(seconds=1)),0)

@override_settings(NOSALE_SMART_CONTENT_READY=True,NOSALE_SMART_CARD_EDIT_READY=True,
    NOSALE_SMART_ACTION_PROPOSALS_READY=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,
    SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class CardSellerTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        fixtures.AdsSellerTests.setUp(self)
        self.url=reverse("smart_content")
        self.scope={"user_id":self.user.pk,"store_id":self.account.pk}
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"ai_enabled":True,
            "gateway_model_id":"synthetic/test","monthly_budget_kopeks":100})
        agent.set_action_consent(**self.scope,enabled=True)
        self.reader=token_for(kind=1,scopes=(1<<1)|(1<<30));self.writer=writer_token()
        Product.objects.create(account=self.account,nm_id=123,active=True)
        self.post("connect_content",consent="1",token=self.reader)
        self.row=sample()
        report={"nm_id":123,"fetched_at":timezone.now().isoformat(),"card":c.normalize_card([self.row],123)}
        report["draft"]=c.card_preview(report,"description","Новое описание","Сведения продавца")
        Snapshot.objects.filter(account=self.account,kind="content").update(encrypted_reports=c.pack({"card":report}))

    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.account.pk,"action":action,**kw})
    def snap(self): return Snapshot.objects.get(account=self.account,kind="content")
    def receipt(self,pid): return Receipt.objects.get(proposal_id=pid)
    def connect(self): edits.connect(**self.scope,token=self.writer,consent=True)
    def prepare(self,key=None): return edits.prepare(**self.scope,revision=str(self.snap().revision),request_id=key or uuid4())
    def advance(self,pid,*,sent=False):
        now=timezone.now()
        WBRateWindow.objects.all().update(next_at=now-timedelta(seconds=1))
        Receipt.objects.filter(proposal_id=pid).update(**({"sent_at":now-timedelta(seconds=20)} if sent else {"checked_at":now-timedelta(seconds=20)}))
    def card_response(self,row=None):
        return Response(200,{"cards":[row or self.row],"cursor":{"total":1}})
    def preflight(self,pid):
        with patch("guard.wb.urlopen",return_value=self.card_response()) as net,patch("guard.smart_card_edits.urlopen",return_value=Response(200,schema())) as net2:
            state=edits.preflight(**self.scope,pid=pid)
            self.assertEqual(json.loads(net.call_args.args[0].data)["settings"]["filter"]["textSearch"],"123")
            self.assertEqual(net2.call_args.args[0].full_url,edits.HOST+edits.SCHEMA+"7")
            return state
    def ready(self):
        self.connect();pid=self.prepare();self.assertEqual(self.preflight(pid),"ready");self.advance(pid);return pid
    def confirm(self,pid,confirmed=True): return edits.confirm(**self.scope,pid=pid,confirmed=confirmed)
    def send(self,pid,response=None):
        with patch("guard.wb.urlopen",return_value=self.card_response()),patch("guard.smart_card_edits.urlopen",
            side_effect=[Response(200,schema()),response or Response(200,{"error":False,"data":None,"errorText":"","additionalErrors":{}})]) as net:
            state=self.confirm(pid)
            self.assertEqual(net.call_count,2)
            req=net.call_args.args[0];self.assertEqual(req.full_url,edits.HOST+edits.UPDATE)
            self.assertEqual(req.get_method(),"POST")
            self.assertEqual(json.loads(req.data),[edits._plan(self.receipt(pid))["after"]])
            return state

    def test_single_send_full_readback_and_revision(self):
        self.connect();key=uuid4();pid=self.prepare(key);self.assertEqual(self.prepare(key),pid)
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),0)
        self.assertEqual(self.preflight(pid),"ready")
        self.assertNotIn("CERT",self.receipt(pid).encrypted_plan)
        with patch("guard.smart_card_edits.urlopen") as net:
            with self.assertRaises(c.ContentError): self.confirm(pid,False)
            net.assert_not_called()
        self.advance(pid);self.assertEqual(self.send(pid),"submitted")
        with patch("guard.smart_card_edits.urlopen") as net:
            self.assertEqual(self.confirm(pid),"submitted");net.assert_not_called()
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="content-api:"+edits.UPDATE).count(),1)
        row=copy.deepcopy(self.row);row["description"]="Новое описание";row["updatedAt"]=(timezone.now()+timedelta(seconds=1)).isoformat()
        self.advance(pid,sent=True);agent.set_action_consent(**self.scope,enabled=False)
        from billing.test_protection_budget import configure_reconciliation_headroom
        configure_reconciliation_headroom("POST","/content/v2/get/cards/list")
        with self.settings(NOSALE_SMART_CARD_EDIT_READY=False),patch("guard.wb.urlopen",return_value=self.card_response(row)),patch("guard.smart_card_edits.urlopen") as net:
            self.assertEqual(edits.verify(**self.scope,pid=pid),"confirmed")
            net.assert_not_called()
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="content-api:/content/v2/get/cards/list",budget_exposure_kopecks=10).count(),1)
        self.assertEqual(c.unpack(self.snap()),{})

    def test_changed_card_or_schema_never_sends(self):
        pid=self.ready()
        changed=copy.deepcopy(self.row);changed["sizes"][0]["skus"].append("other")
        with patch("guard.wb.urlopen",return_value=self.card_response(changed)),patch("guard.smart_card_edits.urlopen",return_value=Response(200,schema())) as net:
            self.assertEqual(self.confirm(pid),"stale")
            self.assertEqual(net.call_count,1)
        self.assertEqual(MarketplaceAPIAttempt.objects.filter(endpoint="content-api:"+edits.UPDATE).count(),0)

    def test_unknown_readback_and_related_error_hold(self):
        pid=self.ready()
        with patch("guard.wb.urlopen",return_value=self.card_response()),patch("guard.smart_card_edits.urlopen",
            side_effect=[Response(200,schema()),URLError("lost")]) as net:
            self.assertEqual(self.confirm(pid),"unknown")
            self.assertEqual(self.confirm(pid),"unknown")
            self.assertEqual(net.call_count,2)
        self.advance(pid,sent=True)
        raw={"error":False,"data":{"items":[{"updatedAt":timezone.now().isoformat(),
            "vendorCodes":["SKU-001"],"errors":{"SKU-001":["possible failure"]}}],"cursor":{"next":True}}}
        with patch("guard.wb.urlopen",return_value=self.card_response()),patch("guard.smart_card_edits.urlopen",return_value=Response(200,raw)):
            self.assertEqual(edits.verify(**self.scope,pid=pid),"unknown")
        self.assertEqual(self.receipt(pid).error_count,1)
        self.post("revoke_content")
        self.assertFalse(Snapshot.objects.exists())
        self.assertFalse(SmartActionProposal.objects.filter(pk=pid).exists())
        self.assertEqual(Receipt.objects.get().state,"unknown")
        self.assertEqual(Receipt.objects.get().encrypted_plan,"")

    def test_revocation_and_scope_fail_closed(self):
        with self.assertRaises(c.ContentError): edits.connect(**self.scope,token=self.reader,consent=True)
        with self.assertRaises(c.ContentError): edits.connect(**self.scope,token=writer_token("12345678-0000-4000-8000-000000000002"),consent=True)
        pid=self.ready();self.post("revoke_content_write")
        self.assertFalse(SmartActionProposal.objects.filter(pk=pid).exists())
        self.assertTrue(Receipt.objects.filter(proposal__isnull=True,state="cancelled",encrypted_plan="").exists())
        with patch("guard.wb.urlopen") as net,patch("guard.smart_card_edits.urlopen") as net2:
            with self.assertRaises(c.ContentError): self.confirm(pid)
            net.assert_not_called();net2.assert_not_called()
        self.assertEqual(self.client.post(self.url,{"store_id":self.foreign.pk,"action":"card_edit_confirm",
            "proposal_id":str(pid),"confirmed":"1"}).status_code,404)

    def test_controller_confirmation_and_budget(self):
        self.connect()
        self.assertContains(self.client.get(self.url),"Подготовить изменение WB")
        self.post("card_edit_prepare",revision=str(self.snap().revision),request_id=str(uuid4()))
        pid=SmartActionProposal.objects.get(action=edits.ACTION).pk
        self.assertContains(self.client.get(self.url),"Проверить карточку")
        self.assertEqual(self.preflight(pid),"ready");self.advance(pid)
        self.assertContains(self.client.get(self.url),"Подтверждаю изменение")
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
        with patch("guard.wb.urlopen") as net,patch("guard.smart_card_edits.urlopen") as net2:
            self.post("card_edit_confirm",proposal_id=str(pid),confirmed="1")
            net.assert_not_called();net2.assert_not_called()
        self.assertEqual(self.receipt(pid).state,"ready")
