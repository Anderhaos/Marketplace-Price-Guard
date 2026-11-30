"""NoSale must never advertise a globally disabled paid capability."""

from django.test import TestCase, override_settings

from billing.access import capabilities_for_plan
from billing.models import OwnerTariffOffer
from billing.plans import tariff_offers


class TariffPresentationRegressionTests(TestCase):
    def setUp(self):
        standard = [
            "discount_guard", "notifications", "activity_history",
            "promotion_audit", "finance_audit",
        ]
        smart = standard + ["store_advice", "ai_advice"]
        OwnerTariffOffer.objects.create(
            slug="standard", name="Standard", price_kopeks=59900,
            enabled=True, features=standard,
        )
        OwnerTariffOffer.objects.create(
            slug="smart", name="Smart", price_kopeks=99000,
            enabled=True, features=smart,
        )

    @override_settings(NOSALE_WB_FINANCE_ENABLED=False, TOCHKA_BILLING_ENABLED=True)
    def test_globally_disabled_finance_is_not_advertised_as_paid_feature(self):
        offers = {offer["slug"]: offer for offer in tariff_offers()}
        for slug, amount in (("standard", 59900), ("smart", 99000)):
            offer = offers[slug]
            self.assertNotIn("Финансовая аналитика Wildberries", offer["feature_labels"])
            self.assertEqual(offer["price_kopeks"], amount)
            self.assertTrue(offer["can_buy"])
            self.assertIn("Автоматическая защита скидок WB", offer["feature_labels"])
            # Hiding a marketing claim must never silently rewrite owner grants.
            self.assertIn("finance_audit", capabilities_for_plan(slug))

    @override_settings(NOSALE_WB_FINANCE_ENABLED=True, TOCHKA_BILLING_ENABLED=True)
    def test_enabled_finance_still_appears_when_owner_grants_it(self):
        offers = {offer["slug"]: offer for offer in tariff_offers()}
        for slug in ("standard", "smart"):
            self.assertIn("Финансовая аналитика Wildberries", offers[slug]["feature_labels"])
