import base64
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.access import has_active_access
from billing.models import AccessGrant
from billing.trial import TRIAL_DAYS, grant_trial_once, trial_source_ref, access_snapshot
from .models import GuardAccount


def token_for(kind=4, scopes=(1 << 1) | (1 << 3), sid="12345678-0000-4000-8000-000000000001"):
    payload = base64.urlsafe_b64encode(json.dumps({"acc": kind, "s": scopes, "sid": sid}).encode()).decode().rstrip("=")
    return "header." + payload + ".signature"


@override_settings(
    SAAS_PIN_AUTH_ENABLED=True,
    SAAS_WB_TOKEN_VALIDATION_ENABLED=True, SAAS_WB_NETWORK_ENABLED=True,
    SAAS_ACCESS_ENFORCED=True,
)
# Preserve the legacy transport contract; resumable/shared mode has separate acceptance tests.
@override_settings(SAAS_WB_SHARED_PRICE_GATE_READY=False, SAAS_WB_SIGNED_PRICE_PROFILE_READY=False)
class FirstRunOnboardingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("onboard@example.org", "onboard@example.org", "1234")
        self.client.force_login(self.user)

    def test_initial_dashboard_is_modal_only_and_has_token_input(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="wb-setup"')
        self.assertContains(response, 'name="token"')
        self.assertContains(response, "3 дня бесплатно")
        self.assertContains(response, "Добавим ваш магазин")
        self.assertContains(response, "Для интеграции вручную")
        self.assertContains(response, "Базовый токен")
        self.assertContains(response, "Цены и скидки")
        self.assertContains(response, "Контент")
        self.assertContains(response, "Чтение и запись")
        self.assertContains(response, "Вставьте скопированный ключ")
        self.assertContains(response, "Подключить магазин")
        self.assertContains(response, "Персональный токен")
        self.assertNotContains(response, "Всего товаров")
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())


    def test_official_wb_guide_shows_exact_minimal_permissions_and_links(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Минимальные разрешения NoSale")
        self.assertContains(response, "Профиль")
        self.assertContains(response, "Интеграции по API")
        self.assertContains(response, "+ Создать токен")
        self.assertContains(response, "Для интеграции вручную")
        self.assertContains(response, "Базовый токен")
        self.assertContains(response, "Цены и скидки")
        self.assertContains(response, "Контент")
        self.assertContains(response, "Чтение и запись")
        self.assertContains(response, "Скопировать и закрыть")
        self.assertContains(response, "180 дней")
        self.assertContains(response, 'href="https://seller.wildberries.ru/instructions/ru/ru/material/how-to-create-update-or-delete-a-wb-api-token"')
        self.assertContains(response, 'href="https://seller.wildberries.ru/instructions/ru/ru/material/wb-api-data-categories"')
        self.assertContains(response, 'rel="noopener noreferrer"')
        self.assertContains(response, 'aria-modal="true"')
        self.assertContains(response, 'name="token"')
        self.assertNotContains(response, 'class="compact-summary')
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())

    @override_settings(SAAS_WB_NETWORK_ENABLED=False)
    def test_official_wb_guide_shown_but_token_submission_disabled_by_operator(self):
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Подключение Wildberries временно закрыто")
        self.assertContains(response, "Минимальные разрешения NoSale")
        self.assertContains(response, 'name="token"')
        self.assertContains(response, 'disabled')
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())

    @override_settings(SAAS_WB_NETWORK_ENABLED=False)
    @patch("guard.integrations.WBClient")
    def test_disabled_wb_egress_does_not_validate_or_save_token_or_start_trial(self, mock_wb):
        response = self.client.post(reverse("connect_wb"), {"token": token_for()}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Подключение WB API отключено")
        mock_wb.assert_not_called()
        self.assertFalse(GuardAccount.objects.filter(user=self.user, token_ciphertext__gt="").exists())
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())

    @patch("guard.integrations.WBClient")
    def test_token_validation_queues_import_without_starting_trial(self, mock_wb):
        account = GuardAccount.objects.create(user=self.user, name="Первый")
        response = self.client.post(reverse("connect_wb"), {"token": token_for()})
        self.assertRedirects(response, reverse("dashboard"))
        mock_wb.return_value.validate_token.assert_called_once()
        account.refresh_from_db()
        self.assertTrue(account.token_ciphertext)
        self.assertFalse(account.enabled)
        self.assertTrue(account.check_requested)
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())
        self.assertFalse(has_active_access(self.user.pk))
        self.assertContains(self.client.get(reverse("dashboard")), "3 дня начнутся после настройки лимитов")
        self.assertNotContains(self.client.get(reverse("dashboard")), 'id="wb-setup"')

    @patch("guard.integrations.WBClient")
    def test_trial_does_not_restart_for_reconnect_or_another_store(self, mock_wb):
        account = GuardAccount.objects.create(user=self.user)
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        # Already completed first sync; reconnect must not prolong earned trial.
        grant, _ = grant_trial_once(self.user.pk)
        then = grant.ends_at
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        account_two = GuardAccount.objects.create(user=self.user, name="Второй")
        session = self.client.session
        session["mpno_selected_store_id"] = account_two.pk
        session.save()
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        self.assertEqual(AccessGrant.objects.filter(user=self.user, source="trial").count(), 1)
        grant.refresh_from_db()
        self.assertEqual(grant.ends_at, then)

    @patch("guard.integrations.WBClient")
    def test_expired_trial_cannot_be_renewed_by_token_replacement(self, mock_wb):
        grant = AccessGrant.objects.create(user=self.user, source="trial",
            source_ref=trial_source_ref(self.user.pk),
            starts_at=timezone.now()-timedelta(days=10),
            ends_at=timezone.now()-timedelta(days=5))
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        grant.refresh_from_db()
        self.assertFalse(has_active_access(self.user.pk))
        self.assertTrue(access_snapshot(self.user.pk)["trial_expired"])
        self.assertEqual(AccessGrant.objects.filter(user=self.user).count(), 1)

    @patch("guard.integrations.WBClient")
    def test_personal_token_for_cloud_rejected_without_trial(self, mock_wb):
        result = self.client.post(reverse("connect_wb"), {"token": token_for(kind=3)}, follow=True)
        self.assertEqual(result.status_code, 200)
        self.assertContains(result, "токен подходит для Solo")
        self.assertContains(result, "создайте отдельный базовый токен")
        mock_wb.assert_not_called()
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())
        self.assertFalse(GuardAccount.objects.filter(user=self.user, token_ciphertext__gt="").exists())

    @patch("guard.integrations.WBClient")
    def test_missing_scope_rejected_without_trial(self, mock_wb):
        self.client.post(reverse("connect_wb"), {"token": token_for(scopes=(1 << 3))})
        mock_wb.assert_not_called()
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())

    @patch("guard.integrations.WBClient")
    def test_readonly_token_rejected_without_trial(self, mock_wb):
        self.client.post(reverse("connect_wb"), {"token": token_for(scopes=(1 << 1) | (1 << 3) | (1 << 30))})
        mock_wb.assert_not_called()
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())

    @patch("guard.integrations.WBClient")
    def test_network_verification_failure_does_not_start_trial(self, mock_wb):
        from .wb import WBApiError
        mock_wb.return_value.validate_token.side_effect=WBApiError("denied", 401)
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())
        self.assertFalse(GuardAccount.objects.get(user=self.user).token_ciphertext)

    @override_settings(SAAS_WB_TOKEN_VALIDATION_ENABLED=False)
    @patch("guard.integrations.WBClient")
    def test_maintenance_flag_fails_closed_without_trial(self, mock_wb):
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        mock_wb.assert_not_called()
        self.assertFalse(AccessGrant.objects.filter(user=self.user).exists())

    @patch("guard.integrations.WBClient")
    def test_settings_and_onboarding_share_save_path(self, mock_wb):
        # Settings are intentionally inaccessible before first-run setup.
        self.assertRedirects(self.client.get(reverse("settings")), reverse("dashboard"))
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        self.assertFalse(has_active_access(self.user.pk))
        grant_trial_once(self.user.pk)
        GuardAccount.objects.filter(user=self.user).update(initial_sync_completed_at=timezone.now())
        response = self.client.post(reverse("settings"), {"action":"token", "token":token_for()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("settings"))
        # Repeat import remains read-only but must not reopen first-run.
        self.assertEqual(self.client.get(reverse("settings")).status_code,200)
        account=GuardAccount.objects.get(user=self.user)
        self.assertTrue(account.wb_reconnecting)
        self.assertIsNone(account.initial_sync_completed_at)
        self.assertContains(self.client.get(reverse("dashboard")),"Новый ключ WB проверяется")
        self.assertEqual(AccessGrant.objects.filter(user=self.user).count(), 1)
        self.assertEqual(mock_wb.return_value.validate_token.call_count, 2)


    @patch("guard.integrations.WBClient")
    def test_settings_ajax_replacement_stays_in_cabinet_and_fences_writes(self,mock_wb):
        from .models import Product,SmartAnalyticsSnapshot
        from .crypto import encrypt_token
        from .store_identity import wb_identity
        from .views import _account_can_write
        original=token_for(kind=1)
        account=GuardAccount.objects.create(user=self.user,token_ciphertext=encrypt_token(original),
            external_store_identity=wb_identity(original),token_hint="head…ture",enabled=True,
            initial_sync_completed_at=timezone.now(),default_allowed_discount=20)
        grant_trial_once(self.user.pk)
        Product.objects.create(account=account,nm_id=123,price=1000,allowed_discount_override=17)
        extra=SmartAnalyticsSnapshot.objects.create(account=account,identity=account.external_store_identity,
            encrypted_token=encrypt_token(token_for(kind=1,scopes=(1<<2)|(1<<30))),consented_at=timezone.now())
        before=extra.encrypted_token
        new=token_for(kind=1,scopes=(1<<1)|(1<<3)|(1<<5))
        url=reverse("settings")
        result=self.client.post(url,{"action":"token","store_id":account.pk,"token":new,"settings_tokens":"1"})
        self.assertEqual(result.status_code,200)
        self.assertTrue(result.json()["ok"])
        self.assertIn(result.json()["state"],("pending","waiting"))
        self.assertNotIn(new,result.content.decode())
        account.refresh_from_db()
        self.assertTrue(account.wb_reconnecting)
        self.assertFalse(account.enabled)
        self.assertFalse(_account_can_write(account))
        self.assertEqual(Product.objects.get(account=account,nm_id=123).allowed_discount_override,17)
        extra.refresh_from_db()
        self.assertEqual(extra.encrypted_token,before)
        self.assertEqual(self.client.get(url).status_code,200)
        self.assertContains(self.client.get(reverse("dashboard")),"Новый ключ WB проверяется")
        status=self.client.get(result.json()["status_url"])
        self.assertEqual(status.status_code,200)
        self.assertIn("no-store",status["Cache-Control"])
        self.client.post(reverse("dashboard"),{"action":"toggle_autocontrol","enabled":"on"})
        account.refresh_from_db()
        self.assertFalse(account.enabled)
        self.assertEqual(AccessGrant.objects.filter(user=self.user).count(),1)
        other=GuardAccount.objects.create(user=User.objects.create_user("other-token-settings"))
        self.assertEqual(self.client.get(url,{"token_status":"1","store_id":other.pk}).status_code,404)
        self.assertEqual(self.client.post(url,{"action":"token","store_id":other.pk,"settings_tokens":"1","token":new}).status_code,404)
        ciphertext=account.token_ciphertext
        failed=self.client.post(url,{"action":"token","store_id":account.pk,"settings_tokens":"1","token":"invalid"})
        self.assertEqual(failed.status_code,400)
        account.refresh_from_db()
        self.assertEqual(account.token_ciphertext,ciphertext)
        self.assertTrue(account.wb_reconnecting)

    @patch("guard.integrations.WBClient")
    def test_token_replacement_discards_old_pending_discount_writes(self, mock_wb):
        from .models import Upload
        from .crypto import encrypt_token
        account = GuardAccount.objects.create(
            user=self.user, token_ciphertext=encrypt_token(token_for()), enabled=True,
            apply_all_requested=True, apply_requested_ids=[1234], rules_version=3,
            lock_until=timezone.now() - timedelta(minutes=10),
        )
        upload = Upload.objects.create(account=account, upload_id=12345, status="pending")
        response = self.client.post(reverse("connect_wb"), {"token": token_for()})
        self.assertEqual(response.status_code, 302)
        account.refresh_from_db()
        upload.refresh_from_db()
        self.assertFalse(account.enabled)
        self.assertFalse(account.apply_all_requested)
        self.assertEqual(account.apply_requested_ids, [])
        self.assertTrue(account.check_requested)
        self.assertIsNone(account.lock_until)
        self.assertEqual(account.rules_version, 4)
        self.assertEqual(upload.status, "unknown")

    def test_business_pages_redirect_to_onboarding_until_connected(self):
        for path in ("/stores/", "/settings/", "/history/", "/notifications/", "/push/preferences/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertRedirects(response, reverse("dashboard"))

    def test_onboarding_rejection_visible_inside_modal(self):
        response = self.client.post(reverse("connect_wb"), {"token": "not-a-valid-token"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="setup-feedback"')
        self.assertContains(response, "Не удалось определить права токена")
        self.assertNotContains(response, '<ul class="messages"')

    @patch("guard.integrations.WBClient")
    def test_after_connect_business_pages_accessible(self, mock_wb):
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        # A verified token alone is not enough; the initial import must finish.
        for path in ("/stores/", "/settings/", "/history/", "/notifications/"):
            with self.subTest(path=path):
                self.assertRedirects(self.client.get(path), reverse("dashboard"))
        GuardAccount.objects.filter(user=self.user).update(initial_sync_completed_at=timezone.now())
        # Import alone still locks private pages until explicit activation.
        for path in ("/stores/", "/settings/", "/history/", "/notifications/"):
            with self.subTest(path=path):
                self.assertRedirects(self.client.get(path), reverse("dashboard"))
        grant_trial_once(self.user.pk)
        for path in ("/stores/", "/settings/", "/history/", "/notifications/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    @override_settings(SAAS_PIN_AUTH_ENABLED=False)
    def test_legacy_mode_not_affected_by_onboarding_gate(self):
        self.assertEqual(self.client.get("/settings/").status_code, 200)

    @patch("guard.integrations.WBClient")
    def test_basic_rw_token_connects_without_price_probe(self, mock_wb):
        self.client.post(reverse("connect_wb"), {"token": token_for(kind=1)})
        mock_wb.return_value.validate_token.assert_called_once_with(probe_prices=False)
        account = GuardAccount.objects.get(user=self.user)
        self.assertTrue(account.token_ciphertext)
        self.assertFalse(account.enabled)
        self.assertFalse(has_active_access(self.user.pk))
        response = self.client.post(reverse("dashboard"), {
            "action": "apply_all", "default_allowed_discount": 12,
        })
        self.assertEqual(response.status_code, 405)
        account.refresh_from_db()
        self.assertFalse(account.apply_all_requested)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True)
    @patch("guard.integrations.WBClient")
    @patch("guard.monitor.WBClient")
    def test_basic_token_worker_loads_products_without_writing(self, monitor_wb, integration_wb):
        from guard.models import Product
        from guard.monitor import run_due_checks
        self.client.post(reverse("connect_wb"), {"token": token_for(kind=1)})
        mocked = monitor_wb.return_value
        mocked.get_product_cards.return_value = []
        mocked.get_products.return_value = [{
            "nmID": 1472, "vendorCode": "demo", "discount": 25,
            "sizes": [{"price": 100, "discountedPrice": 75}],
        }]
        self.assertEqual(run_due_checks(), 1)
        self.assertTrue(Product.objects.filter(account__user=self.user, nm_id=1472).exists())
        mocked.submit_discounts.assert_not_called()
        account = GuardAccount.objects.get(user=self.user)
        self.assertFalse(account.enabled)
        self.assertFalse(account.check_requested)
        # The basic WB token now permits one prices API call per 16-minute
        # cycle, not the old 60-minute full-catalog interval.
        self.assertGreater((account.next_check_at-timezone.now()).total_seconds(), 15*60)
        self.assertEqual(run_due_checks(), 0)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=False)
    @patch("guard.integrations.WBClient")
    @patch("guard.monitor.WBClient")
    def test_basic_token_with_write_scope_can_queue_and_submit_discount_fix(self, wb_mock, connection_mock):
        from guard.models import Upload
        from guard.monitor import run_due_checks
        self.client.post(reverse("connect_wb"), {"token": token_for(kind=1)})
        account = GuardAccount.objects.get(user=self.user)
        client = wb_mock.return_value
        client.get_product_cards.return_value = []
        client.get_products.return_value = [
            {"nmID": 804, "vendorCode": "sku", "discount": 30,
             "sizes": [{"price": 1000, "discountedPrice": 700}]}
        ]
        client.submit_discounts.return_value = 87436
        self.assertEqual(run_due_checks(), 1)
        account.refresh_from_db()
        self.assertIsNotNone(account.initial_sync_completed_at)
        self.assertFalse(account.enabled)
        self.assertEqual(account.check_requested, False)
        self.assertRedirects(self.client.post(reverse("dashboard"), {
            "action": "start_trial", "default_allowed_discount": "10",
            "limit_804": "",
        }), reverse("dashboard"))
        account.refresh_from_db()
        self.assertTrue(account.enabled)
        self.assertEqual(AccessGrant.objects.filter(user=self.user, source="trial").count(), 1)
        # Simulate the next permitted WB cycle without waiting 16 minutes.
        account.next_check_at = timezone.now()
        account.save(update_fields=["next_check_at"])
        self.assertEqual(run_due_checks(), 1)
        # A basic token cannot GET prices and POST a correction in the same
        # API window: the first cycle only persists a staged correction.
        client.submit_discounts.assert_not_called()
        account.refresh_from_db()
        self.assertEqual(account.basic_staged_changes, [[804, 10]])
        self.assertGreater((account.next_check_at-timezone.now()).total_seconds(), 15*60)
        # Simulate the scheduled next 16-minute worker cycle without a live WB call.
        GuardAccount.objects.filter(pk=account.pk).update(
            next_check_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(run_due_checks(), 1)
        client.submit_discounts.assert_called_once_with([(804, 10)])
        self.assertEqual(Upload.objects.filter(account=account, upload_id=87436).count(), 1)

    @override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_READ_ONLY=True)
    @patch("guard.integrations.WBClient")
    @patch("guard.monitor.WBClient")
    def test_basic_write_scope_does_not_bypass_preview_write_block(self, wb_mock, connection_mock):
        from guard.monitor import run_due_checks
        self.client.post(reverse("connect_wb"), {"token": token_for(kind=1)})
        grant_trial_once(self.user.pk)
        account = GuardAccount.objects.get(user=self.user)
        account.enabled = True
        account.default_allowed_discount = 10
        account.save(update_fields=["enabled", "default_allowed_discount"])
        client = wb_mock.return_value
        client.get_product_cards.return_value = []
        client.get_products.return_value = [
            {"nmID": 804, "discount": 30,
             "sizes": [{"price": 1000, "discountedPrice": 700}]}
        ]
        self.assertEqual(run_due_checks(), 1)
        account.refresh_from_db()
        self.assertFalse(account.enabled)
        client.submit_discounts.assert_not_called()

    @patch("guard.integrations.WBClient")
    def test_basic_readonly_token_rejected_before_trial(self, mock_wb):
        limited = token_for(kind=1, scopes=(1 << 1) | (1 << 3) | (1 << 30))
        response = self.client.post(reverse("connect_wb"), {"token": limited})
        self.assertRedirects(response, reverse("dashboard"))
        mock_wb.assert_not_called()
        self.assertFalse(has_active_access(self.user.pk))

    @patch("guard.integrations.WBClient")
    def test_second_store_onboarding_does_not_promise_another_trial(self, mock_wb):
        self.client.post(reverse("connect_wb"), {"token": token_for()})
        grant_trial_once(self.user.pk)
        second = GuardAccount.objects.create(user=self.user, name="Another")
        session = self.client.session
        session["mpno_selected_store_id"] = second.pk
        session.save()
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, 'id="wb-setup"')
        self.assertNotContains(response, "3 дня бесплатно")
        self.assertContains(response, "Повторное подключение не продлевает")
