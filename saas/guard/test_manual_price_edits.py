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
from .manual_price_edits import prepare_preview, prepare_special_preview, confirm_preview, cancel_edit, process_manual, resolve_conflict, EditError
from .wb_price_floor import snapshot_price_facts
from .wb_price_edits import SIZE_PATH, CLUB_PATH
import json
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

    def test_v10_settings_limit_preserves_store_and_local_write_gate(self):
        with override_settings(SAAS_WB_READ_ONLY=True):
            settings_page=self.client.get(reverse("settings"))
            self.assertContains(settings_page,'id="v10-settings-limit"')
            payload={"action":"save_limit","return_to":"settings","default_allowed_discount":"18"}
            denied=self.client.post(reverse("dashboard"),{**payload,"store_id":str(self.account.pk+999)})
            self.assertRedirects(denied,reverse("settings")+"?section=settings",fetch_redirect_response=False)
            self.account.refresh_from_db()
            self.assertEqual(self.account.default_allowed_discount,25)
            saved=self.client.post(reverse("dashboard"),{**payload,"store_id":str(self.account.pk)})
            self.assertRedirects(saved,reverse("settings")+"?section=settings",fetch_redirect_response=False)
            self.account.refresh_from_db()
            self.assertEqual(self.account.default_allowed_discount,18)
            self.mock.submit_price_changes.assert_not_called()

    def test_v10_global_discount_uses_all_active_owned_products_and_signed_preview(self):
        Product.objects.create(account=self.account,nm_id=789,title="Inactive",
            price=1000,discounted_price=900,current_discount=10,active=False)
        foreign_user=User.objects.create_user("global-discount-foreign")
        foreign=GuardAccount.objects.create(user=foreign_user,marketplace="wb")
        Product.objects.create(account=foreign,nm_id=999,title="Foreign",
            price=1000,discounted_price=900,current_discount=10)
        self.assertContains(self.client.get(reverse("dashboard")),"v10-global-discount")
        response=self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,
            "action":"preview_all","discount":"15","dashboard_filter":"over_limit","dashboard_query":"One"})
        self.assertEqual(response.status_code,200)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        self.assertEqual(self.confirm(response.context["price_edit_token"]).status_code,302)
        job=WBManualPriceEdit.objects.get(account=self.account,state="queued")
        self.assertEqual({row["nmID"] for row in job.rows},{123,456})
        self.assertTrue(all(row["target_discount"]==15 for row in job.rows))
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_discount,10)
        self.mock.submit_price_changes.assert_not_called()

    def test_v10_global_discount_rejects_unsafe_requests_without_partial_job(self):
        endpoint=reverse("wb_price_edit")
        data={"store_id":self.account.pk,"action":"preview_all","discount":"15"}
        for invalid in ({"nm_id":123},{"price":"1500"},{"discount":""},{"discount":"26"}):
            self.assertEqual(self.client.post(endpoint,{**data,**invalid}).status_code,302)
        self.product.price_floor_rub=900
        self.product.save(update_fields=["price_floor_rub"])
        self.assertEqual(self.client.post(endpoint,data).status_code,302)
        with override_settings(SAAS_WB_READ_ONLY=True):
            self.assertEqual(self.client.post(endpoint,data).status_code,302)
            self.assertNotContains(self.client.get(reverse("dashboard")),"v10-global-discount")
        self.assertFalse(WBManualPriceEdit.objects.exists())
        self.mock.submit_price_changes.assert_not_called()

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

    def test_divergent_price_is_conflict_size_specific_still_rejected(self):
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123,price=1200)]
        job,_=self.queue()
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        self.assertEqual(job.conflicts["items"][0]["key"],"123_price")
        self.product.refresh_from_db()
        self.assertEqual(self.product.price,1200)
        cancel_edit(self.account,job.pk)
        self.mock.get_products_by_ids.side_effect=None
        self.mock.get_products_by_ids.return_value=[facts(123,editable=True)]
        job,_=self.queue()
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")
        self.mock.submit_price_changes.assert_not_called()

    def test_conflict_requires_all_choices_and_detects_repeated_change(self):
        job,_=self.queue([123,456])
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm,1200,12) for nm in ids]
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        self.assertEqual(len(job.conflicts["items"]),4)
        version=job.conflicts["version"]
        self.assertIsNone(self.phase())
        self.mock.submit_price_changes.assert_not_called()
        def choose(choices, version=version):
            return self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,"action":"resolve",
                "job_id":str(job.pk),"version":version,"choices":json.dumps(choices)})
        choose({"123_price":"nosale"})
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        choices={"123_price":"nosale","123_discount":"wb","456_price":"wb","456_discount":"wb"}
        choose(choices,"stale")
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        choose(choices)
        job.refresh_from_db()
        self.assertEqual(job.state,"queued")
        self.assertEqual(len(job.rows),1)
        self.assertEqual(job.rows[0]["before_price"],1200)
        self.assertEqual(job.rows[0]["target_discount"],12)
        self.assertNotIn("discount",job.rows[0])
        choose(choices)
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm,1300,12) for nm in ids]
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        self.assertNotEqual(job.conflicts["version"],version)
        self.mock.submit_price_changes.assert_not_called()
        choose({"123_price":"nosale"},job.conflicts["version"])
        self.assertEqual(self.phase(),"manual_edit_pending")
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.mock.submit_price_changes.assert_called_once_with([{"nmID":123,"price":1500}],request_id=job.send_id)

    def test_independent_provider_discount_merges_without_overwrite(self):
        response=self.preview(discount="")
        self.confirm(response.context["price_edit_token"])
        job=WBManualPriceEdit.objects.get()
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm,1000,18) for nm in ids]
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.assertEqual(job.rows[0]["target_discount"],18)
        self.assertNotIn("discount",job.rows[0])
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_discount,18)
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.mock.submit_price_changes.assert_called_once_with([{"nmID":123,"price":1500}],request_id=job.send_id)

    def test_convergence_and_all_wb_choice_do_not_write(self):
        job,_=self.queue()
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm,1500,15) for nm in ids]
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm,1600,20) for nm in ids]
        response=self.preview(price="1800",discount="25")
        self.confirm(response.context["price_edit_token"])
        job=WBManualPriceEdit.objects.get(state="queued")
        self.phase()
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        resolve_conflict(self.account,job.pk,job.conflicts["version"],
            {item["key"]:"wb" for item in job.conflicts["items"]},lambda a,now:now)
        job.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.mock.submit_price_changes.assert_not_called()

    def test_conflict_owner_scope_revocation_and_background_guard(self):
        job,_=self.queue()
        self.mock.get_products_by_ids.side_effect=lambda ids:[facts(nm,1200,12) for nm in ids]
        self.phase()
        job.refresh_from_db()
        status=reverse("wb_price_edit_status")
        self.assertEqual(self.client.get(status,{"store_id":self.account.pk,"job_id":str(job.pk)}).json()["state"],"conflict")
        other=User.objects.create_user("other-conflict",password="test")
        self.client.force_login(other)
        self.assertEqual(self.client.get(status,{"store_id":self.account.pk,"job_id":str(job.pk)}).status_code,404)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("dashboard")),"wb-conflicts")
        GuardAccount.objects.filter(pk=self.account.pk).update(check_requested=False,next_check_at=timezone.now())
        with patch("guard.monitor.WBClient",return_value=self.mock):
            self.assertEqual(run_due_checks(),0)
        self.grant.revoked_at=timezone.now()
        self.grant.save(update_fields=["revoked_at"])
        with self.assertRaises(EditError):
            resolve_conflict(self.account,job.pk,job.conflicts["version"],
                {item["key"]:"wb" for item in job.conflicts["items"]},lambda a,now:now)
        self.mock.submit_price_changes.assert_not_called()

    def test_sync_queues_existing_monitor_without_direct_write(self):
        future=timezone.now()+timedelta(minutes=30)
        GuardAccount.objects.filter(pk=self.account.pk).update(next_check_at=future)
        response=self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,"action":"sync"})
        self.assertEqual(response.status_code,302)
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_requested)
        self.assertGreaterEqual(self.account.next_check_at,future)
        self.mock.submit_price_changes.assert_not_called()

    def special_queue(self,kind,value,size_id=None):
        data={"store_id":self.account.pk,"action":"preview_special","nm_id":123,"edit_kind":kind}
        if kind=="size":
            data.update(price=value,size_id=size_id)
        else:
            data.update(discount=value)
        response=self.client.post(reverse("wb_price_edit"),data)
        self.assertEqual(response.status_code,200)
        self.confirm(response.context["price_edit_token"])
        return WBManualPriceEdit.objects.get(state="queued")

    def set_special_facts(self,editable=False):
        item=facts(123,editable=editable)
        item["clubDiscount"]=5
        item["sizes"][0].update(sizeID=11,techSizeName="M",clubDiscountedPrice=855)
        if editable:
            item["sizes"].append({"sizeID":12,"techSizeName":"L","price":1200,
                "discountedPrice":1080,"clubDiscountedPrice":1026})
        self.product.wb_price_facts=snapshot_price_facts(item)
        self.product.save(update_fields=["wb_price_facts"])
        return item

    def test_club_discount_uses_separate_payload_and_conflict_choice(self):
        item=self.set_special_facts()
        self.assertContains(self.client.get(reverse("dashboard")),"wb-club-123")
        job=self.special_queue("club",15)
        self.mock.get_products_by_ids.side_effect=None
        item["clubDiscount"]=10
        self.mock.get_products_by_ids.return_value=[item]
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.assertEqual(job.state,"conflict")
        self.assertEqual(job.conflicts["items"][0]["key"],"123_clubDiscount")
        self.mock.submit_price_changes.assert_not_called()
        resolve_conflict(self.account,job.pk,job.conflicts["version"],{"123_clubDiscount":"nosale"},lambda a,n:n)
        self.assertEqual(self.phase(),"manual_edit_pending")
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.mock.submit_price_changes.assert_called_once_with([{"nmID":123,"clubDiscount":15}],request_id=job.send_id)
        self.product.refresh_from_db()
        self.assertEqual(self.product.wb_price_facts["club_discount"],10)
        Upload.objects.filter(account=self.account).update(status="success")
        item["clubDiscount"]=15
        item["sizes"][0]["clubDiscountedPrice"]=765
        self.assertEqual(self.phase(),"manual_edit_done")
        job.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.assertEqual(self.product.price,1000)
        self.assertEqual(self.product.wb_price_facts["club_discount"],15)
        self.assertEqual(job.results[0]["club_discount"],15)

    def test_size_price_uses_exact_size_and_does_not_replace_first_price(self):
        item=self.set_special_facts(editable=True)
        self.assertContains(self.client.get(reverse("dashboard")),"wb-size-123")
        job=self.special_queue("size",1500,12)
        raw=[dict(size,nmID=123,currencyIsoCode4217="RUB",editableSizePrice=True,
                  discount=10,clubDiscount=5) for size in item["sizes"]]
        self.mock.get_size_prices.return_value=raw
        self.assertEqual(self.phase(),"manual_edit_pending")
        self.assertEqual(self.phase(),"manual_edit_pending")
        job.refresh_from_db()
        self.mock.submit_price_changes.assert_called_once_with([{"nmID":123,"sizeID":12,"price":1500}],request_id=job.send_id)
        self.mock.get_products_by_ids.assert_not_called()
        Upload.objects.filter(account=self.account).update(status="success")
        raw[1].update(price=1500,discountedPrice=1350,clubDiscountedPrice="1282.50")
        self.phase()
        job.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(job.state,"confirmed")
        self.assertEqual(self.product.price,1000)
        self.assertEqual(self.product.wb_price_facts["sizes"][1]["price"],"1500.00")
        self.assertEqual(job.results[0]["size_id"],12)

    def test_special_invalid_value_missing_size_and_floor_block(self):
        self.set_special_facts(editable=True)
        for args in [("club",2,None),("club",32,None),("size",1000,999)]:
            with self.assertRaises(ValueError):
                prepare_special_preview(self.account,123,*args)
        self.product.price_floor_rub=1000
        self.product.save(update_fields=["price_floor_rub"])
        with self.assertRaises(ValueError):
            prepare_special_preview(self.account,123,"size",1000,12)
        self.mock.submit_price_changes.assert_not_called()

    def test_size_missing_at_preflight_does_not_write(self):
        item=self.set_special_facts(editable=True)
        job=self.special_queue("size",1500,12)
        self.mock.get_size_prices.return_value=[dict(item["sizes"][0],nmID=123,currencyIsoCode4217="RUB",
            editableSizePrice=True,discount=10,clubDiscount=5)]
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

    def test_recover_specialized_upload_requires_exact_confirmed_job(self):
        user=User.objects.create_user("special-journal",password="test")
        account=GuardAccount.objects.create(user=user,marketplace="wb",external_store_identity="b"*64,
            token_ciphertext="synthetic",initial_sync_completed_at=timezone.now())
        for n,(path,row,payload) in enumerate([
            (SIZE_PATH,{"edit_kind":"size","sizeID":12,"price":1500,"before_price":1000,"target_price":1500},
                       {"nmID":123,"sizeID":12,"price":1500}),
            (CLUB_PATH,{"edit_kind":"club","clubDiscount":15,"before_clubDiscount":5,"target_clubDiscount":15,
                        "before_price":1000,"target_price":1000},{"nmID":123,"clubDiscount":15}),
        ],1):
            send_id=uuid4()
            job=WBManualPriceEdit.objects.create(pk=uuid4(),account=account,state="sending",send_id=send_id,
                rows=[dict(row,nmID=123,before_discount=10,target_discount=10,limit=25,floor=None)],
                rules_version=0,credential_digest="b"*64,expires_at=timezone.now()+timedelta(hours=1))
            j=begin(scope_for(account),send_id,{"data":[payload]},path=path)
            accepted(j,1000+n)
            self.assertTrue(recover(account))
            job.refresh_from_db()
            self.assertEqual(job.state,"submitted")
            self.assertEqual(job.upload_id,1000+n)
            self.assertTrue(Upload.objects.get(account=account,upload_id=1000+n).manual_price_edit)
            self.assertFalse(WBWriteJournal.objects.exists())
            job.state="confirmed"
            job.save(update_fields=["state"])
