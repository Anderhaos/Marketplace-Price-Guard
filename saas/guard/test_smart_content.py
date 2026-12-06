from datetime import timedelta
import io,json
from unittest.mock import patch
from urllib.error import HTTPError
from django.conf import settings
from django.test import SimpleTestCase,TransactionTestCase,override_settings,Client
from django.urls import reverse
from django.utils import timezone
from billing.models import WBRateWindow,MarketplaceAPIAttempt,OwnerWBServiceSecret,OwnerAPIBudgetPolicy
from . import smart_content as c
from . import test_smart_ads as fixtures
from .models import Product,SmartContentSnapshot as Snapshot
from .test_finance_period import Response
from .test_onboarding_trial import token_for

def card(nm=123):
    return {"nmID":nm,"subjectID":5,"title":"Товар","description":"Описание",
            "updatedAt":timezone.now().isoformat(),
            "characteristics":[{"id":7,"name":"Материал","value":["хлопок"]}]}

def question(nm=123,key="question-a",**changes):
    return {"id":key,"text":"Вопрос о товаре","createdDate":timezone.now().isoformat(),
            "state":"suppliersPortalSynch","answer":None,"productDetails":{"nmId":nm},
            "userName":"PRIVATE BUYER","photoLinks":["https://example.test"],**changes}

def response(action,rows):
    return {"error":False,"data":{action:rows}}

class ContentContractTests(SimpleTestCase):
    def test_exact_card_and_seller_facts(self):
        row=c.normalize_card([card(999),card()],123)
        report={"card":row,"fetched_at":timezone.now().isoformat()}
        with self.assertRaises(c.ContentError): c.normalize_card([card(999)],123)
        with self.assertRaises(c.ContentError): c.card_preview(report,"description","Новое","")
        with self.assertRaises(c.ContentError): c.card_preview(report,"char:999","Новое","Факт")
        self.assertEqual(c.card_preview(report,"description","Новое","Факт")["before"],"Описание")
        self.assertEqual(c.card_preview(report,"char:7","лён","Проверено")["after"],"лён")
        report["fetched_at"]=(timezone.now()-timedelta(hours=1)).isoformat()
        with self.assertRaises(c.ContentError): c.card_preview(report,"description","Новое","Факт")

    def test_minimize_and_moderation(self):
        rows=c.normalize_messages(response("questions",[question()]),"questions",123,False)
        self.assertNotIn("PRIVATE BUYER",str(rows))
        self.assertNotIn("example.test",str(rows))
        report={"rows":rows,"answered":False,"fetched_at":timezone.now().isoformat()}
        self.assertEqual(c.reply_preview(report,0,"Спасибо")["state"],"local_draft")
        for item in (question(state="unknown"),question(answer={"text":"Ответ","state":"moderation"}),question(isWarned=True)):
            report["rows"]=c.normalize_messages(response("questions",[item]),"questions",123,False)
            with self.assertRaises(c.ContentError): c.reply_preview(report,0,"Спасибо")
        for items in ([question(999)],[question(),question()]):
            with self.assertRaises(c.ContentError): c.normalize_messages(response("questions",items),"questions",123,False)

