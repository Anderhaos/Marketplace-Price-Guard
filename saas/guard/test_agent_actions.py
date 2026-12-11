from datetime import timedelta
from uuid import UUID, uuid4
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from billing.models import AccessGrant, OwnerAISettings
from .agent_actions import (PRICE_ACTION, ActionUnavailable, action_definition,
                            parse_action, prepare_agent_price_proposal, set_action_consent,
                            create_price_proposal, confirm_price_proposal, cancel_price_proposal,
                            price_proposal_status)
from .manual_price_edits import EditError, confirm_preview, process_manual
from .models import GuardAccount, Product, Upload, GuardEvent, WBManualPriceEdit, SmartActionProposal
from .wb_price_edits import MAX_PRICE


class AgentActionSchemaTests(SimpleTestCase):
    def test_strict_price_and_discount(self):
        intent = parse_action(PRICE_ACTION, {"nm_ids": [1, 2], "price": 2500, "discount": 0})
        self.assertEqual((intent.nm_ids, intent.price, intent.discount), ((1, 2), 2500, 0))
        self.assertEqual(parse_action(PRICE_ACTION, {"nm_ids": [1], "discount": 15}).price, None)
        self.assertFalse(action_definition()["parameters"]["additionalProperties"])

    def test_untrusted_arguments_cannot_select_scope_or_transport(self):
        for bad in (
            {"nm_ids": [1], "price": 100, "store_id": 2},
            {"nm_ids": [1], "price": 100, "user_id": 2},
            {"nm_ids": [1], "price": 100, "url": "https://example.test"},
            {"nm_ids": [1], "price": 100, "confirmed": True},
            {"nm_ids": [1], "price": 100, "token": "secret"},
            {"nm_ids": [1, 1], "price": 100},
            {"nm_ids": [True], "price": 100},
            {"nm_ids": [1], "price": True},
            {"nm_ids": [1], "price": 100.5},
            {"nm_ids": [1], "price": MAX_PRICE + 1},
            {"nm_ids": [1], "price": None},
            {"nm_ids": [1], "discount": 100},
            {"nm_ids": [1]}, {"nm_ids": []},
        ):
            with self.subTest(bad=bad), self.assertRaises(EditError):
                parse_action(PRICE_ACTION, bad)
        with self.assertRaises(EditError):
            parse_action("arbitrary_http", {"nm_ids": [1], "price": 100})


