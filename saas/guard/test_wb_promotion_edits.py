"""Confirmed ordinary promotion enrollment; all provider operations synthetic."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock,patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase,TransactionTestCase,override_settings
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant,OwnerOperationsSettings,WBWriteJournal
from billing.api_usage import scope_for
from billing.wb_write_journal import begin,accepted,recover
from .models import GuardAccount,Product,PromotionSnapshot,Upload,WBManualPriceEdit
from .store_identity import wb_identity
from .test_onboarding_trial import token_for
from .test_manual_price_edits import facts
from .wb_price_floor import snapshot_price_facts
from .wb_price_edits import PROMO_PATH,operation_body
from .manual_price_edits import process_manual,EditError
from .wb_promotion_edits import prepare_promotion_preview
from .promotion_sync import refresh_one
from .wb import WBApiError,WBLocalRateDeferred


def provider_row(nm,member=False,**changes):
    return dict(id=nm,inAction=member,currencyCode="RUB",
        price=800 if member else 900,discount=20 if member else 10,
        planPrice=800,planDiscount=20,**changes)


@override_settings(SAAS_PIN_AUTH_ENABLED=False,SAAS_ACCESS_ENFORCED=True,SAAS_WB_NETWORK_ENABLED=True,
                   SAAS_WB_READ_ONLY=False,SAAS_WB_SHARED_PRICE_GATE_READY=False)
class PromotionEnrollmentTests(TestCase):
    def setUp(self):
        self.token=token_for(kind=4)
        self.user=User.objects.create_user("promo-enroll-seller",password="test")
        now=timezone.now()
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="synthetic",
            external_store_identity=wb_identity(self.token),initial_sync_completed_at=now,
            default_allowed_discount=25,enabled=False,last_check_at=now-timedelta(minutes=30))
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="promo-enroll",
            plan="standard",starts_at=now-timedelta(days=1),ends_at=now+timedelta(days=1))
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True})
        for nm in (123,456):
            Product.objects.create(account=self.account,nm_id=nm,title=f"Item {nm}",price=1000,
                discounted_price=900,current_discount=10,price_floor_rub=750,wb_price_facts=snapshot_price_facts(facts(nm)))
        self.snap=PromotionSnapshot.objects.create(account=self.account,fetched_at=now,completed_at=now,partial=False,
            promotions=[{"id":7,"type":"regular","name":"Sale","starts_at":(now-timedelta(days=1)).isoformat(),
                "ends_at":(now+timedelta(days=1)).isoformat(),"candidates_checked_at":now.isoformat(),
                "candidates":{"matched":[{"nm_id":nm,"current":"900.00","planned":"800.00","currency":"RUB",
                    "wb_discount":10,"plan_discount":20} for nm in (123,456)]}}])
        self.client.force_login(self.user)
        self.wb=Mock()
        self.wb.get_promotion_participants.side_effect=lambda promotion_id,**kw:{"data":{"nomenclatures":[
            provider_row(nm,kw["in_action"]) for nm in (123,456)]}}
        self.wb.submit_price_changes.return_value=987
        for target in ("guard.manual_price_edits.decrypt_token","guard.views.decrypt_token",
                       "guard.wb_promotion_edits.decrypt_token","guard.promotion_sync.decrypt_token"):
            p=patch(target,return_value=self.token)
            p.start()
            self.addCleanup(p.stop)

    def preview(self,ids=None,**extra):
        return self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,"action":"preview_promotion",
            "promotion_id":7,"promotion_scope":"candidates","nm_id":ids or [123,456],**extra})

    def queue(self,ids=None):
        response=self.preview(ids)
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"Подтвердить вступление")
        signed=response.context["price_edit_token"]
        confirm={"store_id":self.account.pk,"action":"confirm","confirmed":"1","price_edit_token":signed}
        self.assertEqual(self.client.post(reverse("wb_price_edit"),confirm).status_code,302)
        self.assertEqual(self.client.post(reverse("wb_price_edit"),confirm).status_code,302)
        self.assertEqual(WBManualPriceEdit.objects.count(),1)
        return WBManualPriceEdit.objects.get(account=self.account)

    def phase(self):
        self.account.refresh_from_db()
        return process_manual(self.account,self.wb,token=self.token)

    def test_bulk_confirmation_pipeline_and_membership(self):
        page=self.client.get(reverse("dashboard"),{"promotion":7,"scope":"candidates"})
        self.assertContains(page,"Вступить в акцию")
        job=self.queue()
        self.wb.submit_price_changes.assert_not_called()
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"ready")
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"submitted")
        self.wb.submit_price_changes.assert_called_once_with(
            [{"nmID":123,"promotionID":7},{"nmID":456,"promotionID":7}],request_id=job.send_id)
        self.assertEqual(self.phase(),"manual_edit_pending")
        Upload.objects.filter(account=self.account).update(status="success")
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.assertTrue(all(row["participating"] and row["matched"] for row in job.results))
        self.assertTrue(PromotionSnapshot.objects.get(account=self.account).refresh_requested)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=123).current_discount,10)

    def test_changed_terms_missing_and_rule_change_never_write(self):
        job=self.queue()
        row=provider_row(123)
        row["planPrice"]=700
        self.wb.get_promotion_participants.side_effect=None
        self.wb.get_promotion_participants.return_value={"data":{"nomenclatures":[row,provider_row(456)]}}
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.wb.submit_price_changes.assert_not_called()

    def test_revocation_after_preflight(self):
        job=self.queue()
        self.phase()
        self.grant.revoked_at=timezone.now()
        self.grant.save(update_fields=["revoked_at"])
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.wb.submit_price_changes.assert_not_called()

    def test_partial_membership_is_not_confirmed(self):
        job=self.queue()
        self.phase()
        self.phase()
        Upload.objects.filter(account=self.account).update(status="success")
        self.wb.get_promotion_participants.side_effect=None
        self.wb.get_promotion_participants.return_value={"data":{"nomenclatures":[provider_row(123,True)]}}
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"partial")
        self.assertTrue(job.results[0]["participating"])
        self.assertIsNone(job.results[1]["participating"])

    def test_pagination_one_call_per_phase_and_calendar_priority(self):
        job=self.queue()
        self.wb.get_promotion_participants.side_effect=[
            {"data":{"nomenclatures":[provider_row(123)]}},
            {"data":{"nomenclatures":[provider_row(456)]}},
        ]
        with patch("guard.wb_promotion_edits.PAGE",1):
            self.assertEqual(self.phase(),"manual_edit_pending")
            job.refresh_from_db()
            self.assertEqual(job.state,"queued")
            self.assertEqual(job.verification["offset"],1)
            with patch("guard.promotion_sync.WBClient") as read:
                self.assertFalse(refresh_one(self.account))
                read.assert_not_called()
            self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"ready")
        self.assertEqual(self.wb.get_promotion_participants.call_args.kwargs["offset"],1)
        self.wb.submit_price_changes.assert_not_called()

    def test_minimum_and_foreign_campaign_rejected(self):
        self.assertEqual(self.preview([999]).status_code,302)
        self.assertEqual(self.preview(promotion_id=8).status_code,302)
        Product.objects.filter(account=self.account,nm_id=123).update(price_floor_rub=850)
        self.assertEqual(self.preview([123]).status_code,302)
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_calendar_pause_and_unsigned_base_do_not_bypass_quota(self):
        job=self.queue()
        PromotionSnapshot.objects.filter(account=self.account).update(next_refresh_at=timezone.now()+timedelta(minutes=1))
        with self.assertRaises(WBLocalRateDeferred):
            self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"queued")
        self.wb.get_promotion_participants.assert_not_called()
        with patch("guard.wb_promotion_edits.decrypt_token",return_value=token_for(kind=1)),patch("guard.manual_price_edits.decrypt_token",return_value=token_for(kind=1)):
            with self.assertRaises(EditError):
                prepare_promotion_preview(self.account,7,[123])

@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
                   SAAS_PIN_AUTH_ENABLED=False, MARKETPLACE_API_REQUIRE_SCOPE=True)
class PromotionJournalRecoveryTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}

    def test_recover_exact_promotion_task_without_resending(self):
        user=User.objects.create_user("promo-journal",password="test")
        account=GuardAccount.objects.create(user=user,marketplace="wb",external_store_identity="a"*64,
            token_ciphertext="synthetic",initial_sync_completed_at=timezone.now())
        rows=[{"nmID":nm,"promotionID":7,"edit_kind":"promotion","before_price":1000,
               "target_price":1000,"before_discount":10,"target_discount":20,
               "limit":25,"promotion_plan":"800.00","floor":750} for nm in (123,456)]
        job=WBManualPriceEdit.objects.create(pk=uuid4(),account=account,state="sending",send_id=uuid4(),
            rows=rows,rules_version=0,credential_digest="b"*64,expires_at=timezone.now()+timedelta(hours=1))
        entries=[{"nmID":nm,"promotionID":7} for nm in (123,456)]
        hold=begin(scope_for(account),job.send_id,operation_body(PROMO_PATH,entries),path=PROMO_PATH)
        accepted(hold,987)
        self.assertTrue(recover(account))
        job.refresh_from_db()
        self.assertEqual(job.state,"submitted")
        self.assertEqual(job.upload_id,987)
        self.assertFalse(WBWriteJournal.objects.exists())
        self.assertFalse(recover(account))
