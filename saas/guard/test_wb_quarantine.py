"""Read-only quarantine evidence, no live provider calls."""
from datetime import timedelta
from decimal import Decimal
import io
import json
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant, OwnerOperationsSettings
from .models import GuardAccount, Product, WBQuarantineSnapshot
from .test_onboarding_trial import token_for
from .store_identity import wb_identity
from .wb_quarantine import request_quarantine, advance_quarantine, visible_snapshot, digest
from .wb import WBApiError, WBClient
from .monitor import check_account, run_due_checks


def rejected(nm=123):
    return {"nmID":nm,"sizeID":None,"currencyIsoCode4217":"RUB",
            "oldPrice":1000,"newPrice":100,"oldDiscount":10,"newDiscount":20}


@override_settings(SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=True,
                   MARKETPLACE_API_REQUIRE_SCOPE=False,SAAS_WB_SHARED_PRICE_GATE_READY=False)
class QuarantineTransportTests(SimpleTestCase):
    def test_exact_official_read_and_missing_list_not_empty(self):
        client=WBClient("fixture")
        with patch("guard.wb.urlopen",return_value=io.BytesIO(json.dumps({
                "data":{"quarantineGoods":[rejected()]},"error":False}).encode())) as opened:
            self.assertEqual(client.get_quarantine_page(),([rejected()],None))
            request=opened.call_args.args[0]
            self.assertEqual(request.get_method(),"GET")
            self.assertEqual(request.full_url,"https://discounts-prices-api.wildberries.ru/api/v2/quarantine/goods?limit=1000&offset=0")
        with patch.object(client,"_request",return_value={"data":{}}):
            with self.assertRaises(WBApiError):
                client.get_quarantine_page()


@override_settings(SAAS_PIN_AUTH_ENABLED=False,SAAS_ACCESS_ENFORCED=True,SAAS_WB_NETWORK_ENABLED=True,
                   SAAS_WB_READ_ONLY=False,SAAS_WB_SHARED_PRICE_GATE_READY=False)
class QuarantineWorkerTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user("quarantine-seller",password="test")
        self.token=token_for(kind=1)
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="fixture",
            external_store_identity=wb_identity(self.token),initial_sync_completed_at=timezone.now(),
            enabled=False,last_check_at=timezone.now()-timedelta(minutes=30))
        self.grant=AccessGrant.objects.create(user=self.user,source="admin",source_ref="quarantine-test",
            plan="standard",starts_at=timezone.now()-timedelta(days=1),ends_at=timezone.now()+timedelta(days=1))
        OwnerOperationsSettings.objects.update_or_create(pk=1,defaults={"guard_checks_enabled":True})
        self.product=Product.objects.create(account=self.account,nm_id=123,title="Quarantine product",
            price=1000,discounted_price=900,current_discount=10)
        self.client.force_login(self.user)
        self.wb=Mock()
        self.wb.get_quarantine_page.return_value=([rejected()],None)
        self.wb.get_products.return_value=[{"nmID":123,"discount":10,"currencyIsoCode4217":"RUB",
            "editableSizePrice":False,"sizes":[{"price":1000,"discountedPrice":900}]}]
        self.wb.get_product_cards.return_value=[]
        self.wb.get_product_card_page.return_value=([],None)
        for target in ("guard.monitor.decrypt_token","guard.views.decrypt_token","guard.manual_price_edits.decrypt_token"):
            p=patch(target,return_value=self.token)
            p.start()
            self.addCleanup(p.stop)

    def request_sync(self):
        return self.client.post(reverse("wb_price_edit"),{"store_id":self.account.pk,"action":"sync"})

    def ready(self):
        self.account.last_check_at=timezone.now()+timedelta(seconds=1)
        self.account.save(update_fields=["last_check_at"])

    def test_sync_queues_and_price_monitor_precedes_quarantine(self):
        self.assertEqual(self.request_sync().status_code,302)
        snap=visible_snapshot(self.account)
        self.assertIsNotNone(snap.requested_at)
        self.request_sync()
        self.assertEqual(visible_snapshot(self.account).requested_at,snap.requested_at)
        self.account.refresh_from_db()
        self.assertIsNone(advance_quarantine(self.account,self.wb,self.token))
        self.wb.get_quarantine_page.assert_not_called()
        self.ready()
        self.assertEqual(advance_quarantine(self.account,self.wb,self.token),"quarantine_done")
        snap.refresh_from_db()
        self.assertIsNone(snap.requested_at)
        self.assertEqual(snap.rows[0]["new_net"],"80.00")
        self.product.refresh_from_db()
        self.assertEqual(self.product.price,Decimal("1000"))
        self.assertEqual(self.product.current_discount,10)
        self.wb.submit_price_changes.assert_not_called()
        page=self.client.get(reverse("dashboard"),{"filter":"quarantine"})
        self.assertEqual([p.nm_id for p in page.context["products"]],[123])
        self.assertContains(page,"Цена не принята WB")
        self.assertContains(page,"1000.00 → 100.00 RUB")
        self.request_sync()
        self.assertIsNone(visible_snapshot(self.account).requested_at)

    def test_full_page_is_partial_until_next_normal_price_read(self):
        self.request_sync()
        self.ready()
        self.wb.get_quarantine_page.return_value=([rejected(i) for i in range(1,1001)],1000)
        self.assertEqual(advance_quarantine(self.account,self.wb,self.token),"quarantine_pending")
        snap=visible_snapshot(self.account)
        self.assertEqual(snap.rows,[])
        self.assertIsNone(snap.fetched_at)
        self.assertEqual(snap.next_offset,1000)
        self.account.last_check_at=snap.attempted_at-timedelta(seconds=1)
        self.account.save(update_fields=["last_check_at"])
        self.assertIsNone(advance_quarantine(self.account,self.wb,self.token))
        self.ready()
        self.wb.get_quarantine_page.return_value=([],None)
        self.assertEqual(advance_quarantine(self.account,self.wb,self.token),"quarantine_done")
        self.assertEqual(len(visible_snapshot(self.account).rows),1000)

    def test_429_and_invalid_pages_keep_previous_observation(self):
        old=timezone.now()-timedelta(days=1)
        WBQuarantineSnapshot.objects.create(account=self.account,credential_digest=digest(self.account),
            rows=[{"nm_id":123}],fetched_at=old)
        self.request_sync()
        self.ready()
        self.wb.get_quarantine_page.side_effect=WBApiError("rate",status=429,retry_after=3600)
        with self.assertRaises(WBApiError):
            advance_quarantine(self.account,self.wb,self.token)
        snap=visible_snapshot(self.account)
        self.assertEqual(snap.rows,[{"nm_id":123}])
        self.assertEqual(snap.fetched_at,old)
        self.assertIsNotNone(snap.requested_at)
        self.ready()
        self.wb.get_quarantine_page.side_effect=None
        self.wb.get_quarantine_page.return_value=([rejected(),rejected()],None)
        self.assertEqual(advance_quarantine(self.account,self.wb,self.token),"quarantine_done")
        snap.refresh_from_db()
        self.assertEqual(snap.rows,[{"nm_id":123}])
        self.assertEqual(snap.fetched_at,old)
        self.assertTrue(snap.last_error)
        self.assertIsNone(snap.requested_at)

    def test_grant_and_credential_rotation_prevent_publish(self):
        self.request_sync()
        self.ready()
        def rotate(offset):
            GuardAccount.objects.filter(pk=self.account.pk).update(token_ciphertext="rotated")
            return [rejected()],None
        self.wb.get_quarantine_page.side_effect=rotate
        self.assertEqual(advance_quarantine(self.account,self.wb,self.token),"quarantine_done")
        self.account.refresh_from_db()
        self.assertIsNone(visible_snapshot(self.account))
        self.grant.revoked_at=timezone.now()
        self.grant.save(update_fields=["revoked_at"])
        self.assertFalse(request_quarantine(self.account))
        self.assertIsNone(advance_quarantine(self.account,self.wb,self.token))

    def test_other_store_never_visible_or_queued(self):
        other=User.objects.create_user("quarantine-other")
        foreign=GuardAccount.objects.create(user=other,marketplace="wb",token_ciphertext="other")
        WBQuarantineSnapshot.objects.create(account=foreign,credential_digest=digest(foreign),
            rows=[{"nm_id":456}],fetched_at=timezone.now())
        self.assertEqual(self.client.post(reverse("wb_price_edit"),{"store_id":foreign.pk,"action":"sync"}).status_code,404)
        response=self.client.get(reverse("dashboard"),{"filter":"quarantine"})
        self.assertEqual(list(response.context["products"]),[])
        self.assertIsNone(response.context["wb_quarantine"])

    def test_worker_handles_quarantine_with_disabled_protection(self):
        self.request_sync()
        self.ready()
        GuardAccount.objects.filter(pk=self.account.pk).update(next_check_at=timezone.now(),check_requested=False)
        old=self.account.last_check_at
        with patch("guard.monitor.WBClient",return_value=self.wb):
            self.assertEqual(run_due_checks(),1)
        self.account.refresh_from_db()
        self.assertEqual(self.account.last_check_at,old)
        self.assertFalse(self.account.enabled)
        self.assertIsNotNone(visible_snapshot(self.account).fetched_at)
        self.wb.get_quarantine_page.assert_called_once_with(0)
        self.wb.submit_discounts.assert_not_called()