@override_settings(NOSALE_SMART_ACTION_PROPOSALS_READY=True, SAAS_ACCESS_ENFORCED=True)
class AgentProposalTests(TestCase):
    def setUp(self):
        self.seller = User.objects.create_user(username="smart-seller")
        self.other = User.objects.create_user(username="other-seller")
        self.store = GuardAccount.objects.create(user=self.seller, default_allowed_discount=20)
        self.foreign = GuardAccount.objects.create(user=self.other)
        self.product = Product.objects.create(account=self.store, nm_id=101, price=2000,
                                              current_discount=5, title="untrusted product title")
        Product.objects.create(account=self.foreign, nm_id=999, price=500)
        self.grant = AccessGrant.objects.create(user=self.seller, source="admin", source_ref="agent-test",
            plan="smart", starts_at=timezone.now()-timedelta(days=1), ends_at=timezone.now()+timedelta(days=1))
        OwnerAISettings.objects.create(ai_enabled=True, gateway_model_id="test", monthly_budget_kopeks=100)
        set_action_consent(user_id=self.seller.pk, store_id=self.store.pk, enabled=True)

    def propose(self, **overrides):
        params = dict(user_id=self.seller.pk, store_id=self.store.pk, name=PRICE_ACTION,
                      arguments={"nm_ids": [101], "price": 2500, "discount": 15})
        return prepare_agent_price_proposal(**(params | overrides))

    @patch("guard.manual_price_edits.wb_write_journal.has_hold", return_value=False)
    @patch("guard.manual_price_edits.can_edit", return_value=True)
    @patch("guard.wb.urlopen")
    def test_real_preview_no_network_no_queue_and_private_token(self, net, can_edit, hold):
        proposal = self.propose()
        result = proposal.public_summary()
        self.assertEqual(result["state"], "proposal")
        self.assertTrue(result["requires_confirmation"])
        self.assertEqual(result["items"][0]["before_price"], 2000)
        self.assertEqual(result["items"][0]["target_price"], 2500)
        self.assertEqual(result["items"][0]["target_discount"], 15)
        self.assertNotIn(proposal.approval_token, str(result))
        self.assertNotIn(proposal.approval_token, repr(proposal))
        self.assertNotIn("untrusted product title", str(result))
        self.assertFalse(WBManualPriceEdit.objects.exists())
        self.store.refresh_from_db()
        self.assertFalse(self.store.check_requested)
        net.assert_not_called()

    def test_foreign_store_and_sku_are_denied(self):
        with self.assertRaises(ActionUnavailable):
            self.propose(store_id=self.foreign.pk)
        with self.assertRaises(EditError):
            self.propose(arguments={"nm_ids": [999], "price": 2500})

    def test_revoked_standard_and_inactive_are_denied(self):
        self.grant.plan = "standard"
        self.grant.save(update_fields=["plan"])
        with self.assertRaises(ActionUnavailable):
            self.propose()
        self.grant.plan = "smart"
        self.grant.revoked_at = timezone.now()
        self.grant.save(update_fields=["plan", "revoked_at"])
        with self.assertRaises(ActionUnavailable):
            self.propose()
        self.grant.revoked_at = None
        self.grant.save(update_fields=["revoked_at"])
        self.seller.is_active = False
        self.seller.save(update_fields=["is_active"])
        with self.assertRaises(ActionUnavailable):
            self.propose()

    def test_stale_data_and_owner_disabled(self):
        Product.objects.filter(pk=self.product.pk).update(checked_at=timezone.now()-timedelta(hours=1))
        with self.assertRaises(EditError):
            self.propose()
        OwnerAISettings.objects.filter(pk=1).update(ai_enabled=False)
        with self.assertRaises(ActionUnavailable):
            self.propose()

    @override_settings(NOSALE_SMART_ACTION_PROPOSALS_READY=False)
    def test_default_fence(self):
        with self.assertRaises(ActionUnavailable):
            self.propose()

    @patch("guard.manual_price_edits.wb_write_journal.has_hold", return_value=False)
    @patch("guard.manual_price_edits.can_edit", return_value=True)
    def test_existing_price_floor_and_discount_limit(self, can_edit, hold):
        with self.assertRaises(EditError):
            self.propose(arguments={"nm_ids": [101], "discount": 21})
        Product.objects.filter(pk=self.product.pk).update(price_floor_rub=1800)
        with self.assertRaises(EditError):
            self.propose(arguments={"nm_ids": [101], "price": 1500})


