"""Smart promotion enrollment through the established provider execution engine."""
from datetime import timedelta
from decimal import Decimal
from uuid import UUID,uuid4
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase,SimpleTestCase,Client,override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import OwnerAISettings
from . import agent_actions as agent
from . import smart_promo_actions as promo
from .manual_price_edits import EditError,confirm_preview,process_manual
from .models import Product,ProductEconomics,GuardAccount,PromotionSnapshot,SmartActionProposal,WBManualPriceEdit,Upload
from . import test_wb_promotion_edits as fixtures
from .wb import WBApiError,WBLocalRateDeferred,WBWriteUncertain


class SmartPromoSchemaTests(SimpleTestCase):
    def test_strict_ids(self):
        self.assertEqual(promo.parse(7,[456,123]),{"promotion_id":7,"nm_ids":[123,456]})
        for campaign,ids in ((True,[1]),(7,[]),(7,[True]),(7,[1,1]),(7,[1.0]),
                             (7,list(range(1,27))),(7,["1"]),(7,[2**63]),(0,[1])):
            with self.assertRaises(EditError):
                promo.parse(campaign,ids)


@override_settings(SAAS_PIN_AUTH_ENABLED=False,SAAS_ACCESS_ENFORCED=True,SAAS_WB_NETWORK_ENABLED=True,
    SAAS_WB_READ_ONLY=False,SAAS_WB_SHARED_PRICE_GATE_READY=False,NOSALE_SMART_ACTION_PROPOSALS_READY=True,
    NOSALE_SMART_PROMO_ECONOMICS_READY=True,NOSALE_SMART_PROMO_ACTION_READY=True,
    STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
              "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class SmartPromoTests(TestCase):
    def setUp(self):
        fixtures.PromotionEnrollmentTests.setUp(self)
        self.grant.plan="smart"
        self.grant.save(update_fields=["plan"])
        OwnerAISettings.objects.update_or_create(pk=1,defaults={"ai_enabled":True,
            "gateway_model_id":"synthetic/test","monthly_budget_kopeks":100})
        self.scope={"user_id":self.user.pk,"store_id":self.account.pk}
        self.schedule=lambda account,now:now
        agent.set_action_consent(**self.scope,enabled=True)
        for product in Product.objects.filter(account=self.account):
            ProductEconomics.objects.create(product=product,cost_rub=400,commission_pct=10,
                logistics_rub=50,returns_rub=20,other_rub=30,target_margin_pct=15)
        campaign=self.snap.promotions[0]
        campaign["candidates"].update(mode="eligible",matched_count=2,possibly_incomplete=False)
        self.snap.save(update_fields=["promotions"])
        self.url=reverse("promo_economics",args=[7])
        self.other=User.objects.create_user("foreign-promo")
        self.foreign=GuardAccount.objects.create(user=self.other)

    def create(self,ids=None,key=None,**overrides):
        return promo.create(**(self.scope|{"request_id":key or uuid4(),"promotion_id":7,
            "ids":[123] if ids is None else ids}|overrides))

    def confirm(self,pid,confirmed=True):
        return promo.confirm(**self.scope,proposal_id=pid,confirmed=confirmed,schedule=self.schedule)

    def phase(self):
        self.account.refresh_from_db()
        return process_manual(self.account,self.wb,token=self.token)

    def approve_job(self):
        pid=UUID(self.create()["id"])
        self.assertEqual(self.confirm(pid)["state"],"queued")
        return WBManualPriceEdit.objects.get(pk=pid)

    def test_selection_preview_no_network_no_queue_and_replay(self):
        with patch("guard.wb.urlopen",side_effect=AssertionError("No direct WB call")),patch(
                "guard.ai_gateway.build_opener",side_effect=AssertionError("No AI call")):
            key=uuid4()
            p=self.create([456,123],key)
            self.assertEqual(p["state"],"proposal")
            self.assertEqual([x["nmID"] for x in p["items"]],[123,456])
            self.assertEqual(p["items"][0]["before_contribution"],"310.00")
            self.assertEqual(p["items"][0]["after_contribution"],"220.00")
            self.assertEqual(p["items"][0]["after_margin"],"27.50")
            self.assertEqual(self.create([123,456],key),p)
            with self.assertRaises(EditError):
                self.create([123],key)
            self.assertFalse(WBManualPriceEdit.objects.exists())
            self.wb.get_promotion_participants.assert_not_called()
            self.wb.submit_price_changes.assert_not_called()
            stored=SmartActionProposal.objects.get(pk=p["id"])
            self.assertNotIn(stored.preview_token,str(p))
            with self.assertRaises(EditError):
                confirm_preview(self.account,stored.preview_token,self.schedule)
            with self.assertRaises(EditError):
                agent.confirm_price_proposal(**self.scope,proposal_id=stored.pk,confirmed=True,schedule=self.schedule)
            with self.assertRaises(EditError):
                self.confirm(stored.pk,False)
            self.assertFalse(WBManualPriceEdit.objects.exists())
            # Removing the proposal cannot turn a signed Smart preview into a manual action.
            signed=stored.preview_token
            stored.delete()
            with self.assertRaises(EditError):
                confirm_preview(self.account,signed,self.schedule)

    def test_existing_execution_and_actual_membership(self):
        job=self.approve_job()
        self.assertEqual(self.confirm(job.pk)["state"],"queued")
        self.assertEqual(WBManualPriceEdit.objects.count(),1)
        self.wb.submit_price_changes.assert_not_called()
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"ready")
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"submitted")
        self.wb.submit_price_changes.assert_called_once_with([{"nmID":123,"promotionID":7}],request_id=job.send_id)
        # Revocation after submission does not prevent truthful readback.
        agent.set_action_consent(**self.scope,enabled=False)
        Upload.objects.filter(account=self.account).update(status="success")
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.assertTrue(job.results[0]["participating"])
        self.assertTrue(job.results[0]["matched"])
        self.assertEqual(Product.objects.get(account=self.account,nm_id=123).current_discount,10)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=123).price_floor_rub,750)

    def test_changed_economics_and_terms_before_confirmation(self):
        for changes in ({"cost_rub":Decimal("401")},{"revision":uuid4()}):
            p=self.create()
            record=ProductEconomics.objects.get(product__account=self.account,product__nm_id=123)
            old={k:getattr(record,k) for k in changes}
            ProductEconomics.objects.filter(pk=record.pk).update(**changes)
            with self.assertRaises(EditError):
                self.confirm(UUID(p["id"]))
            self.assertFalse(WBManualPriceEdit.objects.exists())
            ProductEconomics.objects.filter(pk=record.pk).update(**old)
        p=self.create()
        self.snap.promotions[0]["candidates"]["matched"][0].update(planned="790.00",plan_discount=21)
        self.snap.save(update_fields=["promotions"])
        with self.assertRaises(EditError):
            self.confirm(UUID(p["id"]))
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_cost_change_after_preflight_fails_before_send(self):
        job=self.approve_job()
        self.phase()
        ProductEconomics.objects.filter(product__account=self.account,product__nm_id=123).update(logistics_rub=60)
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.wb.submit_price_changes.assert_not_called()

    def test_missing_proposal_after_queue_fails_closed(self):
        job=self.approve_job()
        SmartActionProposal.objects.filter(pk=job.pk).delete()
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.wb.get_promotion_participants.assert_not_called()
        self.wb.submit_price_changes.assert_not_called()

    def test_readback_partial_and_unknown_terms(self):
        job=self.approve_job()
        self.phase()
        self.phase()
        Upload.objects.filter(account=self.account).update(status="success")
        self.wb.get_promotion_participants.side_effect=None
        self.wb.get_promotion_participants.return_value={"data":{"nomenclatures":[]}}
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"unknown")
        self.assertFalse(job.results[0]["matched"])
        self.wb.submit_price_changes.assert_called_once()

    def test_provider_change_before_send_never_write(self):
        job=self.approve_job()
        self.wb.get_promotion_participants.side_effect=None
        changed=fixtures.provider_row(123)
        changed["planPrice"]=790
        self.wb.get_promotion_participants.return_value={"data":{"nomenclatures":[changed]}}
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.wb.submit_price_changes.assert_not_called()

    def test_429_rechecks_and_revoked_consent(self):
        job=self.approve_job()
        self.phase()
        self.wb.submit_price_changes.side_effect=WBApiError("rate",status=429)
        with self.assertRaises(WBApiError):
            self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"queued")
        self.assertIsNone(job.send_id)
        agent.set_action_consent(**self.scope,enabled=False)
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.wb.submit_price_changes.assert_called_once()

    def test_uncertain_5xx_does_not_resend(self):
        job=self.approve_job()
        self.phase()
        self.wb.submit_price_changes.side_effect=WBWriteUncertain("synthetic uncertain 503",status=503)
        with self.assertRaises(WBWriteUncertain):
            self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"sending")
        self.assertIsNotNone(job.send_id)
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"unknown")
        self.wb.submit_price_changes.assert_called_once()

    def test_default_off_tenant_and_incomplete_cohort(self):
        with self.settings(NOSALE_SMART_PROMO_ACTION_READY=False):
            with self.assertRaises(agent.ActionUnavailable):
                self.create()
        with self.assertRaises(agent.ActionUnavailable):
            self.create(store_id=self.foreign.pk)
        with self.assertRaises(EditError):
            self.create([999])
        for attr,value in (("partial",True),("refresh_requested",True),("last_error","failed")):
            old=getattr(self.snap,attr)
            setattr(self.snap,attr,value)
            self.snap.save(update_fields=[attr])
            with self.assertRaises(EditError):
                self.create()
            setattr(self.snap,attr,old)
            self.snap.save(update_fields=[attr])
        ProductEconomics.objects.filter(product__account=self.account,product__nm_id=123).update(cost_rub=900)
        with self.assertRaises(EditError):
            self.create()
        self.assertFalse(SmartActionProposal.objects.exists())

    def test_approval_expired_downgrade_and_guard_rules(self):
        p=self.create()
        SmartActionProposal.objects.filter(pk=p["id"]).update(expires_at=timezone.now()-timedelta(seconds=1))
        with self.assertRaises(EditError):
            self.confirm(UUID(p["id"]))
        p=self.create()
        self.grant.plan="standard"
        self.grant.save(update_fields=["plan"])
        with self.assertRaises(agent.ActionUnavailable):
            self.confirm(UUID(p["id"]))
        self.grant.plan="smart"
        self.grant.save(update_fields=["plan"])
        p=self.create()
        Product.objects.filter(account=self.account,nm_id=123).update(price_floor_rub=850)
        with self.assertRaises(EditError):
            self.confirm(UUID(p["id"]))
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_ui_explicit_selection_confirm_and_cancel(self):
        args={"store_id":self.account.pk,"page":1}
        page=self.client.get(self.url,{"store_id":self.account.pk})
        self.assertContains(page,"Подготовить предложение")
        self.assertContains(page,'name="candidate" value="123"')
        self.assertNotContains(page,'name="confirmed"')
        key=str(uuid4())
        self.assertEqual(self.client.post(self.url,{**args,"action":"prepare_promo",
            "request_id":key,"candidate":[123]}).status_code,302)
        p=SmartActionProposal.objects.get(account=self.account)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        page=self.client.get(self.url)
        self.assertContains(page,"Подтверждаю вступление")
        self.assertContains(page,"220.00")
        self.assertNotContains(page,p.preview_token)
        self.assertEqual(self.client.post(self.url,{**args,"action":"confirm_promo",
            "proposal_id":p.pk}).status_code,302)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        strict=Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(self.url,{**args,"action":"confirm_promo",
            "proposal_id":p.pk,"confirmed":"1"}).status_code,403)
        self.assertEqual(self.client.post(self.url,{**args,"action":"confirm_promo",
            "proposal_id":p.pk,"confirmed":"1"}).status_code,302)
        job=WBManualPriceEdit.objects.get(pk=p.pk)
        self.assertEqual(job.state,"queued")
        self.assertEqual(self.client.post(self.url,{**args,"action":"cancel_promo",
            "proposal_id":p.pk}).status_code,302)
        job.refresh_from_db()
        self.assertEqual(job.state,"cancelled")
        self.wb.submit_price_changes.assert_not_called()
