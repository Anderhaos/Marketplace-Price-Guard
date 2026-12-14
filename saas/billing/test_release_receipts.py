from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import OwnerTariffOffer, StandardReleaseReceipt, OwnerWBServiceSecret
from .release_readiness import release_report

LINK = "https://github.com/Anderhaos/Marketplace-Price-Guard/issues/12#issuecomment-123456"


@override_settings(SAAS_PIN_AUTH_ENABLED=True, REQUIRE_EMAIL_VERIFICATION=True,
    STORAGES={"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class ReleaseReceiptTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_superuser("receipt-owner", password="unit")
        self.staff = User.objects.create_user("receipt-staff", password="unit", is_staff=True)
        self.seller = User.objects.create_user("receipt-seller", password="unit")
        self.offer = OwnerTariffOffer.objects.create(slug="standard", name="Standard",
            enabled=True, price_kopeks=59900)
        self.url = reverse("admin:billing_standardreleasereceipt_add")

    def record(self, criterion="bank_card", verdict="accepted", **kwargs):
        fields = dict(criterion=criterion, verdict=verdict, observed_on=timezone.localdate(),
            source=LINK, recorded_by=self.owner)
        fields.update(kwargs)
        return StandardReleaseReceipt.objects.create(**fields)

    def evidence(self, criterion, **kwargs):
        return next(r for r in release_report(**kwargs)["external_evidence"] if r["id"] == criterion)

    def login_owner(self):
        self.client.force_login(self.owner)
        session = self.client.session
        session["nosale_owner_admin_verified"] = {"user_id": self.owner.pk,
            "valid_until": (timezone.now()+timedelta(minutes=10)).timestamp()}
        session.save()

    def test_receipt_is_scoped_and_withdrawal_supersedes_without_public_go(self):
        earlier = timezone.now()-timedelta(seconds=1)
        row = self.record()
        proof = self.evidence("bank_card")
        self.assertEqual(proof["status"], "owner_attested")
        self.assertTrue(proof["satisfied"])
        self.assertFalse(proof["verified_locally"])
        self.assertFalse(self.evidence("bank_card", now=earlier)["satisfied"])
        self.assertFalse(release_report()["public_go"])
        self.offer.price_kopeks = 69900
        self.offer.save()
        self.assertEqual(self.evidence("bank_card")["status"], "scope_changed")
        self.assertFalse(self.evidence("bank_card")["satisfied"])
        self.record()
        self.assertTrue(self.evidence("bank_card")["satisfied"])
        self.record(verdict="withdrawn")
        self.assertEqual(self.evidence("bank_card")["status"], "withdrawn")
        self.assertFalse(self.evidence("bank_card")["satisfied"])
        self.assertEqual(StandardReleaseReceipt.objects.count(), 3)
        row.verdict = "withdrawn"
        with self.assertRaises(ValidationError):
            row.save()

    def test_secret_generation_invalidates_only_related_evidence(self):
        secret = OwnerWBServiceSecret.objects.create(pk=1, enabled=True, encrypted_secret="test-only")
        self.record("wb_signed_traffic")
        self.record("support")
        self.assertTrue(self.evidence("wb_signed_traffic")["satisfied"])
        secret.encrypted_secret = "different-test-only"
        secret.save()
        self.assertFalse(self.evidence("wb_signed_traffic")["satisfied"])
        self.assertTrue(self.evidence("support")["satisfied"])

    def test_invalid_source_future_date_or_independent_review_cannot_be_recorded(self):
        for fields in ({"source": "https://evil.example/secret"},
                {"observed_on": timezone.localdate()+timedelta(days=1)},
                {"criterion": "ci_and_review"}, {"recorded_by": self.staff}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                self.record(**fields)
        self.assertEqual(StandardReleaseReceipt.objects.count(), 0)

    def test_admin_requires_owner_mfa_confirmation_and_no_network(self):
        payload = dict(criterion="support", verdict="accepted",
            observed_on=timezone.localdate().isoformat(), source=LINK, confirm="on", _save="Save")
        for user in (self.staff,self.seller):
            self.client.force_login(user)
            self.assertEqual(self.client.post(self.url, payload).status_code,403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url).status_code,302)
        self.login_owner()
        self.assertEqual(self.client.post(self.url, {**payload, "confirm": ""}).status_code,200)
        self.assertEqual(StandardReleaseReceipt.objects.count(),0)
        with patch("guard.wb.WBClient") as wb, patch("billing.tochka.get_tochka_operation") as bank:
            response = self.client.post(self.url,payload)
            self.assertEqual(response.status_code,302)
            self.assertContains(self.client.get(reverse("nosale_owner_integrations")), "Подтверждено владельцем")
            wb.assert_not_called()
            bank.assert_not_called()
        row = StandardReleaseReceipt.objects.get()
        self.assertEqual(row.recorded_by,self.owner)
        self.assertEqual(self.client.get(reverse("admin:billing_standardreleasereceipt_delete",args=[row.pk])).status_code,403)
        self.assertFalse(release_report()["public_go"])
