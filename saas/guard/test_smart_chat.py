import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import AccessGrant, OwnerAISettings, OwnerMCPAdapter, OwnerMCPSettings
from .agent_actions import PRICE_ACTION, ActionUnavailable, set_action_consent
from .ai_gateway import gateway_choose_tool
from nosale_mcp.client import validated_request
from .manual_price_edits import EditError
from .models import AssistantAIRequest, AssistantMessage, GuardAccount, Product, SmartActionProposal, WBManualPriceEdit
from .smart_chat import FIND, run_chat_turn


@override_settings(NOSALE_SMART_CHAT_READY=True, NOSALE_SMART_ACTION_PROPOSALS_READY=True,
                   SAAS_ACCESS_ENFORCED=True, SAAS_PIN_AUTH_ENABLED=False)
class SmartChatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="chat-seller", password="test")
        self.other = User.objects.create_user(username="chat-foreign")
        self.store = GuardAccount.objects.create(user=self.user, default_allowed_discount=25)
        self.foreign = GuardAccount.objects.create(user=self.other)
        Product.objects.create(account=self.store, nm_id=101, title="Сумка", price=2000, current_discount=5)
        Product.objects.create(account=self.foreign, nm_id=999, title="Чужой товар", price=100)
        self.grant = AccessGrant.objects.create(user=self.user, source="admin", source_ref="smart-chat-test",
            plan="smart", starts_at=timezone.now()-timedelta(days=1), ends_at=timezone.now()+timedelta(days=1))
        OwnerAISettings.objects.update_or_create(pk=1, defaults={
            "ai_enabled": True, "gateway_model_id": "test/model", "monthly_budget_kopeks": 500,
            "smart_reserve_kopeks": 100, "smart_questions_per_day": 5, "ai_platform_cost_cap_confirmed": True})
        OwnerMCPSettings.objects.update_or_create(pk=1, defaults={"enabled": True, "wb_enabled": True,
            "wb_products_enabled": True, "wb_overview_enabled": True,
            "wb_events_enabled": True, "wb_promotions_enabled": True})
        OwnerMCPAdapter.objects.update_or_create(slug="wb", defaults={"enabled": True})
        self.scope = {"user_id": self.user.pk, "store_id": self.store.pk}
        self.url = reverse("smart_chat")
        self.client.force_login(self.user)
        for target in ("guard.smart_chat.is_gateway_configured", "guard.smart_chat.is_verified_tool_model",
                       "guard.manual_price_edits.can_edit"):
            p = patch(target, return_value=True)
            p.start()
            self.addCleanup(p.stop)
        p = patch("guard.manual_price_edits.wb_write_journal.has_hold", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        p = patch("guard.smart_chat.gateway_choose_tool")
        self.model = p.start()
        self.addCleanup(p.stop)

    def choose(self, name=PRICE_ACTION, arguments=None):
        self.model.return_value = ({"name": name, "arguments": arguments or {
            "nm_ids": [101], "price": 2500, "discount": 15}}, "ignore model claims",
            {"input_tokens": 20, "output_tokens": 10})

    def consent(self):
        set_action_consent(**self.scope, enabled=True)

    def turn(self, question="WB 101 цена 2500 скидка 15%", key=None):
        return run_chat_turn(**self.scope, request_id=key or uuid4(), question=question)

    def post(self, action, **data):
        return self.client.post(self.url, {"store_id": self.store.pk, "action": action, **data})

    def test_chat_proposal_never_executes_until_explicit_http_confirmation(self):
        self.choose()
        self.assertEqual(self.post("consent", enabled="1").status_code, 302)
        self.assertEqual(self.post("send", request_id=str(uuid4()), question="WB 101 цена 2500 скидка 15%").status_code, 302)
        self.model.assert_not_called()
        self.assertEqual(self.post("consent", enabled="1", ai_consent="1").status_code, 302)
        key = uuid4()
        self.assertEqual(self.post("send", request_id=str(key), question="WB 101 цена 2500 скидка 15%").status_code, 302)
        proposal = SmartActionProposal.objects.get(account=self.store)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        self.model.assert_called_once()
        self.assertEqual(self.turn(key=key), "success")
        self.model.assert_called_once()
        self.assertEqual(AssistantAIRequest.objects.filter(source="chat").count(), 1)
        self.assertEqual(AssistantMessage.objects.filter(account=self.store).count(), 1)
        page = self.client.get(self.url)
        self.assertContains(page, "2500")
        self.assertContains(page, "Подтвердить")
        self.assertNotContains(page, proposal.preview_token)
        self.assertNotContains(page, "ignore model claims")
        self.assertEqual(self.post("confirm", proposal_id=str(proposal.pk), confirmed="0").status_code, 302)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        self.assertEqual(self.post("confirm", proposal_id=str(proposal.pk), confirmed="1").status_code, 302)
        self.assertEqual(WBManualPriceEdit.objects.get(pk=proposal.pk).state, "queued")
        self.assertEqual(self.post("confirm", proposal_id=str(proposal.pk), confirmed="1").status_code, 302)
        self.assertEqual(WBManualPriceEdit.objects.count(), 1)
        self.assertEqual(Product.objects.get(account=self.store, nm_id=101).price, 2000)

    def test_csrf_and_foreign_store_and_standard(self):
        secure = Client(enforce_csrf_checks=True)
        secure.force_login(self.user)
        self.assertEqual(secure.post(self.url, {"store_id": self.store.pk, "action": "consent", "enabled": "1"}).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"store_id": self.foreign.pk, "action": "send"}).status_code, 404)
        self.assertEqual(self.client.get(self.url, {"store_id": self.foreign.pk}).status_code, 404)
        self.grant.plan = "standard"
        self.grant.save(update_fields=["plan"])
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.model.assert_not_called()

    def test_search_is_deterministic_and_does_not_read_other_store(self):
        self.consent()
        self.choose(FIND, {"query": "Сумка"})
        self.assertEqual(self.turn("Найди сумку"), "success")
        answer = AssistantMessage.objects.get(account=self.store).answer
        self.assertIn("101", answer)
        self.assertIn("2000", answer)
        self.assertNotIn("999", answer)
        call = self.model.call_args.kwargs
        self.assertNotIn("Чужой товар", str(call))
        self.assertNotIn("store_id", str(call))
        self.assertNotIn("confirm_price_proposal", str(call))

    @patch("guard.smart_chat.call_owned_tool")
    def test_read_only_mcp_uses_authenticated_scope(self, read):
        self.consent()
        self.choose("wb_overview", {})
        # choose() defaults empty args to price, set explicit zero arguments.
        self.model.return_value = ({"name":"wb_overview","arguments":{}}, None, {})
        read.return_value = {"metrics": {"active_products": 1, "over_limit": 0, "price_changes_24h": 0}}
        self.assertEqual(self.turn("Покажи состояние магазина"), "success")
        self.assertEqual(read.call_args.args, (self.user, self.store, "wb_overview", {}))
        self.assertIn("Товаров: 1", AssistantMessage.objects.get(account=self.store).answer)
        self.assertFalse(SmartActionProposal.objects.exists())

    @override_settings(NOSALE_SMART_ANALYTICS_READY=True,
        NOSALE_AI_GATEWAY_URL="https://platform.svdev.pro/v1/chat/completions",
        NOSALE_AI_SERVICE_TOKEN="synthetic-gateway-only")
    @patch("guard.smart_chat.call_owned_tool")
    def test_all_enabled_commands_through_real_gateway_wire(self, read):
        """Actual chat, definitions, serialization and response parser;
        only external HTTP/MCP transport is simulated.
        """
        self.consent()
        OwnerMCPSettings.objects.filter(pk=1).update(wb_analytics_enabled=True)
        OwnerAISettings.objects.filter(pk=1).update(monthly_budget_kopeks=1000,smart_questions_per_day=8)
        self.model.side_effect=gateway_choose_tool
        expected={"wb_overview","wb_events","wb_promotions","wb_analytics",FIND,PRICE_ACTION}
        cases=[
            ("wb_overview",{},"Покажи состояние магазина","Товаров: 1"),
            ("wb_events",{"limit":1},"Последние события","Последние события"),
            ("wb_promotions",{"limit":1},"Покажи акции","Сохранённые акции"),
            ("wb_analytics",{"limit":1},"Покажи воронку","Сохранённая воронка"),
            (FIND,{"query":"Сумка"},"Найди сумку","101"),
            (PRICE_ACTION,{"nm_ids":[101],"price":2500,"discount":15},
                "WB 101 цена 2500 скидка 15%","Ничего не отправлено в WB"),
        ]
        def read_fixture(user,store,name,arguments):
            self.assertEqual((user,store),(self.user,self.store))
            validated_request(name,arguments)
            return {"metrics":{"active_products":1},"events":[],"items":[]}
        read.side_effect=read_fixture
        class Response:
            status=200
            def __init__(self,name,args):
                self.body=json.dumps({"choices":[{"message":{"content":"untrusted success claim",
                    "tool_calls":[{"id":"fixture_call","type":"function",
                        "function":{"name":name,"arguments":json.dumps(args)}}]}}],
                    "usage":{"prompt_tokens":50,"completion_tokens":12}}).encode()
            def __enter__(self): return self
            def __exit__(self,*_): return False
            def read(self,limit): return self.body[:limit]
        with patch("guard.ai_gateway.build_opener") as opener:
            for name,args,question,answer in cases:
                with self.subTest(tool=name):
                    opener.return_value.open.return_value=Response(name,args)
                    key=uuid4()
                    self.assertEqual(self.turn(question,key=key),"success")
                    request=opener.return_value.open.call_args.args[0]
                    payload=json.loads(request.data)
                    self.assertEqual({t["function"]["name"] for t in payload["tools"]},expected)
                    self.assertFalse(payload["parallel_tool_calls"])
                    self.assertNotIn("Чужой товар",str(payload))
                    self.assertNotIn("store_id",str(payload))
                    receipt=AssistantAIRequest.objects.get(account=self.store,request_id=key,source="chat")
                    self.assertEqual((receipt.status,receipt.input_tokens,receipt.output_tokens),("success",50,12))
                    message=AssistantMessage.objects.get(ai_request=receipt)
                    self.assertIn(answer,message.answer)
                    self.assertNotIn("untrusted success claim",message.answer)
                    self.assertNotIn("Чужой товар",message.answer)
                    self.assertFalse(WBManualPriceEdit.objects.exists())
        self.assertEqual(opener.return_value.open.call_count,6)
        self.assertEqual(read.call_count,4)
        self.assertEqual(SmartActionProposal.objects.filter(account=self.store).count(),1)
        self.assertEqual(Product.objects.get(account=self.store,nm_id=101).price,2000)

    def test_rejects_fabricated_targets_and_no_budget_or_secret_calls(self):
        self.consent()
        self.choose()
        with self.assertRaises(EditError):
            self.turn("Установи цену 2500 скидка 15")
        self.assertFalse(SmartActionProposal.objects.exists())
        self.model.reset_mock()
        with self.assertRaises(EditError):
            self.turn("token: abcdefghijklmnop")
        self.model.assert_not_called()
        OwnerAISettings.objects.filter(pk=1).update(monthly_budget_kopeks=100)
        with self.assertRaises(ActionUnavailable):
            self.turn()
        self.model.assert_not_called()

    def test_revoke_during_model_call(self):
        self.consent()
        def revoke(**kwargs):
            set_action_consent(**self.scope, enabled=False)
            return ({"name": PRICE_ACTION, "arguments": {"nm_ids": [101], "price": 2500}}, None, {})
        self.model.side_effect = revoke
        with self.assertRaises(ActionUnavailable):
            self.turn()
        self.assertFalse(SmartActionProposal.objects.exists())
        self.assertFalse(AssistantMessage.objects.exists())
        self.assertEqual(AssistantAIRequest.objects.get(source="chat").status, "failed")

    @override_settings(NOSALE_SMART_CHAT_READY=False)
    def test_default_off(self):
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.model.assert_not_called()
