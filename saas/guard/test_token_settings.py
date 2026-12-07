"""Unified settings uses existing credential owners; no WB request on adding scoped tokens."""
from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant,OwnerAISettings,OwnerTariffOffer
from .models import GuardAccount, FinanceSnapshot, SmartAdvertisingSnapshot, SmartAnalyticsSnapshot, SmartFulfillmentSnapshot, SmartContentSnapshot
from .crypto import encrypt_token,decrypt_token
from .store_identity import wb_identity
from .test_onboarding_trial import token_for
from .test_smart_card_edits import writer_token as card_writer
from .test_smart_replies import writer_token as reply_writer
from .agent_actions import set_action_consent


@override_settings(SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=True,SAAS_WB_NETWORK_ENABLED=True,
    SAAS_WB_READ_ONLY=False,NOSALE_WB_FINANCE_ENABLED=True,NOSALE_WB_FINANCE_PERIOD_READY=True,
    NOSALE_SMART_ADS_READY=True,NOSALE_SMART_ANALYTICS_READY=True,NOSALE_SMART_FULFILLMENT_READY=True,
    NOSALE_SMART_CONTENT_READY=True,NOSALE_SMART_CARD_EDIT_READY=True,NOSALE_SMART_REPLY_READY=True,
    NOSALE_SMART_ACTION_PROPOSALS_READY=True)
class WBTokenSettingsTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user("credential-manager")
        main=token_for(kind=1)
        self.account=GuardAccount.objects.create(user=self.user,token_ciphertext=encrypt_token(main),
            token_hint="head…ture",external_store_identity=wb_identity(main),
            initial_sync_completed_at=timezone.now())
        self.original=self.account.token_ciphertext
        self.other=GuardAccount.objects.create(user=User.objects.create_user("credential-foreign"))
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="credential-manager",
            plan="smart",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerTariffOffer.objects.filter(slug="smart").update(features=None)
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"ai_enabled":True,
            "gateway_model_id":"synthetic/test","monthly_budget_kopeks":100})
        set_action_consent(user_id=self.user.pk,store_id=self.account.pk,enabled=True)
        self.client.force_login(self.user)

    def post(self,route,action,**kw):
        return self.client.post(reverse(route),{"store_id":self.account.pk,"action":action,
            "settings_tokens":"1",**kw})

    @patch("guard.wb.urlopen")
    def test_independent_category_tokens_and_writer_consent(self,network):
        def ro(bit):return token_for(kind=1,scopes=(1<<bit)|(1<<30))
        credentials=[
            ("finance_audit","connect",{"finance_token":ro(13),"finance_consent":"yes"}),
            ("smart_ads","connect",{"token":token_for(kind=1,scopes=1<<6),"consent":"1"}),
            ("smart_analytics","connect",{"token":ro(2),"consent":"1"}),
            ("smart_fulfillment","connect_supplies",{"token":ro(10),"consent":"1"}),
            ("smart_content","connect_content",{"token":ro(1),"consent":"1"}),
            ("smart_content","connect_feedback",{"token":ro(7),"consent":"1"}),
            ("smart_content","card_edit_connect",{"token":card_writer(),"consent":"1"}),
            ("smart_content","reply_connect",{"token":reply_writer(),"consent":"1"}),
        ]
        for route,action,body in credentials:
            with self.subTest(route=route,action=action):
                response=self.post(route,action,**body)
                self.assertEqual(response.status_code,200)
                self.assertTrue(response.json()["ok"])
                self.assertEqual(response.json()["state"],"saved")
                self.assertNotIn(body.get("token",body.get("finance_token")),response.content.decode())
        self.account.refresh_from_db()
        self.assertEqual(self.account.token_ciphertext,self.original)
        self.assertEqual(FinanceSnapshot.objects.filter(account=self.account).count(),1)
        self.assertEqual(SmartAdvertisingSnapshot.objects.filter(account=self.account).count(),1)
        self.assertEqual(SmartAnalyticsSnapshot.objects.filter(account=self.account).count(),1)
        self.assertEqual(SmartFulfillmentSnapshot.objects.filter(account=self.account,kind="supplies").count(),1)
        self.assertEqual(SmartContentSnapshot.objects.filter(account=self.account).count(),4)
        page=self.client.get(reverse("settings"))
        self.assertContains(page,"Дополнительные токены")
        for _,_,body in credentials:
            self.assertNotContains(page,body.get("token",body.get("finance_token")))
        self.assertContains(page,"Публикация ответов")
        # A foreign key and an incorrect consent cannot replace an existing slot.
        before=SmartAnalyticsSnapshot.objects.get(account=self.account).encrypted_token
        for bad in ({"token":token_for(kind=1,scopes=(1<<2)|(1<<30),sid="12345678-0000-4000-8000-000000000002"),"consent":"1"},
                    {"token":ro(2),"consent":"0"}):
            self.assertEqual(self.post("smart_analytics","connect",**bad).status_code,400)
            self.assertEqual(SmartAnalyticsSnapshot.objects.get(account=self.account).encrypted_token,before)
        self.assertEqual(self.post("smart_analytics","connect",token=ro(2),consent="1",store_id=self.other.pk).status_code,404)
        strict=Client(enforce_csrf_checks=True);strict.force_login(self.user)
        self.assertEqual(strict.post(reverse("smart_analytics"),{"store_id":self.account.pk,"action":"connect","token":ro(2),"consent":"1","settings_tokens":"1"}).status_code,403)
        self.assertEqual(self.post("smart_ads","revoke").json()["state"],"revoked")
        self.assertFalse(SmartAdvertisingSnapshot.objects.filter(account=self.account).exists())
        self.assertEqual(SmartAnalyticsSnapshot.objects.get(account=self.account).encrypted_token,before)
        self.grant.plan="standard";self.grant.save(update_fields=["plan"])
        self.assertEqual(self.post("smart_ads","connect",token=token_for(kind=1,scopes=1<<6),consent="1").status_code,403)
        self.assertEqual(self.post("smart_analytics","revoke").json()["state"],"revoked")
        self.assertTrue(SmartContentSnapshot.objects.filter(account=self.account,kind="content").exists())
        network.assert_not_called()
