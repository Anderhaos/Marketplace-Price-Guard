from datetime import timedelta
from unittest.mock import Mock, patch
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant, OwnerOperationsSettings, OwnerAPIBudgetPolicy
from billing.api_usage import is_optional_request
from .models import GuardAccount, Product, WBPriorityAllocation, WBInventoryScan
from .monitor import run_due_checks
from .wb_priority import configure,advance_if_due,next_due,estimate_extension
from .wb import WBBudgetDeferred, WBApiError
from .crypto import encrypt_token
from .test_onboarding_trial import token_for
from .test_wb_inventory_scan import goods
from .store_identity import wb_identity


@override_settings(SAAS_ACCESS_ENFORCED=True,SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False,
    SAAS_WB_SHARED_PRICE_GATE_READY=True,SAAS_WB_SIGNED_PRICE_PROFILE_READY=True)
class WBPriorityTests(TestCase):
    def setUp(self):
        self.now=timezone.now()
        self.user=User.objects.create_user("priority-seller")
        self.token=token_for(kind=1)
        self.grant=AccessGrant.objects.create(user=self.user,source="payment",source_ref="priority-fixture",
            plan="standard",ends_at=self.now+timedelta(days=30))
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext=encrypt_token(self.token),
            external_store_identity=wb_identity(self.token),enabled=True,interval_minutes=60,
            default_allowed_discount=15,initial_sync_completed_at=self.now-timedelta(days=1),
            last_check_at=self.now-timedelta(minutes=20),next_check_at=self.now-timedelta(seconds=1),
            wb_cards_refreshed_at=self.now)
        self.row=WBPriorityAllocation.objects.create(account=self.account,grant=self.grant,
            provider_identity=self.account.external_store_identity,enabled=True,max_products=2,min_minutes=1,
            monthly_surcharge_kopecks=10000,approval_ref="synthetic-approved")
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True,"wb_card_refresh_minutes":1440})
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"enabled":True,"service_kopecks":9999999,
            "customer_kopecks":999999,"store_kopecks":999999,"protection_reserve_percent":50})
        for i in range(1,5):
            Product.objects.create(account=self.account,nm_id=i,price=100,discounted_price=90,
                checked_at=self.now-timedelta(minutes=20),current_discount=10)
        configure(self.account,ids=[1],minutes=5)
        configure(self.account,ids=[2],minutes=15)
        self.wb=Mock()
        self.wb.get_product_page.return_value=(goods(1,4),None)
    def run_worker(self):
        with patch("guard.monitor.WBClient",return_value=self.wb),patch(
            "billing.wb_rate_gate.signed_profile_ready",return_value=True):
            self.assertEqual(run_due_checks(),1)
        self.account.refresh_from_db()
    def test_batch_due_only_preserves_full_deadline_and_other_products(self):
        def read(ids,*,require_signed):
            self.assertEqual(ids,[1,2])
            self.assertTrue(require_signed)
            self.assertTrue(is_optional_request("https://discounts-prices-api.wildberries.ru","POST",
                "/api/v2/list/goods/filter",{"nmList":ids}))
            return goods(1,2)
        self.wb.get_products_by_ids.side_effect=read
        old=self.account.last_check_at
        self.run_worker()
        self.wb.get_product_page.assert_not_called()
        self.wb.submit_discounts.assert_not_called()
        self.assertEqual(self.account.last_check_at,old)
        self.assertEqual(Product.objects.filter(account=self.account,active=True).count(),4)
        self.assertGreater(Product.objects.get(account=self.account,nm_id=1).checked_at,self.now)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=3).checked_at,old)
        self.assertLess(self.account.next_check_at,self.now+timedelta(minutes=6))
        self.assertGreater(self.account.next_check_at,self.now+timedelta(minutes=4))

    def test_due_full_scan_wins_and_fresh_pages_deduplicate(self):
        GuardAccount.objects.filter(pk=self.account.pk).update(last_check_at=self.now-timedelta(hours=2))
        self.run_worker()
        self.wb.get_products_by_ids.assert_not_called()
        self.wb.get_product_page.assert_called_once_with(0)
        self.assertGreater(self.account.last_check_at,self.now)
        self.assertGreater(self.account.next_check_at,self.now+timedelta(minutes=4))
        self.assertLess(self.account.next_check_at,self.now+timedelta(minutes=6))

    def test_selected_read_stages_normal_correction_not_immediate_write(self):
        payload=goods(1,2)
        payload[0]["discount"]=25
        payload[0]["sizes"][0]["discountedPrice"]=75
        self.wb.get_products_by_ids.return_value=payload
        self.run_worker()
        self.assertEqual(self.account.basic_staged_changes,[[1,15]])
        self.wb.submit_discounts.assert_not_called()
        self.assertEqual(self.account.last_check_at,self.now-timedelta(minutes=20))
        self.assertLess(self.account.next_check_at,self.now+timedelta(seconds=30))

    def test_missing_extra_or_duplicate_response_never_deletes_or_marks_fresh(self):
        for rows in (goods(1,1),goods(1,3),[goods(1,1)[0]]*2):
            GuardAccount.objects.filter(pk=self.account.pk).update(wb_priority_retry_at=None,
                next_check_at=self.now)
            self.wb.get_products_by_ids.return_value=rows
            self.run_worker()
            self.assertEqual(Product.objects.filter(account=self.account,active=True).count(),4)
            self.assertEqual(Product.objects.get(account=self.account,nm_id=1).checked_at,self.now-timedelta(minutes=20))
            self.assertIsNotNone(self.account.wb_priority_retry_at)
            self.assertEqual(self.account.next_check_at,self.now+timedelta(minutes=40))

    def test_optional_budget_deferral_does_not_delay_full_scan(self):
        self.wb.get_products_by_ids.side_effect=WBBudgetDeferred("synthetic cap")
        self.run_worker()
        self.assertEqual(self.account.next_check_at,self.now+timedelta(minutes=40))
        self.assertEqual(self.account.last_check_at,self.now-timedelta(minutes=20))
        self.wb.get_product_page.assert_not_called()

    def test_revocation_and_profile_loss_disable_extra_reads(self):
        self.grant.revoked_at=self.now
        self.grant.save(update_fields=["revoked_at"])
        with patch("billing.wb_rate_gate.signed_profile_ready",return_value=True):
            self.assertIsNone(next_due(self.account,self.token))
        self.grant.revoked_at=None
        self.grant.save(update_fields=["revoked_at"])
        with patch("billing.wb_rate_gate.signed_profile_ready",return_value=False):
            self.assertIsNone(next_due(self.account,self.token))

    def test_late_changed_interval_does_not_publish_or_stage(self):
        def changed(ids,**kwargs):
            Product.objects.filter(account=self.account,nm_id=1).update(priority_interval_minutes=None)
            return goods(1,2)
        self.wb.get_products_by_ids.side_effect=changed
        self.run_worker()
        self.assertEqual(Product.objects.get(account=self.account,nm_id=1).checked_at,self.now-timedelta(minutes=20))
        self.assertFalse(self.account.basic_staged_changes)

    def test_bulk_cap_cross_store_and_general_form(self):
        other=GuardAccount.objects.create(user=User.objects.create_user("other"),marketplace="wb")
        Product.objects.create(account=other,nm_id=99)
        for ids,minutes in (([3],5),([99],None),([1,1],5),([1],2)):
            with self.assertRaises(ValueError):
                configure(self.account,ids=ids,minutes=minutes)
        configure(self.account,ids=[1,2],minutes=None)
        configure(self.account,ids=[3,4],minutes=1)
        self.assertEqual(list(Product.objects.filter(account=self.account,priority_interval_minutes=1).values_list("nm_id",flat=True)),[3,4])
        self.client.force_login(self.user)
        with patch("guard.views.WBClient") as online, patch("billing.wb_rate_gate.signed_profile_ready",return_value=False), patch("guard.views.signed_profile_ready",return_value=False):
            page=self.client.get(reverse("dashboard"))
            self.assertNotContains(page,"data-frequency-select")
            self.assertNotContains(page,'name="priority_ids"')
            self.assertContains(page,'id="wb-price-freshness"')
            page=self.client.get(reverse("settings"))
            self.assertContains(page,"Дважды в час")
            self.assertContains(page,"data-wb-priority-form")
            self.assertContains(page,"100 ₽/мес.")
            self.assertEqual(self.client.post(reverse("dashboard"),{"action":"save_wb_frequency","store_id":self.account.pk,"frequency_minutes":"30"}).status_code,405)
            self.client.post(reverse("settings"),{"action":"save_wb_frequency","store_id":self.account.pk,"frequency_minutes":"30"})
            self.client.post(reverse("settings"),{"action":"save_wb_frequency","store_id":self.account.pk,"frequency_minutes":"1"})
            self.assertEqual(self.client.post(reverse("settings"),{"action":"save_wb_priority","store_id":other.pk,"frequency_minutes":"inherit","priority_ids":[3]}).status_code,404)
            online.assert_not_called()
        self.account.refresh_from_db()
        self.assertEqual(self.account.interval_minutes,30)
        self.assertEqual(Product.objects.get(account=self.account,nm_id=3).priority_interval_minutes,1)

    def test_unsigned_basic_completed_scan_respects_general_interval(self):
        GuardAccount.objects.filter(pk=self.account.pk).update(last_check_at=self.now-timedelta(hours=2))
        with patch("guard.monitor.WBClient",return_value=self.wb),patch(
            "billing.wb_rate_gate.signed_profile_ready",return_value=False):
            self.assertEqual(run_due_checks(),1)
        self.account.refresh_from_db()
        self.assertGreaterEqual(self.account.next_check_at,self.now+timedelta(minutes=60))


    def test_owner_allocation_form_uses_rubles_and_requires_explicit_approval(self):
        from .admin import WBPriorityAllocationForm
        fields=dict(account=self.account.pk,grant=self.grant.pk,enabled=True,
            max_products=10,min_minutes=1,surcharge_rub="299.50",approval_ref="agreed-fixture")
        form=WBPriorityAllocationForm(fields,instance=self.row)
        self.assertFalse(form.is_valid())
        self.assertIn("confirm",form.errors)
        form=WBPriorityAllocationForm({**fields,"confirm":True},instance=self.row)
        self.assertTrue(form.is_valid(),form.errors)
        self.assertEqual(form.save(commit=False).monthly_surcharge_kopecks,29950)
        other=User.objects.create_user("other-grant-user")
        foreign=AccessGrant.objects.create(user=other,source="payment",source_ref="foreign-priority",
            plan="standard",ends_at=self.now+timedelta(days=30))
        form=WBPriorityAllocationForm({**fields,"confirm":True,"grant":foreign.pk},instance=self.row)
        self.assertFalse(form.is_valid())
        self.assertIn("grant",form.errors)

    def test_priority_rejected_when_optional_headroom_not_configured(self):
        OwnerAPIBudgetPolicy.objects.filter(pk=1).update(protection_reserve_percent=0)
        with patch("billing.wb_rate_gate.signed_profile_ready",return_value=True):
            self.assertIsNone(next_due(self.account,self.token))
        self.wb.get_products_by_ids.assert_not_called()


    def test_transport_refuses_unsigned_fallback_for_accelerated_read(self):
        from billing.wb_rate_gate import reserve, PRICE_HOST, RateGateUnavailable
        from billing.api_usage import scope_for
        scope=scope_for(self.account)
        with patch("billing.wb_rate_gate.profile_evidence",return_value=False):
            with self.assertRaises(RateGateUnavailable):
                reserve("base",PRICE_HOST,"POST","/api/v2/list/goods/filter",scope,
                    signed=True,require_accelerated=True)
        from .wb import WBClient
        client=WBClient(self.token)
        with patch.object(client,"_request_to",return_value={"data":{"listGoods":goods(1,1)}}) as read:
            self.assertEqual(len(client.get_products_by_ids([1],require_signed=True)),1)
            read.assert_called_once_with(PRICE_HOST,"POST","/api/v2/list/goods/filter",
                body={"nmList":[1]},require_signed=True)
