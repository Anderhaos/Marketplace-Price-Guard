"""Progressive calendar reads and durable seller-scoped scheduling; no egress."""
from datetime import timedelta
from unittest.mock import Mock,patch

from django.contrib.auth.models import User
from django.test import TestCase,SimpleTestCase,override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant,OwnerOperationsSettings
from .models import GuardAccount,Product,PromotionSnapshot
from .promotion_sync import advance_calendar,_state,refresh_one,queue_promotion_refresh,run_due_promotion_checks,policy_assessment
from .test_promotions import token
from .wb import WBApiError


def payload(key,rows):
    return {"data":{key:rows}}


def goods(nm,in_action=False,plan=800,discount=20):
    return {"id":nm,"inAction":in_action,"currencyCode":"RUB",
            "price":1000,"planPrice":plan,"discount":10,"planDiscount":discount}


class ProgressiveCalendarTests(SimpleTestCase):
    def test_calendar_and_both_cohorts_are_paginated_and_auto_skipped(self):
        from types import SimpleNamespace
        now=timezone.now()
        api=Mock()
        products={nm:SimpleNamespace(nm_id=nm,title=f"Product {nm}",vendor_code=str(nm),
                  current_discount=10,allowed_discount=25) for nm in range(1,5)}
        api.get_promotions_calendar.side_effect=[
            payload("promotions",[{"id":1,"type":"regular"},{"id":2,"type":"auto"}]),
            payload("promotions",[])]
        api.get_promotion_details.return_value=payload("promotions",[
            {"id":1,"inPromoActionTotal":1,"notInPromoActionTotal":3},
            {"id":2,"inPromoActionTotal":2}])
        api.get_promotion_participants.side_effect=[
            payload("nomenclatures",[goods(1,True)]),
            payload("nomenclatures",[goods(2),goods(3)]),
            payload("nomenclatures",[goods(4)])]
        with patch("guard.promotion_sync.CALENDAR_PAGE",2),patch("guard.promotion_sync.GOODS_PAGE",2):
            rows,state=[],_state(now)
            for _ in range(6):
                calls=len(api.mock_calls)
                rows,state=advance_calendar(api,rows,state,products,now=now)
                self.assertEqual(len(api.mock_calls),calls+1)
        self.assertEqual(state["phase"],"done")
        self.assertFalse(state["incomplete"])
        self.assertEqual(rows[0]["participation"]["matched_count"],1)
        self.assertEqual(rows[0]["candidates"]["matched_count"],3)
        self.assertFalse(rows[0]["candidates"]["possibly_incomplete"])
        self.assertIsNone(rows[1]["candidates"])
        self.assertEqual(rows[1]["seller_counts"]["inPromoActionTotal"],2)
        self.assertEqual(api.get_promotion_participants.call_args_list[-1].kwargs["offset"],2)
        self.assertTrue(all(call.args==(1,) for call in api.get_promotion_participants.call_args_list))

    def test_duplicate_and_wrong_mode_are_not_valid_empty_pages(self):
        now=timezone.now()
        api=Mock()
        api.get_promotions_calendar.return_value=payload("promotions",[{"id":1,"type":"regular"}])
        rows,state=advance_calendar(api,[],_state(now),{},now=now)
        api.get_promotion_details.return_value=payload("promotions",[{"id":1}])
        rows,state=advance_calendar(api,rows,state,{},now=now)
        api.get_promotion_participants.return_value=payload("nomenclatures",[goods(1,False)])
        with self.assertRaises(WBApiError):
            advance_calendar(api,rows,state,{},now=now)
        api.get_promotion_participants.return_value=payload("nomenclatures",[goods(1,True),goods(1,True)])
        with self.assertRaises(WBApiError):
            advance_calendar(api,rows,state,{},now=now)

    def test_current_floor_and_discount_checked_without_profit_claim(self):
        from types import SimpleNamespace
        item=SimpleNamespace(currency="RUB",allowed_discount=25,price_floor_rub=900)
        self.assertEqual(policy_assessment(item,{"currency":"RUB","planned":"800","plan_discount":20}),"violates")
        self.assertEqual(policy_assessment(item,{"currency":"RUB","planned":"950","plan_discount":30}),"violates")
        self.assertEqual(policy_assessment(item,{"currency":"RUB","planned":"950","plan_discount":20}),"within")
        self.assertEqual(policy_assessment(item,{"planned":"950","plan_discount":20}),"unknown")


@override_settings(SAAS_WB_NETWORK_ENABLED=True,SAAS_PIN_AUTH_ENABLED=False,SAAS_ACCESS_ENFORCED=True,
                   SAAS_WB_READ_ONLY=True,SAAS_WB_SHARED_PRICE_GATE_READY=False)
class CalendarWorkerTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user("calendar-worker",password="test")
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="fixture",
            initial_sync_completed_at=timezone.now(),enabled=False)
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="calendar-test",
            plan="standard",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True})
        self.client.force_login(self.user)
        self.wb=Mock()
        self.wb.get_promotions_calendar.return_value=payload("promotions",[{"id":1,"type":"regular"}])
        p=patch("guard.promotion_sync.decrypt_token",return_value=token(kind=1))
        p.start()
        self.addCleanup(p.stop)
        p=patch("guard.promotion_sync.WBClient",return_value=self.wb)
        p.start()
        self.addCleanup(p.stop)

    def due(self):
        PromotionSnapshot.objects.filter(account=self.account).update(next_refresh_at=timezone.now()-timedelta(seconds=1))

    def test_worker_progresses_both_modes_and_auto_refreshes_only_when_due(self):
        Product.objects.create(account=self.account,nm_id=123,title="Seller",current_discount=10)
        self.assertEqual(run_due_promotion_checks(),1)
        row=PromotionSnapshot.objects.get(account=self.account)
        self.assertEqual(row.scan_state["phase"],"details")
        self.assertGreater(row.next_refresh_at,timezone.now()+timedelta(minutes=64))
        self.assertEqual(run_due_promotion_checks(),0)
        self.wb.get_promotion_details.return_value=payload("promotions",[{"id":1,"inPromoActionTotal":0}])
        self.due()
        self.assertEqual(run_due_promotion_checks(),1)
        self.wb.get_promotion_participants.side_effect=[
            payload("nomenclatures",[]),payload("nomenclatures",[goods(123)])]
        for _ in range(2):
            self.due()
            self.assertEqual(run_due_promotion_checks(),1)
        row.refresh_from_db()
        self.assertFalse(row.refresh_requested)
        self.assertFalse(row.partial)
        self.assertEqual(row.promotions[0]["candidates"]["matched_count"],1)
        self.due()
        self.assertEqual(run_due_promotion_checks(),0)
        queue_promotion_refresh(self.account)
        self.assertEqual(run_due_promotion_checks(),1)

    def test_tariff_interval_applies_to_full_scan_not_each_page(self):
        with patch("guard.promotion_sync.signed_profile_ready",return_value=True),patch(
                "guard.promotion_sync.min_interval",return_value=1440):
            self.assertTrue(refresh_one(self.account))
            row=PromotionSnapshot.objects.get(account=self.account)
            self.assertLess(row.next_refresh_at,timezone.now()+timedelta(seconds=30))
            self.wb.get_promotion_details.return_value=payload("promotions",[{"id":1,"inPromoActionTotal":0}])
            self.due()
            self.assertTrue(refresh_one(self.account))
            self.wb.get_promotion_participants.side_effect=[payload("nomenclatures",[]),payload("nomenclatures",[])]
            for _ in range(2):
                self.due()
                self.assertTrue(refresh_one(self.account))
            row.refresh_from_db()
            self.assertFalse(row.refresh_requested)
            self.assertIsNotNone(row.completed_at)
            queue_promotion_refresh(self.account)
            self.due()
            self.assertFalse(refresh_one(self.account))
            self.wb.get_promotions_calendar.assert_called_once()

    def test_429_preserves_data_and_explicit_sync_does_not_override_cooldown(self):
        old=timezone.now()-timedelta(days=2)
        PromotionSnapshot.objects.create(account=self.account,promotions=[{"id":99,"name":"Old"}],
            fetched_at=old,completed_at=old)
        self.wb.get_promotions_calendar.side_effect=WBApiError("rate",status=429,retry_after=7200)
        self.assertTrue(refresh_one(self.account))
        row=PromotionSnapshot.objects.get(account=self.account)
        self.assertEqual(row.promotions[0]["id"],99)
        self.assertEqual(row.fetched_at,old)
        self.assertGreaterEqual(row.next_refresh_at,timezone.now()+timedelta(minutes=119))
        queue_promotion_refresh(self.account)
        self.assertFalse(refresh_one(self.account))
        self.wb.get_promotions_calendar.assert_called_once()

    def test_revocation_and_token_change_fence_results(self):
        queue_promotion_refresh(self.account)
        def rotate(*args,**kwargs):
            GuardAccount.objects.filter(pk=self.account.pk).update(token_ciphertext="new")
            return payload("promotions",[{"id":1,"type":"regular"}])
        self.wb.get_promotions_calendar.side_effect=rotate
        self.assertTrue(refresh_one(self.account))
        self.assertEqual(PromotionSnapshot.objects.get(account=self.account).promotions,[])
        self.grant.revoked_at=timezone.now()
        self.grant.save(update_fields=["revoked_at"])
        self.account.refresh_from_db()
        self.assertFalse(refresh_one(self.account))
        self.assertEqual(self.client.get(reverse("promotion_audit")).status_code,403)