@override_settings(NOSALE_SMART_CONTENT_READY=True,SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True,
    SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class ContentSellerTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}
    def setUp(self):
        fixtures.AdsSellerTests.setUp(self)
        self.url=reverse("smart_content")
        self.content_token=token_for(kind=1,scopes=(1<<1)|(1<<30))
        self.feedback_token=token_for(kind=1,scopes=(1<<7)|(1<<30))
        Product.objects.create(account=self.account,nm_id=123,active=True)

    def post(self,action,**kw):
        return self.client.post(self.url,{"store_id":self.account.pk,"action":action,**kw})

    def snap(self,kind): return Snapshot.objects.get(account=self.account,kind=kind)
    def advance(self):
        now=timezone.now()-timedelta(seconds=1)
        Snapshot.objects.all().update(next_at=now)
        WBRateWindow.objects.all().update(next_at=now)

    def test_card_reuses_transport_and_local_preview(self):
        self.post("connect_content",consent="1",token=self.feedback_token)
        self.assertFalse(Snapshot.objects.exists())
        self.post("connect_content",consent="1",token=self.content_token)
        payload={"cards":[card()],"cursor":{"total":1}}
        with patch("guard.wb.urlopen",return_value=Response(200,payload)) as net:
            self.post("card",nm_id=999)
            net.assert_not_called()
            self.post("card",nm_id=123)
            req=net.call_args.args[0]
            self.assertEqual(req.full_url,"https://content-api.wildberries.ru/content/v2/get/cards/list")
            self.assertEqual(json.loads(req.data)["settings"]["filter"],{"textSearch":"123","withPhoto":-1})
            self.assertEqual(req.get_header("X-client-secret"),"fixture-secret")
            snap=self.snap("content")
            rev=str(snap.revision)
            self.post("preview_card",revision=rev,field="description",value="Новое описание",facts="Проверено продавцом")
            snap=self.snap("content")
            self.assertEqual(c.unpack(snap)["card"]["draft"]["before"],"Описание")
            self.assertNotIn("Новое описание",snap.encrypted_reports)
            self.assertContains(self.client.get(self.url),"Новое описание")
            self.post("preview_card",revision=rev,field="description",value="Подмена",facts="Факт")
            self.assertEqual(c.unpack(self.snap("content"))["card"]["draft"]["after"],"Новое описание")
            self.post("publish_card",revision=str(snap.revision))
            net.assert_called_once()
            self.assertEqual(Product.objects.get(account=self.account,nm_id=123).title,"")
        self.assertEqual(MarketplaceAPIAttempt.objects.count(),1)

    def test_questions_cache_scope_error_and_draft(self):
        self.post("connect_feedback",consent="0",token=self.feedback_token)
        self.assertFalse(Snapshot.objects.exists())
        self.post("connect_feedback",consent="1",token=self.feedback_token)
        self.assertEqual(self.client.get(self.url,{"store_id":self.foreign.pk}).status_code,404)
        strict=Client(enforce_csrf_checks=True);strict.force_login(self.user)
        self.assertEqual(strict.post(self.url,{"store_id":self.account.pk,"action":"questions"}).status_code,403)
        with patch("guard.smart_content.urlopen",return_value=Response(200,response("questions",[question()]))) as net:
            self.post("questions",nm_id=123)
            self.assertIn("nmId=123",net.call_args.args[0].full_url)
            self.assertIn("isAnswered=false",net.call_args.args[0].full_url)
            snap=self.snap("feedback")
            self.assertNotIn("Вопрос о товаре",snap.encrypted_reports)
            self.assertContains(self.client.get(self.url),"Вопрос о товаре")
            self.assertNotContains(self.client.get(self.url),"PRIVATE BUYER")
            self.post("preview_questions",revision=str(snap.revision),index=0,value="Спасибо за вопрос")
            self.assertContains(self.client.get(self.url),"Спасибо за вопрос")
            self.advance();self.post("questions",nm_id=123)
            net.assert_called_once()
            self.advance()
            saved=c.unpack(self.snap("feedback"))
            saved["questions"]["fetched_at"]=(timezone.now()-timedelta(hours=1)).isoformat()
            Snapshot.objects.filter(pk=snap.pk).update(encrypted_reports=c.pack(saved))
            self.post("preview_questions",revision=str(self.snap("feedback").revision),index=0,value="Устарело")
            self.assertEqual(c.unpack(self.snap("feedback"))["questions"]["draft"]["text"],"Спасибо за вопрос")
            net.side_effect=HTTPError(c.HOST+c.PATHS["questions"],429,"quota",{},io.BytesIO(b""))
            self.post("questions",nm_id=123)
            self.assertIn("лимит",self.snap("feedback").last_error)
            self.assertNotContains(self.client.get(self.url),"Подготовить ответ")
        self.post("revoke_feedback")
        self.assertFalse(Snapshot.objects.exists())

    def test_pagination_moderation_and_revocation_race(self):
        self.post("connect_feedback",consent="1",token=self.feedback_token)
        rows=[question(key="q-"+str(i)) for i in range(c.TAKE)]
        with patch("guard.smart_content.urlopen",return_value=Response(200,response("questions",rows))) as net:
            self.post("questions",nm_id=123)
            self.advance()
            snap=self.snap("feedback")
            net.return_value=Response(200,response("questions",[question(key="new",answer={"text":"Модерация","state":"moderation"})]))
            self.post("next_questions",revision=str(snap.revision),nm_id=999,offset=999)
            self.assertIn("skip=20",net.call_args.args[0].full_url)
            self.assertIn("nmId=123",net.call_args.args[0].full_url)
            snap=self.snap("feedback")
            self.post("preview_questions",revision=str(snap.revision),index=0,value="Не отправлять")
            self.assertNotIn("draft",c.unpack(self.snap("feedback"))["questions"])
            self.advance()
            def revoke(req,**kw):
                Snapshot.objects.all().delete()
                return Response(200,response("questions",[]))
            net.side_effect=revoke
            self.post("questions",nm_id=123)
            self.assertFalse(Snapshot.objects.exists())

    def test_unsigned_budget_and_standard(self):
        self.post("connect_feedback",consent="1",token=self.feedback_token)
        OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=False)
        with patch("guard.smart_content.urlopen") as net:
            self.post("questions",nm_id=123)
            net.assert_not_called()
            self.advance()
            OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=True)
            OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"emergency_stop":True})
            self.post("feedbacks",nm_id=123)
            net.assert_not_called()
        self.grant.plan="standard";self.grant.save(update_fields=["plan"])
        self.assertEqual(self.post("questions",nm_id=123).status_code,403)
        self.assertContains(self.client.get(self.url),"Отключить отзывы и вопросы")
        self.post("revoke_feedback")
        self.assertFalse(Snapshot.objects.exists())
