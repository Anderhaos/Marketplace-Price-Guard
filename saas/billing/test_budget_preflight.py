from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from .api_budget import month_start
from .budget_preflight import opening_report
from .models import MarketplaceAPIAttempt, OwnerAPIBudgetPolicy
from .release_readiness import release_report


class BudgetOpeningTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.policy, _ = OwnerAPIBudgetPolicy.objects.update_or_create(pk=1, defaults={
            "enabled": True, "service_kopecks": 1000, "customer_kopecks": 500,
            "store_kopecks": 400})

    def receipt(self, **kw):
        fields = dict(request_id=uuid4(), started_at=self.now, marketplace="wb",
            method="GET", endpoint="discounts-prices-api:/api/v2/list/goods/filter",
            customer_id=1, store_id=1, provider_store_key="a"*64,
            classification="paid", revision_id=1, package="price", package_size=1000,
            package_price_kopecks=77, units=1, estimated_max_units=1000,
            status=200, outcome="ok", budget_exposure_kopecks=77)
        fields.update(kw)
        return MarketplaceAPIAttempt.objects.create(**fields)

    def report(self):
        return opening_report(self.policy, now=self.now)

    def test_existing_unreserved_cost_not_ignored_and_scope_aggregation(self):
        self.receipt()
        self.receipt(store_id=2, budget_exposure_kopecks=None)
        self.receipt(customer_id=2, store_id=3, provider_store_key="b"*64)
        self.receipt(marketplace="ozon", units=100000)
        self.receipt(started_at=month_start(self.now)-timedelta(seconds=1))
        self.receipt(started_at=self.now+timedelta(seconds=1))
        r = self.report()
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(r["known_upper_kopecks"], 231)
        self.assertEqual(r["hard_reserved_kopecks"], 154)
        self.assertEqual(r["unreserved_upper_kopecks"], 77)
        self.assertEqual(r["peak_customer_kopecks"], 154)
        self.assertEqual(r["peak_store_kopecks"], 154)
        self.assertTrue(r["local_evidence_complete"])
        self.assertFalse(r["runtime_counter_covered"])
        self.assertFalse(r["ready_local"])

    def test_pending_unknown_and_overrun_cannot_pass(self):
        self.receipt(status=None, units=None, outcome="transport_unknown", estimated_max_units=2000)
        self.receipt(status=200, units=None, estimated_max_units=None, budget_exposure_kopecks=None)
        self.receipt(units=1001)
        self.receipt(classification="unknown", revision_id=None, budget_exposure_kopecks=None)
        self.receipt(provider_store_key="")
        self.receipt(started_at=month_start(self.now)-timedelta(seconds=1), status=None, units=None)
        r = self.report()
        self.assertEqual(r["known_upper_kopecks"], 462)
        self.assertEqual(r["carryover_attempts"], 1)
        self.assertEqual(r["carryover_upper_kopecks"], 77)
        self.assertEqual(r["unknown_attempts"], 3)
        self.assertEqual(r["unattributed_attempts"], 1)
        self.assertEqual(r["underreserved_attempts"], 2)
        self.assertEqual(r["prior_open_attempts"], 1)
        self.assertFalse(r["ready_local"])

    def test_non_billable_failures_and_free_not_expense(self):
        self.receipt(classification="unknown", status=429, units=0, budget_exposure_kopecks=None,
                     provider_store_key="")
        self.receipt(classification="free", units=None, budget_exposure_kopecks=None)
        self.receipt()
        r = self.report()
        self.assertEqual(r["known_upper_kopecks"], 77)
        self.assertTrue(r["ready_local"])
        self.assertFalse(r["activation_authorized"])
        self.assertFalse(r["provider_settlement_verified"])
        self.policy.store_kopecks = 77
        self.assertEqual(self.report()["exhausted_scopes"], ["store"])
        self.assertFalse(self.report()["ready_local"])

    def test_report_and_release_diagnostic_never_mutate_or_call_network(self):
        self.receipt(budget_exposure_kopecks=None)
        with patch("guard.wb.WBClient") as wb, patch("billing.tochka.get_tochka_operation") as bank:
            before = list(MarketplaceAPIAttempt.objects.values())
            out = StringIO()
            call_command("nosale_wb_budget_preflight", stdout=out)
            with self.assertRaises(CommandError):
                call_command("nosale_wb_budget_preflight", "--require-local-ready", stdout=StringIO())
            check = next(c for c in release_report(now=self.now)["checks"] if c["id"] == "wb_budget_rollout")
            self.assertFalse(check["ok"])
            self.assertIn("unreserved_attempts=1", check["evidence"])
            self.assertEqual(before, list(MarketplaceAPIAttempt.objects.values()))
            wb.assert_not_called()
            bank.assert_not_called()

    def test_bounded_report_cannot_pass_when_truncated(self):
        self.receipt()
        self.receipt()
        with patch("billing.budget_preflight.MAX_ROWS", 1):
            r = self.report()
        self.assertTrue(r["truncated"])
        self.assertFalse(r["ready_local"])
