from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from billing.models import AccessGrant, OwnerOperationsSettings
from .models import GuardAccount, GuardEvent, OzonProduct
from .ozon import OzonAPIError, OzonGuardClient, GUARD_REQUIRED_METHODS, seal_ozon_credentials
from .ozon_guard import apply_ozon_protection, plan_price_update
from .test_ozon_integration import FERNET_KEY, KEY


@override_settings(SAAS_OZON_NETWORK_ENABLED=True, SAAS_WB_NETWORK_ENABLED=False,
                   SAAS_PIN_AUTH_ENABLED=False, SAAS_ACCESS_ENFORCED=True,
                   TOKEN_ENCRYPTION_KEY=FERNET_KEY, SECURE_SSL_REDIRECT=False)
class OzonGuardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("guard-ozon@example.test")
        AccessGrant.objects.create(user=self.user, source="admin", source_ref="test-ozon",
                                   ends_at=timezone.now()+timedelta(days=2))
        self.policy, _ = OwnerOperationsSettings.objects.update_or_create(pk=1,
            defaults={"guard_checks_enabled": True, "ozon_writes_enabled": False})
        self.account = GuardAccount.objects.create(user=self.user, marketplace="ozon", name="Ozon",
            token_ciphertext=seal_ozon_credentials("123", KEY), initial_sync_completed_at=timezone.now(),
            default_allowed_discount=13, enabled=False)
        self.p = OzonProduct.objects.create(account=self.account, product_id=11, offer_id="SKU",
            seller_price=D("1000"), marketing_price=D("800"), min_price=D("600"),
            old_price=D("1200"), currency="RUB", active=True)
        self.client.force_login(self.user)
        self.client.post(reverse("select_store", args=[self.account.pk]))

    def save_limit(self, **kw):
        return self.client.post(reverse("ozon_dashboard"), {
            "store_id": self.account.pk, "action":"save_limit", "default_allowed_discount":13,
            "confirm_reference":"1", **kw})

    def test_shared_dashboard_and_fixed_reference(self):
        page = self.client.get(reverse("ozon_dashboard"))
        self.assertTemplateUsed(page, "guard/dashboard.html")
        self.assertContains(page, 'name="default_allowed_discount"')
        self.assertContains(page, 'name="no_discount"')
        self.assertContains(page, 'name="enabled"')
        snap = page.context["reference_snapshot"]
        self.p.seller_price = D("900")
        self.p.save()
        self.save_limit(reference_snapshot=snap)
        self.p.refresh_from_db()
        self.assertIsNone(self.p.reference_price)
        snap = self.client.get(reverse("ozon_dashboard")).context["reference_snapshot"]
        self.save_limit(reference_snapshot=snap)
        self.p.refresh_from_db()
        self.assertEqual(self.p.reference_price, D("900"))
        self.assertEqual(self.p.effective_floor, D("783"))
        self.p.seller_price = D("700")
        self.p.save()
        self.save_limit(reference_snapshot=snap, default_allowed_discount=10)
        self.p.refresh_from_db()
        self.assertEqual(self.p.reference_price, D("900"))
        self.assertEqual(self.p.effective_floor, D("810"))
        self.account.refresh_from_db()
        self.assertFalse(self.account.apply_all_requested)

    def test_override_zero_reset_and_rebase(self):
        url = reverse("ozon_product_rule", args=[11])
        self.client.post(url, {"store_id": self.account.pk, "no_discount":"on",
            "confirm_reference":"1","reference_price_seen":"1000","reference_currency_seen":"RUB"})
        self.p.refresh_from_db()
        self.assertEqual(self.p.allowed_discount_override, 0)
        self.assertEqual(self.p.effective_floor, D("1000"))
        self.client.post(url, {"store_id":self.account.pk,"allowed_discount":""})
        self.p.refresh_from_db()
        self.assertIsNone(self.p.allowed_discount_override)
        self.p.seller_price = D("1200")
        self.p.protected_floor = D("900")
        self.p.save()
        self.client.post(reverse("ozon_rebase", args=[11]), {"store_id":self.account.pk,
            "confirm_reference":"1","reference_price_seen":"1200","reference_currency_seen":"RUB"})
        self.p.refresh_from_db()
        self.assertEqual(self.p.reference_price,D("1200"))
        self.assertEqual(self.p.protected_floor,D("900"))
        self.assertEqual(self.client.post(url, {"store_id":99999,"allowed_discount":0}).status_code,404)

    def arm(self):
        self.p.reference_price = D("1000")
        self.p.reference_currency = "RUB"
        self.p.save()
        self.account.enabled = True
        self.account.ozon_write_capable = True
        self.account.save()
        self.policy.ozon_writes_enabled = True
        self.policy.save()

    def observed(self, price="800", promo="750", minimum="600"):
        return {11: {"seller_price":D(price),"marketing_price":D(promo),
                     "min_price":D(minimum),"old_price":D("1200"),"currency":"RUB"}}

    def test_gate_off_and_revoked_permission(self):
        self.arm()
        self.policy.ozon_writes_enabled=False
        self.policy.save()
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            self.assertEqual(apply_ozon_protection(self.account),0)
            cls.assert_not_called()
        self.policy.ozon_writes_enabled=True
        self.policy.save()
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            cls.return_value.verify_permissions.return_value=False
            self.assertEqual(apply_ozon_protection(self.account),0)
            cls.return_value.update_guard_prices.assert_not_called()
        self.account.refresh_from_db()
        self.assertFalse(self.account.enabled)
        self.assertFalse(self.account.ozon_write_capable)

    def test_readback_correction_and_idempotence(self):
        self.arm()
        timer={11:(True,timezone.now()+timedelta(days=20))}
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.side_effect=[self.observed(),self.observed("870","870","870")]
            c.timer_status.return_value=timer
            c.update_guard_prices.return_value={11}
            self.assertEqual(apply_ozon_protection(self.account),1)
            c.update_guard_prices.assert_called_once_with([{"product_id":11,"currency_code":"RUB",
                "min_price":"870.00","min_price_for_auto_actions_enabled":True,"price":"870.00"}])
        self.p.refresh_from_db()
        self.assertEqual(self.p.reference_price,D("1000"))
        self.assertIsNotNone(self.p.guard_verified_until)
        self.assertEqual(GuardEvent.objects.filter(account=self.account,kind="ozon_corrected").count(),1)
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.return_value=self.observed("870","870","870")
            c.timer_status.return_value=timer
            self.assertEqual(apply_ozon_protection(self.account),0)
            c.update_guard_prices.assert_not_called()

    def test_unresolved_promo_not_reported_corrected(self):
        self.arm()
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.return_value=self.observed("1000","750","900")
            c.timer_status.return_value={11:(True,timezone.now()+timedelta(days=20))}
            c.voucher_actions.return_value=[]
            self.assertEqual(apply_ozon_protection(self.account),0)
            c.update_guard_prices.assert_not_called()
            c.deactivate_guard_voucher.assert_not_called()
        self.p.refresh_from_db()
        self.assertIn("ниже лимита",self.p.guard_issue)

    def test_guard_adapter_requires_rights_and_live_authorization(self):
        c=OzonGuardClient("123",KEY,authorize=lambda:False)
        with patch.object(c,"_post",return_value={"roles":[{"name":"Product","methods":list(GUARD_REQUIRED_METHODS)}],
                "expires_at":(timezone.now()+timedelta(days=2)).isoformat()}):
            self.assertTrue(c.verify_permissions())
        with patch.object(c,"_transport") as send:
            with self.assertRaises(OzonAPIError):
                c.update_guard_prices([{"product_id":11,"min_price":"870.00"}])
            send.assert_not_called()

    def test_minimum_only_update_includes_unchanged_seller_price(self):
        self.arm()
        now = timezone.now()
        for limit in (0, 13):
            self.account.default_allowed_discount = limit
            self.account.save(update_fields=["default_allowed_discount"])
            self.p.account = self.account
            row, issue = plan_price_update(
                self.p, self.observed("1000", "1000", "600")[11], (False, None), now)
            self.assertEqual(issue, "")
            self.assertEqual(row, {"product_id": 11, "currency_code": "RUB",
                "price": "1000.00", "min_price": "1000.00" if limit == 0 else "870.00",
                "min_price_for_auto_actions_enabled": True})
        row, issue = plan_price_update(
            self.p, self.observed("1000", "1000", "950")[11], (False, None), now)
        self.assertEqual(issue, "")
        self.assertEqual(row["min_price"], "950.00")
        self.assertEqual(row["price"], "1000.00")
        self.assertNotIn("old_price", row)

    def test_worker_confirms_minimum_without_changing_sale_price(self):
        self.arm()
        self.account.default_allowed_discount = 0
        self.account.save(update_fields=["default_allowed_discount"])
        expires = timezone.now()+timedelta(days=30)
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.side_effect=[self.observed("1000","1000","600"), self.observed("1000","1000","1000")]
            c.timer_status.side_effect=[{11:(False,None)}, {11:(True,expires)}]
            c.update_guard_prices.return_value={11}
            self.assertEqual(apply_ozon_protection(self.account),0)
            c.update_guard_prices.assert_called_once_with([{"product_id":11,"currency_code":"RUB",
                "price":"1000.00","min_price":"1000.00","min_price_for_auto_actions_enabled":True}])
        self.p.refresh_from_db()
        self.assertEqual(self.p.seller_price,D("1000"))
        self.assertEqual(self.p.old_price,D("1200"))
        self.assertEqual(self.p.min_price,D("1000"))
        self.assertEqual(self.p.guard_verified_until,expires)
        self.assertEqual(self.p.guard_issue,"")
        self.assertFalse(GuardEvent.objects.filter(account=self.account,kind="ozon_corrected").exists())

    def test_no_write_without_confirmed_reference_or_when_price_conflicts(self):
        now=timezone.now()
        timer=(True,now+timedelta(days=20))
        self.assertIsNone(plan_price_update(self.p,self.observed()[11],timer,now)[0])
        self.arm()
        self.assertIsNone(plan_price_update(self.p,self.observed("800","750","1300")[11],timer,now)[0])
        row, issue=plan_price_update(self.p,self.observed("1000","900","950")[11],timer,now)
        self.assertIsNone(row)
        self.assertEqual(issue,"")

    def test_only_confirmed_nosale_minimum_is_relaxed(self):
        self.arm()
        self.account.default_allowed_discount=0
        self.account.save(update_fields=["default_allowed_discount"])
        timer={11:(True,timezone.now()+timedelta(days=20))}
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.side_effect=[self.observed("1000","1000","600"),self.observed("1000","1000","1000")]
            c.timer_status.return_value=timer
            c.update_guard_prices.return_value={11}
            apply_ozon_protection(self.account)
        self.p.refresh_from_db()
        self.assertEqual(self.p.managed_min_price,D("1000"))
        self.assertEqual(self.p.managed_min_baseline,D("600"))
        self.account.default_allowed_discount=20
        self.account.save(update_fields=["default_allowed_discount"])
        self.p.account=self.account
        row, issue=plan_price_update(self.p,self.observed("1000","1000","1000")[11],timer[11],timezone.now())
        self.assertEqual(issue,"")
        self.assertEqual(row["min_price"],"800.00")
        self.assertEqual(row["price"],"1000.00")
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.side_effect=[self.observed("1000","1000","1000"),self.observed("1000","1000","800")]
            c.timer_status.return_value=timer
            c.update_guard_prices.return_value={11}
            apply_ozon_protection(self.account)
        self.p.refresh_from_db()
        self.assertEqual(self.p.managed_min_price,D("800"))
        self.assertEqual(self.p.managed_min_baseline,D("600"))
        self.account.default_allowed_discount=50
        self.account.save(update_fields=["default_allowed_discount"])
        self.p.account=self.account
        row,issue=plan_price_update(self.p,self.observed("1000","1000","800")[11],timer[11],timezone.now())
        self.assertEqual(row["min_price"],"600.00")
        self.assertEqual(row["price"],"1000.00")
        # An external edit invalidates ownership; never reduce that new minimum.
        row,issue=plan_price_update(self.p,self.observed("1000","1000","950")[11],timer[11],timezone.now())
        self.assertIsNone(row)
        self.assertEqual(issue,"")
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.return_value=self.observed("1000","1000","950")
            c.timer_status.return_value=timer
            apply_ozon_protection(self.account)
            c.update_guard_prices.assert_not_called()
        self.p.refresh_from_db()
        self.assertIsNone(self.p.managed_min_price)
        self.assertTrue(self.p.external_minimum_above_limit)

    def test_unknown_existing_minimum_is_not_adopted_or_lowered(self):
        self.arm()
        timer={11:(True,timezone.now()+timedelta(days=20))}
        with patch("guard.ozon_guard.OzonGuardClient") as cls:
            c=cls.return_value
            c.verify_permissions.return_value=True
            c.prices.return_value=self.observed("1000","1000","1000")
            c.timer_status.return_value=timer
            apply_ozon_protection(self.account)
            c.update_guard_prices.assert_not_called()
        self.p.refresh_from_db()
        self.assertIsNone(self.p.managed_min_price)
        self.assertTrue(self.p.external_minimum_above_limit)
