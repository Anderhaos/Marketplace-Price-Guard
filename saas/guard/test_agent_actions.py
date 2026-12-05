from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from billing.models import AccessGrant, OwnerAISettings
from .agent_actions import (PRICE_ACTION, ActionUnavailable, action_definition,
                            parse_action, prepare_agent_price_proposal)
from .manual_price_edits import EditError
from .models import GuardAccount, Product, WBManualPriceEdit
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
