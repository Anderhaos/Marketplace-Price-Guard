"""Seller-facing ordinary WB price editor and worker; no actual provider calls."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.conf import settings

from billing.models import AccessGrant, OwnerOperationsSettings, WBWriteJournal
from billing.api_usage import scope_for
from billing.wb_write_journal import begin, accepted, recover
from .models import GuardAccount, Product, Upload, WBManualPriceEdit
from .manual_price_edits import prepare_preview, confirm_preview, cancel_edit, process_manual, EditError
from .store_identity import wb_identity
from .test_onboarding_trial import token_for
from .wb import WBApiError, WBLocalRateDeferred, WBWriteUncertain
from .monitor import check_account, run_due_checks


def facts(nm, price=1000, discount=10, *, editable=False):
    return {"nmID":nm,"currencyIsoCode4217":"RUB","editableSizePrice":editable,
            "discount":discount,"sizes":[{"price":price,"discountedPrice":str(Decimal(price)*(100-discount)/100)}]}


@override_settings(SAAS_PIN_AUTH_ENABLED=False, SAAS_ACCESS_ENFORCED=True,
                   SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
                   SAAS_WB_SHARED_PRICE_GATE_READY=False)
class ManualPriceEditTests(TestCase):
    def setUp(self):
        self.token = token_for(kind=1)
        self.user = User.objects.create_user("manual-edit-seller",password="test")
        self.account = GuardAccount.objects.create(user=self.user,marketplace="wb",
            token_ciphertext="synthetic",external_store_identity=wb_identity(self.token),
            initial_sync_completed_at=timezone.now(),last_check_at=timezone.now()-timedelta(minutes=30),
            default_allowed_discount=25,enabled=False)
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="manual-price",
            starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True})
        self.product=Product.objects.create(account=self.account,nm_id=123,title="One",price=1000,
            discounted_price=900,current_discount=10)
        Product.objects.create(account=self.account,nm_id=456,title="Two",price=1000,
            discounted_price=900,current_discount=10)
        self.client.force_login(self.user)
        self.mock=Mock()
        self.mock.submit_price_changes.return_value=987
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm) for nm in ids]
        for target in ("guard.manual_price_edits.decrypt_token","guard.views.decrypt_token","guard.monitor.decrypt_token"):
            p=patch(target,return_value=self.token)
            p.start()
            self.addCleanup(p.stop)

    def preview(self, ids=None, **extra):
        return self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,
            "action":"preview","nm_id":ids or [123],"price":"1500","discount":"15",**extra})

    def confirm(self, token, **extra):
        return self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,
            "action":"confirm","confirmed":"1","price_edit_token":token,**extra})

    def queue(self, ids=None):
        response=self.preview(ids)
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"Проверка изменений")
        signed=response.context["price_edit_token"]
        self.assertEqual(self.confirm(signed).status_code,302)
        return WBManualPriceEdit.objects.get(account=self.account,state="queued"),signed

    def phase(self):
        self.account.refresh_from_db()
        return process_manual(self.account,self.mock,token=self.token)

    def test_single_and_bulk_preview_confirmation_do_not_write_and_replay_is_idempotent(self):
        page=self.client.get(reverse("dashboard"))
        self.assertContains(page,"wb-bulk-price-form")
        self.assertContains(page,"Цена и скидка")
        job,signed=self.queue([123,456])
        self.assertEqual(job.state,"queued")
        self.assertEqual(len(job.rows),2)
        self.assertEqual(job.rows[0]["before_price"],1000)
        self.assertEqual(job.rows[0]["target_price"],1500)
        self.confirm(signed)
        self.assertEqual(WBManualPriceEdit.objects.count(),1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price,1000)
        self.mock.submit_price_changes.assert_not_called()
        self.assertContains(self.client.get(reverse("dashboard")),"Ожидает проверки актуальных цен WB.")

    def test_other_store_tampered_confirmation_and_rule_limit_denied(self):
        other=User.objects.create_user("other-price-edit",password="test")
        foreign=GuardAccount.objects.create(user=other,marketplace="wb")
        self.assertEqual(self.preview(store_id=foreign.pk).status_code,404)
        self.assertEqual(self.preview([999]).status_code,302)
        self.assertEqual(self.preview(discount="26").status_code,302)
        signed=self.preview().context["price_edit_token"]
        self.confirm(signed+"x")
        self.confirm(signed,confirmed="0")
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_floor_blocks_low_target_and_changed_floor_invalidates_preview(self):
        self.product.price_floor_rub=900
        self.product.save(update_fields=["price_floor_rub"])
        self.assertEqual(self.preview(price="1000",discount="15").status_code,302)
        signed=self.preview(price="1500",discount="15").context["price_edit_token"]
        self.product.price_floor_rub=1300
        self.product.save(update_fields=["price_floor_rub"])
        self.confirm(signed)
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_floor_change_after_preflight_never_sends_obsolete_intent(self):
        job,_=self.queue()
        self.assertEqual(self.phase(),"manual_edit_pending")
        self.product.price_floor_rub=1400
        self.product.save(update_fields=["price_floor_rub"])
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.mock.submit_price_changes.assert_not_called()

    def test_expired_access_or_read_only_blocks_queue(self):
        signed=self.preview().context["price_edit_token"]
        with override_settings(SAAS_WB_READ_ONLY=True):
            self.confirm(signed)
            self.assertFalse(WBManualPriceEdit.objects.exists())
        self.grant.revoked_at=timezone.now()
        self.grant.save(update_fields=["revoked_at"])
        self.confirm(signed)
        self.assertFalse(WBManualPriceEdit.objects.exists())

    def test_cancel_before_send_and_changed_rule_prevent_write(self):
        job,_=self.queue()
        cancel_edit(self.account,job.pk)
        self.assertIsNone(self.phase())
        job,_=self.queue()
        self.product.allowed_discount_override=12
        self.product.save(update_fields=["allowed_discount_override"])
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.mock.submit_price_changes.assert_not_called()

    def test_stale_price_or_size_specific_price_rejected_before_send(self):
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123,price=1200)]
        job,_=self.queue()
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123,editable=True)]
        job,_=self.queue()
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.mock.submit_price_changes.assert_not_called()

    def test_pipeline_does_not_change_local_price_until_confirmed_readback(self):
        job,_=self.queue([123,456])
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"ready")
        self.mock.submit_price_changes.assert_not_called()
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"submitted")
        self.mock.submit_price_changes.assert_called_once_with(
            [{"nmID":123,"price":1500,"discount":15},{"nmID":456,"price":1500,"discount":15}],request_id=job.send_id)
        upload=Upload.objects.get(account=self.account)
        self.assertTrue(upload.manual_price_edit)
        self.assertEqual(upload.corrected_count,0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price,1000)
        self.assertEqual(self.phase(),"manual_edit_pending")
        self.mock.get_upload_state.return_value=3
        with patch("guard.monitor.WBClient",return_value=self.mock):
            self.assertEqual(check_account(self.account),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.state,"submitted")
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123,1500,15),facts(456,1500,15)]
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.assertEqual(self.product.price,1500)
        self.assertEqual(self.product.discounted_price,1275)
        self.assertEqual(self.product.current_discount,15)
        self.assertEqual(sum(r["matched"] for r in job.results),2)
        self.assertEqual(self.mock.submit_price_changes.call_count,1)

    def test_partial_readback_never_optimistically_changes_unconfirmed_item(self):
        job,_=self.queue([123,456])
        self.phase()
        self.phase()
        Upload.objects.filter(account=self.account).update(status="partial")
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123,1500,15),facts(456)]
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"partial")
        self.assertEqual(Product.objects.get(account=self.account,nm_id=456).price,1000)
        self.assertEqual(self.mock.submit_price_changes.call_count,1)

    def test_local_rate_deferral_requires_fresh_preflight_and_no_duplicate_send(self):
        job,_=self.queue()
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123)]
        self.phase()
        self.mock.submit_price_changes.side_effect=WBLocalRateDeferred(30)
        with self.assertRaises(WBLocalRateDeferred):
            self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"queued")
        self.assertIsNone(job.send_id)
        self.assertIsNone(job.observed_at)

    def test_worker_handles_manual_job_even_when_auto_guard_disabled(self):
        job,_=self.queue()
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123)]
        GuardAccount.objects.filter(pk=self.account.pk).update(next_check_at=timezone.now(),check_requested=False)
        with patch("guard.monitor.WBClient",return_value=self.mock):
            self.assertEqual(run_due_checks(),1)
        job.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(job.state,"ready")
        self.assertFalse(self.account.enabled)
        self.assertTrue(self.account.check_requested)
        self.mock.submit_price_changes.assert_not_called()


@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
                   SAAS_PIN_AUTH_ENABLED=False, MARKETPLACE_API_REQUIRE_SCOPE=True)
class ManualJournalRecoveryTests(TransactionTestCase):
    databases={"default",settings.MARKETPLACE_API_USAGE_ALIAS}

    def test_recover_known_upload_for_manual_batch_without_replaying(self):
        user=User.objects.create_user("manual-journal",password="test")
        account=GuardAccount.objects.create(user=user,marketplace="wb",external_store_identity="a"*64,
            token_ciphertext="synthetic",initial_sync_completed_at=timezone.now())
        send_id=uuid4()
        job=WBManualPriceEdit.objects.create(pk=uuid4(),account=account,state="sending",send_id=send_id,
            rows=[{"nmID":123,"before_price":1000,"before_discount":10,"limit":25,
                   "target_price":1500,"target_discount":10,"price":1500}],
            rules_version=0,credential_digest="b"*64,expires_at=timezone.now()+timedelta(hours=1))
        journal=begin(scope_for(account),send_id,{"data":[{"nmID":123,"price":1500}]})
        accepted(journal,987)
        self.assertTrue(recover(account))
        job.refresh_from_db()
        self.assertEqual(job.state,"submitted")
        self.assertEqual(job.upload_id,987)
        upload=Upload.objects.get(account=account,upload_id=987)
        self.assertTrue(upload.manual_price_edit)
        self.assertEqual(upload.change_details[0]["price_after"],1500)
        self.assertFalse(WBWriteJournal.objects.exists())
        self.assertFalse(recover(account))