@override_settings(NOSALE_SMART_ACTION_PROPOSALS_READY=True, SAAS_ACCESS_ENFORCED=True)
class AgentExecutionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="smart-execution")
        self.other = User.objects.create_user(username="other-execution")
        self.account = GuardAccount.objects.create(user=self.user, default_allowed_discount=20)
        self.product = Product.objects.create(account=self.account, nm_id=101, price=2000, current_discount=5)
        self.grant = AccessGrant.objects.create(user=self.user, source="admin", source_ref="execution-test",
            plan="smart", starts_at=timezone.now()-timedelta(days=1), ends_at=timezone.now()+timedelta(days=1))
        OwnerAISettings.objects.create(ai_enabled=True, gateway_model_id="test", monthly_budget_kopeks=100)
        self.scope = {"user_id": self.user.pk, "store_id": self.account.pk}
        self.args = {"nm_ids": [101], "price": 2500, "discount": 15}
        self.schedule = lambda account, now: now
        for target in ("guard.manual_price_edits.can_edit",):
            p = patch(target, return_value=True)
            p.start()
            self.addCleanup(p.stop)
        p = patch("guard.manual_price_edits.wb_write_journal.has_hold", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def create(self, request_id=None, **changes):
        return create_price_proposal(**self.scope, request_id=request_id or uuid4(),
            name=PRICE_ACTION, arguments=self.args | changes)

    def consent(self, enabled=True):
        return set_action_consent(**self.scope, enabled=enabled)

    def approve(self, pid, confirmed=True):
        return confirm_price_proposal(**self.scope, proposal_id=pid, confirmed=confirmed, schedule=self.schedule)

    def test_consent_idempotency_immutable_preview_and_manual_bypass(self):
        with self.assertRaises(ActionUnavailable):
            self.create()
        self.consent()
        key = uuid4()
        p = self.create(key)
        pid = UUID(p["id"])
        self.assertEqual(self.create(key), p)
        with self.assertRaises(EditError):
            self.create(key, price=2600)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        saved = SmartActionProposal.objects.get(pk=pid)
        self.assertNotIn(saved.preview_token, str(p))
        with self.assertRaises(EditError):
            confirm_preview(self.account, saved.preview_token, self.schedule)
        with self.assertRaises(EditError):
            self.approve(pid, confirmed=False)
        self.assertEqual(self.approve(pid)["state"], "queued")
        self.assertEqual(self.approve(pid)["state"], "queued")
        self.assertEqual(WBManualPriceEdit.objects.count(), 1)
        self.assertEqual(WBManualPriceEdit.objects.get(pk=pid).rows[0]["target_price"], 2500)
        saved.refresh_from_db()
        self.assertEqual(saved.preview_token, "")
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, 2000)

    def test_expiry_changed_price_and_consent_revision(self):
        self.consent()
        pid = UUID(self.create()["id"])
        Product.objects.filter(pk=self.product.pk).update(price=2100)
        with self.assertRaises(EditError):
            self.approve(pid)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        pid = UUID(self.create()["id"])
        SmartActionProposal.objects.filter(pk=pid).update(expires_at=timezone.now()-timedelta(seconds=1))
        with self.assertRaises(EditError):
            self.approve(pid)
        pid = UUID(self.create()["id"])
        self.consent(False)
        self.consent()
        with self.assertRaises(EditError):
            self.approve(pid)

    def test_revocation_after_queue_blocks_provider_and_allows_cancellation(self):
        self.consent()
        pid = UUID(self.create()["id"])
        self.approve(pid)
        self.consent(False)
        mock = Mock()
        self.account.refresh_from_db()
        self.assertEqual(process_manual(self.account, mock, token="unused"), "manual_edit_done")
        self.assertEqual(price_proposal_status(**self.scope, proposal_id=pid)["state"], "failed")
        mock.get_products_by_ids.assert_not_called()
        mock.submit_price_changes.assert_not_called()
        self.consent()
        pid = UUID(self.create()["id"])
        self.approve(pid)
        self.consent(False)
        self.assertEqual(cancel_price_proposal(**self.scope, proposal_id=pid)["state"], "cancelled")

    def test_deleted_proposal_cannot_downgrade_signed_preview_or_queued_job(self):
        self.consent()
        pid=UUID(self.create()["id"])
        saved=SmartActionProposal.objects.get(pk=pid)
        private_token=saved.preview_token
        saved.delete()
        with self.assertRaises(EditError):
            confirm_preview(self.account,private_token,self.schedule)
        self.assertFalse(WBManualPriceEdit.objects.exists())
        pid=UUID(self.create()["id"])
        self.approve(pid)
        job=WBManualPriceEdit.objects.get(pk=pid)
        self.assertTrue(job.agent_origin)
        SmartActionProposal.objects.filter(pk=pid).delete()
        provider=Mock()
        self.account.refresh_from_db()
        self.assertEqual(process_manual(self.account,provider,token="synthetic"),"manual_edit_done")
        provider.get_products_by_ids.assert_not_called()
        provider.submit_price_changes.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.state,"failed")

    @patch("guard.manual_price_edits.guard_is_permitted",return_value=True)
    def test_deleted_proposal_after_send_preserves_readback(self,permitted):
        from .test_manual_price_edits import facts
        self.consent()
        pid=UUID(self.create()["id"])
        self.approve(pid)
        provider=Mock()
        provider.get_products_by_ids.return_value=[facts(101,2000,5)]
        provider.submit_price_changes.return_value=988
        self.account.refresh_from_db()
        self.assertEqual(process_manual(self.account,provider,token="synthetic"),"manual_edit_pending")
        self.assertEqual(process_manual(self.account,provider,token="synthetic"),"manual_edit_pending")
        SmartActionProposal.objects.filter(pk=pid).delete()
        Upload.objects.filter(account=self.account,upload_id=988).update(status="success")
        provider.get_products_by_ids.return_value=[facts(101,2500,15)]
        self.assertEqual(process_manual(self.account,provider,token="synthetic"),"manual_edit_done")
        self.assertEqual(WBManualPriceEdit.objects.get(pk=pid).state,"confirmed")
        provider.submit_price_changes.assert_called_once()

    def test_origin_backfill_preserves_manual_job(self):
        from importlib import import_module
        from django.apps import apps
        from django.db import connection
        from .manual_price_edits import prepare_preview
        self.consent()
        pid=UUID(self.create()["id"])
        self.approve(pid)
        WBManualPriceEdit.objects.filter(pk=pid).update(state="failed",agent_origin=False)
        token,_=prepare_preview(self.account,[101],2400,None)
        ordinary,_=confirm_preview(self.account,token,self.schedule)
        self.assertFalse(ordinary.agent_origin)
        migration=import_module("guard.migrations.0052_manual_price_agent_origin")
        class Schema:
            pass
        schema=Schema()
        schema.connection=connection
        migration.backfill(apps,schema)
        self.assertTrue(WBManualPriceEdit.objects.get(pk=pid).agent_origin)
        self.assertFalse(WBManualPriceEdit.objects.get(pk=ordinary.pk).agent_origin)

    def test_other_seller_and_policy_change(self):
        self.consent()
        pid = UUID(self.create()["id"])
        foreign = dict(user_id=self.other.pk, store_id=self.account.pk, proposal_id=pid)
        with self.assertRaises(ActionUnavailable):
            price_proposal_status(**foreign)
        with self.assertRaises(ActionUnavailable):
            cancel_price_proposal(**foreign)
        policy = OwnerAISettings.objects.get(pk=1)
        policy.smart_questions_per_day = 3
        policy.save()
        with self.assertRaises(EditError):
            self.approve(pid)
        self.assertFalse(WBManualPriceEdit.objects.exists())


    @patch("guard.manual_price_edits.guard_is_permitted", return_value=True)
    def test_confirmed_worker_readback_and_audit(self, permitted):
        from .test_manual_price_edits import facts
        self.consent()
        pid = UUID(self.create()["id"])
        self.assertEqual(self.approve(pid)["state"], "queued")
        provider = Mock()
        provider.get_products_by_ids.return_value = [facts(101, 2000, 5)]
        provider.submit_price_changes.return_value = 987
        self.account.refresh_from_db()
        self.assertEqual(process_manual(self.account, provider, token="synthetic"), "manual_edit_pending")
        self.assertEqual(price_proposal_status(**self.scope, proposal_id=pid)["state"], "ready")
        provider.submit_price_changes.assert_not_called()
        self.assertEqual(process_manual(self.account, provider, token="synthetic"), "manual_edit_pending")
        self.assertEqual(price_proposal_status(**self.scope, proposal_id=pid)["state"], "submitted")
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, 2000)
        self.assertEqual(process_manual(self.account, provider, token="synthetic"), "manual_edit_pending")
        Upload.objects.filter(account=self.account, upload_id=987).update(status="success")
        provider.get_products_by_ids.return_value = [facts(101, 2500, 15)]
        self.assertEqual(process_manual(self.account, provider, token="synthetic"), "manual_edit_done")
        result = price_proposal_status(**self.scope, proposal_id=pid)
        self.assertEqual(result["state"], "confirmed")
        self.assertTrue(result["results"][0]["matched"])
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, 2500)
        self.assertEqual(self.product.current_discount, 15)
        self.assertEqual(provider.submit_price_changes.call_count, 1)
        self.assertTrue(GuardEvent.objects.filter(account=self.account, details__smart_proposal_id=str(pid)).exists())

    def test_revoke_after_verified_preflight_prevents_write(self):
        from .test_manual_price_edits import facts
        self.consent()
        pid = UUID(self.create()["id"])
        self.approve(pid)
        provider = Mock()
        provider.get_products_by_ids.return_value = [facts(101, 2000, 5)]
        self.account.refresh_from_db()
        self.assertEqual(process_manual(self.account, provider, token="synthetic"), "manual_edit_pending")
        self.assertEqual(price_proposal_status(**self.scope, proposal_id=pid)["state"], "ready")
        self.consent(False)
        self.assertEqual(process_manual(self.account, provider, token="synthetic"), "manual_edit_done")
        self.assertEqual(price_proposal_status(**self.scope, proposal_id=pid)["state"], "failed")
        provider.submit_price_changes.assert_not_called()
