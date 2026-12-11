from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import GuardAccount, Product, Upload
from .monitor import check_account
from .test_onboarding_trial import token_for
from .wb_price_floor import snapshot_price_facts, effective_ceiling, floor_state, target_meets_floor, club_range


def goods(nm=123, price=1000, discount=20, editable=False):
    return {"nmID":nm,"currencyIsoCode4217":"RUB","editableSizePrice":editable,
            "discount":discount,"clubDiscount":5,"sizes":[
                {"sizeID":11,"techSizeName":"M","price":price,
                 "discountedPrice":str(Decimal(price)*(100-discount)/100),
                 "clubDiscountedPrice":str(Decimal(price)*(100-discount)*95/10000)}]}


class FloorMathTests(SimpleTestCase):
    def test_floor_rounds_conservatively_and_never_raises_base(self):
        facts=snapshot_price_facts(goods())
        self.assertEqual(effective_ceiling(25,875,facts),12)
        self.assertEqual(effective_ceiling(5,875,facts),5)
        self.assertEqual(effective_ceiling(25,1100,facts),0)
        self.assertEqual(floor_state(1100,facts),"base_below")
        self.assertEqual(floor_state(875,facts),"below")
        self.assertEqual(floor_state(800,facts),"met")
        self.assertFalse(target_meets_floor(1000,13,875))
        self.assertTrue(target_meets_floor(1000,12,875))
        self.assertEqual(club_range(facts),(Decimal("760.00"),Decimal("760.00")))

    def test_unknown_sizes_and_currency_preserve_existing_percentage_limit(self):
        for row in [goods(editable=True),dict(goods(),currencyIsoCode4217="KZT"),
                    dict(goods(),editableSizePrice=None),dict(goods(),sizes=[]),
                    dict(goods(),sizes=[{"price":1000,"discountedPrice":800},None]),
                    dict(goods(),sizes=[{"price":1000,"discountedPrice":800},{"price":1200,"discountedPrice":960}])]:
            with self.subTest(row=row):
                facts=snapshot_price_facts(row)
                self.assertEqual(effective_ceiling(25,875,facts),25)
                self.assertEqual(floor_state(875,facts),"unknown")
        self.assertEqual(effective_ceiling(25,875,None),25)
        self.assertEqual(floor_state(875,None),"unknown")
        self.assertEqual(floor_state(None,None),"unset")

    def test_curated_sizes_do_not_persist_raw_fields(self):
        row=goods()
        row["sizes"][0]["ignored"]="secret fixture"
        row["sizes"].append({"sizeID":12,"techSizeName":"L","price":1000,"discountedPrice":800,
                             "clubDiscountedPrice":760})
        facts=snapshot_price_facts(row)
        self.assertTrue(facts["complete"])
        self.assertEqual(len(facts["sizes"]),2)
        self.assertNotIn("ignored",facts["sizes"][0])
        self.assertEqual(facts["sizes"][1]["size_id"],12)


@override_settings(SAAS_ACCESS_ENFORCED=False, SAAS_PIN_AUTH_ENABLED=False,
                   SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False,
                   SAAS_WB_SHARED_PRICE_GATE_READY=False)
class WBPriceFloorTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user("floor-seller",password="test")
        self.account=GuardAccount.objects.create(user=self.user,marketplace="wb",token_ciphertext="synthetic",
            default_allowed_discount=25,enabled=True,initial_sync_completed_at=timezone.now(),
            last_check_at=timezone.now()-timedelta(minutes=30))
        self.product=Product.objects.create(account=self.account,nm_id=123,price=1000,current_discount=20,
            discounted_price=800,price_floor_rub=875)
        self.token=token_for(kind=1)
        self.wb=Mock()
        self.wb.get_product_cards.return_value=[]
        self.wb.get_product_card_page.return_value=([],None)
        self.wb.get_products.return_value=[goods()]
        self.wb.get_product_page.return_value=([goods()],None)
        self.wb.submit_discounts.return_value=987
        self.client.force_login(self.user)
        for target in ("guard.monitor.decrypt_token","guard.views.decrypt_token"):
            p=patch(target,return_value=self.token)
            p.start()
            self.addCleanup(p.stop)

    def cycle(self):
        self.account.refresh_from_db()
        with patch("guard.monitor.WBClient",return_value=self.wb):
            return check_account(self.account)

    def test_legacy_monitor_stages_floor_and_sends_only_discount(self):
        self.assertEqual(self.cycle(),"basic_staged")
        self.account.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.account.basic_staged_changes,[[123,12]])
        self.assertEqual(self.product.price_floor_rub,875)
        self.assertEqual(self.product.effective_discount,12)
        self.assertEqual(self.product.floor_state,"below")
        self.assertEqual(self.cycle(),"waiting_upload")
        self.wb.submit_discounts.assert_called_once_with([(123,12)])
        self.wb.submit_price_changes.assert_not_called()

    @override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=True)
    def test_resumable_monitor_stages_floor_and_retains_rule(self):
        self.assertEqual(self.cycle(),"basic_scan_staged")
        self.account.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.account.basic_staged_changes,[[123,12]])
        self.assertEqual(self.product.price_floor_rub,875)
        self.assertEqual(self.product.effective_discount,12)
        self.assertEqual(self.cycle(),"waiting_upload")
        self.wb.submit_discounts.assert_called_once_with([(123,12)])
        self.wb.submit_price_changes.assert_not_called()

    def test_rule_change_invalidates_staged_discount(self):
        self.assertEqual(self.cycle(),"basic_staged")
        response=self.client.post(reverse("wb_price_floor",args=[123]),{
            "store_id":self.account.pk,"price_floor_rub":"950"})
        self.assertEqual(response.status_code,302)
        self.account.refresh_from_db()
        self.assertEqual(self.account.rules_version,1)
        self.assertEqual(self.cycle(),"basic_stale")
        self.wb.submit_discounts.assert_not_called()
        self.assertEqual(self.cycle(),"basic_staged")
        self.account.refresh_from_db()
        self.assertEqual(self.account.basic_staged_changes,[[123,5]])

    def test_foreign_store_and_missing_value_do_not_mutate(self):
        other=User.objects.create_user("floor-other",password="test")
        foreign=GuardAccount.objects.create(user=other,marketplace="wb")
        url=reverse("wb_price_floor",args=[123])
        self.assertEqual(self.client.post(url,{"store_id":foreign.pk,"price_floor_rub":"1000"}).status_code,404)
        self.assertEqual(self.client.post(url,{"store_id":self.account.pk}).status_code,302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price_floor_rub,875)

    @override_settings(SAAS_WB_READ_ONLY=True)
    def test_readonly_floor_save_and_clear_no_provider_intent(self):
        url=reverse("wb_price_floor",args=[123])
        self.assertEqual(self.client.post(url,{"store_id":self.account.pk,"price_floor_rub":"950"}).status_code,302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price_floor_rub,950)
        self.assertEqual(self.client.post(url,{"store_id":self.account.pk,"price_floor_rub":""}).status_code,302)
        self.product.refresh_from_db()
        self.account.refresh_from_db()
        self.assertIsNone(self.product.price_floor_rub)
        self.assertFalse(self.account.check_requested)
        self.assertFalse(Upload.objects.exists())
        self.wb.submit_discounts.assert_not_called()
