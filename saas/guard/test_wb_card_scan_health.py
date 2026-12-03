"""Regression coverage for persisted metadata and local credential expiry."""
import base64
import json
from datetime import timedelta
from unittest.mock import Mock,patch

from django.contrib.auth.models import User
from django.db import transaction
from django.test import TestCase,SimpleTestCase,override_settings
from django.urls import reverse
from django.utils import timezone

from .models import GuardAccount,GuardEvent,Product,WBCardScan,WBCardScanItem
from .monitor import _refresh_cards
from .wb import WBApiError,WBClient,WBLocalRateDeferred,WBTokenExpired,get_token_expiry
from .wb_card_scan import advance_cards,completed_cards,purge_expired_card_scans
from .wb_token_notices import queue_token_notices
from .notifications_feed import unread_notification_groups
from push.models import PushMessage
from push.service import queue_new_events


def token(exp):
    payload=base64.urlsafe_b64encode(json.dumps({"acc":1,"s":10,"exp":exp}).encode()).decode().rstrip("=")
    return "header."+payload+".signature"


def cards(start,count):
    return [{"nmID":nm,"title":f"Card {nm}","ignored_payload":"not stored"}
            for nm in range(start,start+count)]


def cursor(nm):
    return {"updatedAt":"2026-12-01T10:00:00Z","nmID":nm}


@override_settings(SAAS_ACCESS_ENFORCED=False,SAAS_PIN_AUTH_ENABLED=False,
    SAAS_WB_NETWORK_ENABLED=True,SAAS_WB_READ_ONLY=False)
class ResumableCardTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user("card-resume")
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",
            token_ciphertext="opaque",enabled=True,initial_sync_completed_at=timezone.now())
        self.before=timezone.now()-timedelta(days=2)
        GuardAccount.objects.filter(pk=self.account.pk).update(wb_cards_refreshed_at=self.before)
        self.account.refresh_from_db()
        self.product=Product.objects.create(account=self.account,nm_id=1,title="Old",current_discount=21)

    def test_partial_and_failure_preserve_cursor_and_old_metadata_until_complete(self):
        client=Mock()
        client.get_product_card_page.side_effect=[(cards(1,100),cursor(100)),
            WBLocalRateDeferred(20)]
        result=_refresh_cards(self.account,client,token_ciphertext="opaque",rules_version=0,resumable=True)
        self.assertIsNone(result)
        self.product.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(self.product.title,"Old")
        self.assertEqual(self.account.wb_cards_refreshed_at,self.before)
        self.assertEqual(WBCardScan.objects.get(account=self.account).cursor,cursor(100))
        restarted=Mock()
        restarted.get_product_card_page.side_effect=WBApiError("synthetic",503)
        with self.assertRaises(WBApiError):
            advance_cards(self.account,restarted)
        self.assertEqual(WBCardScanItem.objects.count(),100)
        restarted.get_product_card_page.side_effect=None
        restarted.get_product_card_page.return_value=(cards(101,1),None)
        data=_refresh_cards(self.account,restarted,token_ciphertext="opaque",rules_version=0,resumable=True)
        self.assertEqual(len(data),101)
        self.assertEqual(restarted.get_product_card_page.call_args.args[0],cursor(100))
        self.product.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(self.product.title,"Card 1")
        self.assertEqual(self.product.current_discount,21)
        self.assertGreater(self.account.wb_cards_refreshed_at,self.before)
        self.assertFalse(WBCardScan.objects.exists())

    def test_duplicate_across_pages_discards_generation_not_existing_products(self):
        client=Mock()
        client.get_product_card_page.side_effect=[(cards(1,100),cursor(100)),(cards(100,1),None)]
        with self.assertRaises(WBApiError):
            advance_cards(self.account,client)
        self.assertFalse(WBCardScan.objects.exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.title,"Old")

    def test_late_page_cannot_publish_after_changed_connection(self):
        client=Mock()
        def changed(_):
            GuardAccount.objects.filter(pk=self.account.pk).update(rules_version=1)
            return cards(1,1),None
        client.get_product_card_page.side_effect=changed
        with self.assertRaises(WBApiError):
            advance_cards(self.account,client)
        self.assertFalse(WBCardScanItem.objects.exists())

    def test_10000_card_traversal_is_bounded_and_isolated(self):
        client=Mock()
        def page(current):
            start=current.get("nmID",0)+1
            count=min(100,max(0,10001-start))
            return cards(start,count),cursor(start+count-1) if count==100 else None
        client.get_product_card_page.side_effect=page
        for _ in range(10):
            self.assertIsNone(advance_cards(self.account,client))
        self.assertEqual(client.get_product_card_page.call_count,100)
        generation=advance_cards(self.account,client)
        self.assertIsNotNone(generation)
        self.assertEqual(client.get_product_card_page.call_count,101)
        other=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="other",enabled=True)
        with transaction.atomic():
            with self.assertRaises(WBApiError):
                completed_cards(other,generation)
            scan,data=completed_cards(self.account,generation)
        self.assertEqual(len(data),10000)
        self.assertEqual(data[10000]["title"],"Card 10000")
        self.assertEqual(Product.objects.count(),1)
        WBCardScan.objects.filter(pk=scan.pk).update(updated_at=timezone.now()-timedelta(hours=37))
        self.assertEqual(purge_expired_card_scans(),1)
        self.assertFalse(WBCardScanItem.objects.exists())

    @override_settings(STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
        "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
    def test_dashboard_reaches_rows_after_500_without_network(self):
        Product.objects.bulk_create([Product(account=self.account,nm_id=nm,
            vendor_code=f"{nm:06}",title=f"SKU {nm}") for nm in range(2,502)])
        self.client.force_login(self.user)
        with patch("guard.views.WBClient") as wb:
            response=self.client.get(reverse("dashboard"),{"page":2})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["wb_catalog_page"].number,2)
        self.assertEqual(len(response.context["products"]),1)
        self.assertEqual(response.context["count"],501)
        wb.assert_not_called()


