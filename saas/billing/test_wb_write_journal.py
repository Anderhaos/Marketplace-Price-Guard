"""Synthetic provider failures, durable write fencing and owner recovery."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import io
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.db import DatabaseError, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from guard.models import GuardAccount, Upload
from guard.monitor import _record_upload, check_account
from guard.wb import WBClient, WBApiError, WBWriteUncertain, WBBudgetDeferred
from .api_usage import Scope, scope_for
from .models import MarketplaceAPIAttempt, OwnerAPIBudgetPolicy, WBWriteJournal
from .test_api_usage import Response, token, WB, UPLOAD, price_revision
from .wb_write_journal import begin, has_hold, JournalBlocked


@override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
                   SAAS_WB_SHARED_PRICE_GATE_READY=False, SAAS_ACCESS_ENFORCED=False,
                   MARKETPLACE_API_REQUIRE_SCOPE=True, SAAS_PIN_AUTH_ENABLED=False,
                   STORAGES={"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                             "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class WriteJournalTests(TransactionTestCase):
    databases = {"default", settings.MARKETPLACE_API_USAGE_ALIAS}

    def setUp(self):
        self.user = User.objects.create_user("write-journal-seller", password="test")
        self.before = timezone.now()-timedelta(days=1)
        self.account = self.make_account("a"*64)
        self.changes = [(123, 10)]

    def make_account(self, identity):
        return GuardAccount.objects.create(user=self.user, marketplace="wb",
            external_store_identity=identity, token_ciphertext="synthetic",
            enabled=True, initial_sync_completed_at=self.before, last_check_at=self.before,
            basic_staged_changes=[[123, 10]])

    def client_for(self, account=None):
        client = WBClient(token())
        client._api_scope = scope_for(account or self.account)
        return client

    def test_ambiguous_responses_never_retry_and_fence_other_connections(self):
        failures = [
            HTTPError(WB+UPLOAD,503,"unavailable",{},io.BytesIO()),
            URLError("synthetic"), TimeoutError(),
            Response(raw=b"bad JSON"),
            Response({"data":{"id":None}}),
            HTTPError(WB+UPLOAD,422,"unexpected",{},io.BytesIO()),
            Response({"data":{"id":True}},status=208),
        ]
        for n, failure in enumerate(failures, 1):
            with self.subTest(n=n):
                store = self.make_account(format(n, "064x"))
                client = self.client_for(store)
                with patch("guard.wb.urlopen",side_effect=[failure]) as send, patch("guard.wb.time.sleep"):
                    with self.assertRaises(WBWriteUncertain):
                        client.submit_discounts(self.changes)
                    send.assert_called_once()
                hold = WBWriteJournal.objects.get(pk=store.external_store_identity)
                self.assertIsNone(hold.upload_id)
                self.assertEqual(hold.changes, [[123,10]])
                different_connection = self.client_for(store)
                different_connection._api_scope = Scope(self.user.pk+100,store.pk+100,store.external_store_identity)
                with patch("guard.wb.urlopen") as send:
                    with self.assertRaises(WBWriteUncertain):
                        different_connection.submit_discounts(self.changes)
                    send.assert_not_called()
                self.assertEqual(MarketplaceAPIAttempt.objects.filter(store_id=store.pk).count(),1)

    def test_missing_verified_identity_is_denied_before_network(self):
        client = self.client_for()
        client._api_scope = Scope(self.user.pk,self.account.pk,None)
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBWriteUncertain):
                client.submit_discounts(self.changes)
            send.assert_not_called()
        self.assertFalse(WBWriteJournal.objects.exists())

    def test_definite_rejection_does_not_leave_write_hold(self):
        failure=HTTPError(WB+UPLOAD,429,"limited",{"X-Ratelimit-Retry":"30"},io.BytesIO())
        with patch("guard.wb.urlopen",side_effect=failure) as send:
            with self.assertRaises(WBApiError) as err:
                self.client_for().submit_discounts(self.changes)
            self.assertNotIsInstance(err.exception,WBWriteUncertain)
            self.assertEqual(err.exception.status,429)
            send.assert_called_once()
        self.assertFalse(WBWriteJournal.objects.exists())

    def test_budget_denial_releases_unsent_intent(self):
        price_revision()
        OwnerAPIBudgetPolicy.objects.update_or_create(pk=1,defaults={"enabled":True,"service_kopecks":0})
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBBudgetDeferred):
                self.client_for().submit_discounts(self.changes)
            send.assert_not_called()
        self.assertFalse(WBWriteJournal.objects.exists())
        self.assertFalse(MarketplaceAPIAttempt.objects.exists())

    def test_accepted_208_recovers_after_local_persistence_failure(self):
        with patch("guard.wb.urlopen",return_value=Response({"data":{"id":987,"alreadyExists":True}},status=208)) as send:
            self.assertEqual(self.client_for().submit_discounts(self.changes),987)
            send.assert_called_once()
        self.assertEqual(WBWriteJournal.objects.get().upload_id,987)
        with patch("billing.wb_write_journal.acknowledge",side_effect=DatabaseError("synthetic")):
            with self.assertRaises(WBWriteUncertain):
                _record_upload(self.account,987,self.changes,[],clear_stage=True,rules_version=0)
        self.assertFalse(Upload.objects.exists())
        self.assertEqual(WBWriteJournal.objects.get().upload_id,987)
        with patch("guard.wb.urlopen") as send:
            self.assertEqual(check_account(self.account),"write_recovered")
            send.assert_not_called()
        upload=Upload.objects.get()
        self.assertEqual((upload.upload_id,upload.status,upload.product_ids),(987,"pending",[123]))
        self.account.refresh_from_db()
        self.assertEqual(self.account.last_check_at,self.before)
        self.assertEqual(self.account.basic_staged_changes,[])
        self.assertFalse(WBWriteJournal.objects.exists())

    def test_existing_confirmed_upload_never_reset_by_duplicate_id(self):
        Upload.objects.create(account=self.account,upload_id=987,status="success",product_ids=[123])
        with patch("guard.wb.urlopen",return_value=Response({"data":{"id":987}},status=208)):
            upload_id=self.client_for().submit_discounts(self.changes)
        _record_upload(self.account,upload_id,self.changes,[],clear_stage=True,rules_version=0)
        self.assertEqual(Upload.objects.get().status,"success")
        self.assertFalse(WBWriteJournal.objects.exists())

    def test_unknown_outcome_blocks_protection_cycle_and_preserves_old_read(self):
        with patch("guard.wb.urlopen",side_effect=URLError("lost")):
            with self.assertRaises(WBWriteUncertain):
                self.client_for().submit_discounts(self.changes)
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBWriteUncertain):
                check_account(self.account)
            send.assert_not_called()
        self.account.refresh_from_db()
        self.assertEqual(self.account.last_check_at,self.before)
        self.assertFalse(Upload.objects.exists())
        self.assertTrue(has_hold(scope_for(self.account)))

    def test_journal_survives_seller_transaction_rollback(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Independent transaction requires PostgreSQL.")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                with patch("guard.wb.urlopen",return_value=Response({"data":{"id":987}})):
                    self.client_for().submit_discounts(self.changes)
                raise RuntimeError("local rollback")
        self.assertEqual(WBWriteJournal.objects.get().upload_id,987)
        self.assertFalse(Upload.objects.exists())

    def test_concurrent_intents_for_same_verified_store(self):
        if settings.MARKETPLACE_API_USAGE_ALIAS == "default":
            self.skipTest("Concurrent admission requires PostgreSQL.")
        scope=scope_for(self.account)
        def worker(n):
            try:
                begin(scope,uuid4(),{"data":[{"nmID":123,"discount":10}]})
                return True
            except JournalBlocked:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=4) as executor:
            admitted=list(executor.map(worker,range(8)))
        self.assertEqual(sum(admitted),1)
        self.assertEqual(WBWriteJournal.objects.count(),1)

    def test_owner_review_requires_confirmation_and_preserves_cooldown(self):
        scope=scope_for(self.account)
        hold=begin(scope,uuid4(),{"data":[{"nmID":123,"discount":10}]})
        owner=User.objects.create_superuser("write-journal-owner",password="test")
        staff=User.objects.create_user("write-journal-staff",password="test",is_staff=True)
        url=reverse("nosale_owner_section",args=["economics"])
        data={"_panel":"review-wb-write","operation":str(hold.operation),"confirm_review":"on"}
        self.client.force_login(staff)
        self.assertEqual(self.client.post(url,data).status_code,403)
        self.client.force_login(owner)
        self.assertEqual(self.client.post(url,{**data,"confirm_review":""}).status_code,400)
        self.assertEqual(self.client.post(url,data).status_code,400)
        WBWriteJournal.objects.filter(pk=hold.pk).update(created_at=timezone.now()-timedelta(minutes=16))
        cooldown=timezone.now()+timedelta(hours=2)
        GuardAccount.objects.filter(pk=self.account.pk).update(
            lock_until=cooldown, next_check_at=cooldown, last_error="WB HTTP 429",
        )
        self.assertEqual(self.client.post(url,data).status_code,400)
        GuardAccount.objects.filter(pk=self.account.pk).update(lock_until=None)
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.account.refresh_from_db()
        self.assertEqual(self.account.last_check_at,self.before)
        self.assertEqual(self.account.next_check_at,cooldown)
        self.assertIn("429", self.account.last_error)
        from guard.views import _scheduled_wb_due
        with patch("guard.views._account_token_type", return_value="base"):
            self.assertEqual(_scheduled_wb_due(self.account,timezone.now()),cooldown)
        self.assertEqual(self.account.basic_staged_changes,[])
        self.assertTrue(self.account.check_requested)
        self.assertEqual(self.account.rules_version,1)
        self.assertFalse(Upload.objects.exists())
        self.assertFalse(WBWriteJournal.objects.exists())
        self.assertEqual(self.client.post(url,data).status_code,400)

    def test_price_write_recovery_preserves_explicit_fields(self):
        entries = [{"nmID": 123, "price": 1490},
                   {"nmID": 456, "price": 2500, "discount": 15}]
        with patch("guard.wb.urlopen", return_value=Response({"data":{"id":987}})) as send:
            self.assertEqual(self.client_for().submit_price_changes(entries), 987)
            send.assert_called_once()
            import json
            self.assertEqual(json.loads(send.call_args.args[0].data), {"data": entries})
        self.assertEqual(WBWriteJournal.objects.get().changes, entries)
        with patch("guard.wb.urlopen") as send:
            self.assertEqual(check_account(self.account), "write_recovered")
            send.assert_not_called()
        upload = Upload.objects.get()
        self.assertEqual(upload.status, "pending")
        self.assertEqual(upload.corrected_count, 0)
        self.assertEqual(upload.change_details, [
            {"nm_id": 123, "price_after": 1490},
            {"nm_id": 456, "price_after": 2500, "after": 15},
        ])
        self.assertFalse(WBWriteJournal.objects.exists())

    def test_ambiguous_price_write_is_not_retried(self):
        with patch("guard.wb.urlopen", side_effect=URLError("lost")) as send:
            with self.assertRaises(WBWriteUncertain):
                self.client_for().submit_price_changes([{"nmID":123,"price":1490}])
            send.assert_called_once()
        hold = WBWriteJournal.objects.get()
        self.assertIsNone(hold.upload_id)
        self.assertEqual(hold.changes, [{"nmID":123,"price":1490}])
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(WBWriteUncertain):
                self.client_for().submit_discounts(self.changes)
            send.assert_not_called()

    def test_invalid_price_is_rejected_before_provider_request(self):
        with patch("guard.wb.urlopen") as send:
            with self.assertRaises(ValueError):
                self.client_for().submit_price_changes([{"nmID":123,"price":0}])
            send.assert_not_called()
        self.assertFalse(WBWriteJournal.objects.exists())

    def test_specialized_price_writes_are_non_retrying_and_endpoint_typed(self):
        for index,(path,entry) in enumerate([
            ("/api/v2/upload/task/size",{"nmID":123,"sizeID":12,"price":1490}),
            ("/api/v2/upload/task/club-discount",{"nmID":123,"clubDiscount":5}),
        ],1):
            account=self.make_account(format(100+index,"064x"))
            with patch("guard.wb.urlopen",side_effect=URLError("lost")) as send:
                with self.assertRaises(WBWriteUncertain):
                    self.client_for(account).submit_price_changes([entry])
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0].full_url,WB+path)
            self.assertEqual(WBWriteJournal.objects.get(key=account.external_store_identity).changes,[entry])
            self.assertTrue(has_hold(scope_for(account)))

    def test_calendar_write_receipt_and_ambiguous_network_never_retry(self):
        import json
        from guard.wb_price_edits import PROMO_PATH
        entries=[{"nmID":123,"promotionID":7},{"nmID":456,"promotionID":7}]
        account=self.make_account("f"*64)
        with patch("guard.wb.urlopen",return_value=Response({"data":{"uploadID":12345,"alreadyExists":False}})) as send:
            self.assertEqual(self.client_for(account).submit_price_changes(entries),12345)
            send.assert_called_once()
            request=send.call_args.args[0]
            self.assertEqual(request.full_url,"https://dp-calendar-api.wildberries.ru"+PROMO_PATH)
            self.assertEqual(json.loads(request.data),{"data":{"promotionID":7,"uploadNow":True,"nomenclatures":[123,456]}})
        hold=WBWriteJournal.objects.get(pk=account.external_store_identity)
        self.assertEqual(hold.changes,entries)
        self.assertEqual(hold.upload_id,12345)
        other=self.make_account("e"*64)
        with patch("guard.wb.urlopen",side_effect=URLError("lost")) as send:
            with self.assertRaises(WBWriteUncertain):
                self.client_for(other).submit_price_changes(entries)
            send.assert_called_once()
        hold=WBWriteJournal.objects.get(pk=other.external_store_identity)
        self.assertIsNone(hold.upload_id)
        self.assertEqual(hold.changes,entries)
