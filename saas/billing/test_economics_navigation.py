from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from .models import OwnerWBServiceSecret


@override_settings(SAAS_PIN_AUTH_ENABLED=False, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class EconomicsNavigationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("economics-owner", password="test")
        self.url = reverse("nosale_owner_section", args=["economics"])
        self.client.force_login(self.owner)

    def test_overview_exposes_setup_without_massive_forms(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'aria-label="Разделы экономики API"')
        self.assertContains(page, "Сервисный секрет WB")
        self.assertContains(page, "?tab=connection")
        self.assertContains(page, "?tab=prices")
        self.assertNotContains(page, 'name="_panel"')
        self.assertNotContains(page, 'name="secret"')

    def test_each_tab_has_only_its_controls(self):
        cases = {
            "connection": "save-secret", "prices": "import-price",
            "limits": "save-budget", "reconcile": "reconcile-wb-package",
            "simulation": "scenario",
        }
        for tab, action in cases.items():
            with self.subTest(tab=tab):
                page = self.client.get(self.url, {"tab": tab})
                self.assertContains(page, f'name="_panel" value="{action}"')
                self.assertEqual(page.context["economics_tab"], tab)
                for other in set(cases.values()) - {action}:
                    self.assertNotContains(page, f'name="_panel" value="{other}"')
        self.assertEqual(self.client.get(self.url, {"tab":"recovery"}).status_code,200)
        self.assertEqual(self.client.get(self.url, {"tab":"unknown"}).context["economics_tab"],"overview")
        self.assertEqual(self.client.get(self.url, {"tab":"usage"}).status_code,200)

    def test_form_errors_stay_on_correct_tab_and_invalid_secret_not_saved(self):
        response = self.client.post(self.url, {"_panel":"save-secret","secret":""})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["economics_tab"],"connection")
        self.assertContains(response,"owner-field-error")
        self.assertFalse(OwnerWBServiceSecret.objects.exists())

    def test_connected_actions_are_separate_forms_in_one_row(self):
        OwnerWBServiceSecret.objects.create(pk=1, encrypted_secret="synthetic-ciphertext",
                                           enabled=True)
        page = self.client.get(self.url, {"tab": "connection"})
        self.assertContains(page, "Подписание включено")
        self.assertContains(page, 'class="econ-inline-actions"')
        for action, form_id in (("save-secret", "wb-secret-form"),
                                ("disable-secret", "wb-signing-form"),
                                ("revoke-secret", "wb-revoke-form")):
            self.assertContains(page, f'name="_panel" value="{action}"')
            self.assertContains(page, f'form="{form_id}"')
        self.assertNotContains(page, "synthetic-ciphertext")
        OwnerWBServiceSecret.objects.filter(pk=1).update(enabled=False)
        page = self.client.get(self.url, {"tab": "connection"})
        self.assertContains(page, 'name="confirm_approval"')
        self.assertContains(page, 'name="secret_version"')
        self.assertContains(page, 'name="_panel" value="enable-secret"')
        self.assertNotContains(page, 'name="_panel" value="disable-secret"')

    def test_tab_does_not_change_permissions(self):
        seller=User.objects.create_user("economics-seller")
        self.client.force_login(seller)
        self.assertEqual(self.client.get(self.url, {"tab":"connection"}).status_code,403)
        self.assertEqual(self.client.post(self.url, {"_panel":"save-secret","secret":"synthetic"}).status_code,403)