@override_settings(SAAS_WB_NETWORK_ENABLED=True)
class ExpiryParsingTests(SimpleTestCase):
    def test_definitely_expired_never_reaches_transport(self):
        old=int((timezone.now()-timedelta(days=1)).timestamp())
        self.assertIsNotNone(get_token_expiry(token(old)))
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBTokenExpired):
                WBClient(token(old)).validate_token(probe_prices=False)
        send.assert_not_called()

    def test_unknown_claim_not_invented(self):
        for value in (None,True,"12345",10**50,-1):
            self.assertIsNone(get_token_expiry(token(value)))
        self.assertIsNone(get_token_expiry("opaque"))


@override_settings(SAAS_ACCESS_ENFORCED=False)
class TokenNoticeTests(TestCase):
    def test_reminders_are_deduplicated_and_tenant_scoped(self):
        now=timezone.now()
        user=User.objects.create_user("token-seller")
        other=User.objects.create_user("token-other")
        account=GuardAccount.objects.create(user=user,marketplace="wb",token_ciphertext="near")
        GuardAccount.objects.create(user=other,marketplace="ozon",token_ciphertext="near")
        near=int((now+timedelta(days=3)).timestamp())
        with patch("guard.wb_token_notices.decrypt_token",return_value=token(near)):
            self.assertEqual(queue_token_notices(now=now),1)
            self.assertEqual(queue_token_notices(now=now),0)
            self.assertEqual(queue_new_events(now=now+timedelta(seconds=1)),1)
            self.assertEqual(queue_token_notices(now=now+timedelta(days=4)),1)
            self.assertEqual(queue_token_notices(now=now+timedelta(days=4)),0)
        self.assertEqual(GuardEvent.objects.filter(account=account,kind="token_warning").count(),2)
        self.assertEqual(PushMessage.objects.filter(user=user).count(),1)
        self.assertEqual(unread_notification_groups(user),2)
        self.assertEqual(unread_notification_groups(other),0)
        later=int((now+timedelta(days=60)).timestamp())
        with patch("guard.wb_token_notices.decrypt_token",return_value=token(later)):
            self.assertEqual(queue_token_notices(now=now),0)
