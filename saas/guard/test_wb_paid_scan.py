from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from .models import GuardAccount, Product, Upload, WBInventoryScan, WBInventoryScanItem
from .monitor import run_due_checks
from .test_onboarding_trial import token_for
from .test_wb_inventory_scan import goods
from .wb import WBApiError, WBClient
from .wb_inventory_scan import advance


@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
                   SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
                   SAAS_WB_SHARED_PRICE_GATE_READY=True, SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
class PaidResumableScanTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("paid-scan", password="test")
        self.before = timezone.now()-timedelta(days=1)
        self.account = GuardAccount.objects.create(user=self.user, marketplace="wb",
            token_ciphertext="synthetic", external_store_identity="b"*64,
            enabled=True, check_requested=True, default_allowed_discount=13,
            initial_sync_completed_at=self.before, last_check_at=self.before)
        self.untouched = Product.objects.create(account=self.account, nm_id=999999,
            current_discount=5, checked_at=self.before)
        self.wb = Mock()
        self.wb.get_product_card_page.return_value = ([],None)
        self.wb.submit_discounts.return_value = 456
        self.wb.get_upload_state.return_value = 3

    def cycle(self):
        GuardAccount.objects.filter(pk=self.account.pk).update(next_check_at=timezone.now())
        with patch("guard.monitor.decrypt_token", return_value=token_for(kind=1)), \
                patch("guard.monitor.WBClient", return_value=self.wb):
            self.assertEqual(run_due_checks(), 1)
        self.account.refresh_from_db()

    def test_paid_page_stage_upload_status_resume_and_preserve_unobserved(self):
        page = goods(1,1000)
        page[0]["discount"] = 20
        self.wb.get_product_page.side_effect = [(page,1000),(goods(1001,2),None)]
        self.cycle()
        self.assertEqual(self.account.basic_staged_changes, [[1,13]])
        self.assertEqual(self.account.last_check_at,self.before)
        self.assertEqual(WBInventoryScan.objects.get(account=self.account).next_offset,1000)
        first = Product.objects.get(account=self.account,nm_id=1).checked_at
        self.untouched.refresh_from_db()
        self.assertTrue(self.untouched.active)
        self.assertEqual(self.untouched.checked_at,self.before)
        self.wb.submit_discounts.assert_not_called()
        self.wb.get_product_card_page.assert_not_called()
        self.cycle()
        self.wb.submit_discounts.assert_called_once_with([(1,13)])
        self.assertEqual(self.wb.get_product_page.call_count,1)
        self.cycle()
        self.wb.get_upload_state.assert_called_once_with(456,source="history")
        self.assertEqual(Upload.objects.get(account=self.account).status,"success")
        self.assertEqual(self.account.last_check_at,self.before)
        self.cycle()
        self.assertEqual([c.args[0] for c in self.wb.get_product_page.call_args_list],[0,1000])
        self.assertFalse(WBInventoryScan.objects.filter(account=self.account).exists())
        self.assertGreater(self.account.last_check_at,self.before)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1).checked_at,first)
        self.untouched.refresh_from_db()
        self.assertTrue(self.untouched.active)
        self.wb.get_product_card_page.assert_called_once()

    def test_stale_stage_never_writes_and_restarts_scan(self):
        page=goods(1,1000)
        page[0]["discount"]=20
        self.wb.get_product_page.return_value=(page,1000)
        self.cycle()
        Product.objects.filter(account=self.account,nm_id=1).update(checked_at=timezone.now()-timedelta(minutes=36))
        self.cycle()
        self.wb.submit_discounts.assert_not_called()
        self.assertFalse(self.account.basic_staged_changes)
        self.assertFalse(WBInventoryScan.objects.filter(account=self.account).exists())
        self.assertTrue(self.account.check_requested)
        self.assertEqual(self.account.last_check_at,self.before)

    def test_upload_fallback_is_persisted_one_request_per_cycle(self):
        upload=Upload.objects.create(account=self.account,upload_id=789)
        self.wb.get_upload_state.side_effect=[WBApiError("404",404),1,3]
        self.cycle()
        upload.refresh_from_db()
        self.assertEqual(upload.wb_status_source,"buffer")
        self.assertEqual(upload.status,"pending")
        self.assertEqual(self.wb.get_upload_state.call_count,1)
        self.cycle()
        self.cycle()
        self.assertEqual([c.kwargs["source"] for c in self.wb.get_upload_state.call_args_list],
                         ["history","buffer","buffer"])
        upload.refresh_from_db()
        self.assertEqual(upload.status,"success")
        self.assertTrue(self.account.check_requested)
        self.assertEqual(self.account.last_check_at,self.before)
        self.wb.get_product_page.assert_not_called()

    def test_manual_request_arriving_after_page_is_not_cleared(self):
        GuardAccount.objects.filter(pk=self.account.pk).update(enabled=False,check_requested=True)
        page=goods(1,1000)
        page[0]["discount"]=20
        self.wb.get_product_page.side_effect=[(page,1000),(goods(1001,2),None)]
        self.cycle()
        self.assertFalse(self.account.basic_staged_changes)
        GuardAccount.objects.filter(pk=self.account.pk).update(apply_requested_ids=[1])
        self.cycle()
        self.assertEqual(self.account.apply_requested_ids,[1])
        self.assertTrue(self.account.check_requested)
        self.assertIn("следующий проход",self.account.last_error)
        self.wb.submit_discounts.assert_not_called()

    def test_partial_transaction_failure_does_not_skip_page(self):
        self.wb.get_product_page.return_value=(goods(1,1000),1000)
        def fail(current,scan,rows):
            Product.objects.create(account=current,nm_id=77,current_discount=10)
            raise RuntimeError("synthetic transaction failure")
        with self.assertRaises(RuntimeError):
            advance(self.account,self.wb,apply_page=fail)
        self.assertEqual(WBInventoryScan.objects.get(account=self.account).next_offset,0)
        self.assertFalse(WBInventoryScanItem.objects.exists())
        self.assertFalse(Product.objects.filter(account=self.account,nm_id=77).exists())


class UploadStatusEndpointTests(SimpleTestCase):
    def test_explicit_source_never_falls_back_in_same_call(self):
        wb=WBClient("synthetic")
        with patch.object(wb,"_request",side_effect=WBApiError("404",404)) as send:
            with self.assertRaises(WBApiError):
                wb.get_upload_state(123,source="history")
            send.assert_called_once_with("GET","/api/v2/history/tasks",{"uploadID":123})
