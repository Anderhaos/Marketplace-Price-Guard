from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

from .shared_resource_forecast import allocate_packages, service_forecast
from .test_resource_forecast import ResourceForecastTests
from guard.models import GuardAccount, Product


def package(units, size=1000, price=77, name="price"):
    return dict(package=name, units=units, size=size, price_kopecks=price,
                cost_kopecks=((units+size-1)//size)*price)


class SharedAllocationTests(SimpleTestCase):
    def test_rounding_once_and_exact_integer_allocation(self):
        r = allocate_packages({1:[package(100)],2:[package(200)],3:[package(300)]})
        self.assertEqual(r["known_pooled_kopecks"],77)
        self.assertEqual(r["standalone_kopecks"],231)
        self.assertEqual(r["rounding_difference_kopecks"],154)
        self.assertEqual(r["allocated"],{1:13,2:26,3:38})
        self.assertEqual(sum(r["allocated"].values()),77)

    def test_zero_ties_and_large_scale(self):
        r = allocate_packages({3:[package(1,price=1)],1:[package(1,price=1)],
                               2:[package(0,price=1)]})
        self.assertEqual(r["allocated"],{1:1,2:0,3:0})
        r = allocate_packages({i:[package(n)] for i,n in enumerate(
            [50,100,500,1000,10000]*200,1)})
        self.assertEqual(sum(r["allocated"].values()),r["known_pooled_kopecks"])
        self.assertLessEqual(r["known_pooled_kopecks"],r["standalone_kopecks"])

    def test_inconsistent_terms_and_wrong_subtotal_rejected(self):
        with self.assertRaises(ValueError):
            allocate_packages({1:[package(1)],2:[package(1,price=78)]})
        with self.assertRaises(ValueError):
            allocate_packages({1:[dict(package(1),cost_kopecks=0)]})
        with self.assertRaises(ValueError):
            allocate_packages({1:[package(1),package(2)]})


class SharedServiceTests(ResourceForecastTests):
    # Reuse the real catalogue setup and existing forecasting regressions.
    def test_shared_real_catalogues_and_no_cross_tenant_receipt_leak(self):
        second=GuardAccount.objects.create(user=self.other,marketplace="wb",interval_minutes=60,
            token_ciphertext="fixture",external_store_identity="b"*64,initial_sync_completed_at=self.now)
        Product.objects.create(account=second,nm_id=10001)
        self.receipt(2,100,customer_id=self.other.pk,provider_store_key=self.store.external_store_identity)
        r=service_forecast(now=self.now)
        self.assertEqual(r["wb_customers"],2)
        self.assertEqual(r["wb_stores"],2)
        self.assertTrue(r["wb_projection_complete"])
        self.assertIsNone(r["full_cost_kopecks"])
        self.assertFalse(r["provider_settlement_verified"])
        self.assertEqual(sum(x["known_allocation_kopecks"] for x in r["customers"]),
                         r["known_pooled_kopecks"])
        self.assertGreater(r["rounding_difference_kopecks"],0)
        self.assertEqual({x["package"]:x["units"] for x in r["packages"]}["price"],72720)

    def test_incomplete_client_and_mixed_market_are_visible(self):
        GuardAccount.objects.create(user=self.other,marketplace="wb",token_ciphertext="fixture")
        GuardAccount.objects.create(user=self.user,marketplace="ozon",token_ciphertext="fixture",
            external_store_identity="c"*64,initial_sync_completed_at=self.now)
        self.receipt(2,None,status=200,estimated_max_units=None)
        r=service_forecast(now=self.now)
        self.assertFalse(r["wb_projection_complete"])
        self.assertIsNone(r["full_cost_kopecks"])
        rows={x["customer_id"]:x for x in r["customers"]}
        self.assertEqual(rows[self.other.pk]["blocker"],"catalogue_unknown")
        self.assertIsNone(rows[self.other.pk]["known_allocation_kopecks"])
        self.assertTrue(rows[self.user.pk]["other_marketplace"])
        self.assertTrue(rows[self.user.pk]["unknown_methods"])

    def test_truncation_no_partial_total_and_cli_read_only(self):
        with patch("billing.shared_resource_forecast.MAX_CONNECTED_STORES",0):
            r=service_forecast(now=self.now)
        self.assertTrue(r["truncated"])
        self.assertIsNone(r["known_pooled_kopecks"])
        with patch("guard.wb.WBClient") as wb:
            out=StringIO()
            call_command("nosale_wb_shared_forecast",stdout=out)
            self.assertIn('"provider_settlement_verified": false',out.getvalue())
            wb.assert_not_called()
