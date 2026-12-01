from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from .models import GuardAccount
from .integrations import connect_wb_token, ConnectError
from .test_onboarding_trial import token_for
from .store_identity import wb_identity


@override_settings(SAAS_WB_NETWORK_ENABLED=True, SAAS_WB_TOKEN_VALIDATION_ENABLED=True)
class StoreIdentityTests(TestCase):
    @patch("guard.integrations.WBClient")
    def test_duplicate_and_wrong_seller_rotation_never_change_existing_store(self, wb):
        a=User.objects.create_user("identity-a")
        b=User.objects.create_user("identity-b")
        first=GuardAccount.objects.create(user=a)
        other=GuardAccount.objects.create(user=b)
        token=token_for()
        connect_wb_token(first,token)
        first.refresh_from_db()
        original=first.token_ciphertext
        self.assertEqual(first.external_store_identity,wb_identity(token))
        with self.assertRaises(ConnectError):
            connect_wb_token(other,token)
        other.refresh_from_db()
        self.assertFalse(other.token_ciphertext)
        with self.assertRaises(ConnectError):
            connect_wb_token(first,token_for(sid="12345678-0000-4000-8000-000000000002"))
        first.refresh_from_db()
        self.assertEqual(first.token_ciphertext,original)
        first.lock_until=timezone.now()+timedelta(minutes=5)
        first.save(update_fields=["lock_until"])
        with self.assertRaises(ConnectError):
            connect_wb_token(first,token)
        first.refresh_from_db()
        self.assertEqual(first.token_ciphertext,original)
        oz=GuardAccount.objects.create(user=a,marketplace="ozon")
        with self.assertRaises(ConnectError):
            connect_wb_token(oz,token)
        oz.refresh_from_db()
        self.assertFalse(oz.token_ciphertext)
