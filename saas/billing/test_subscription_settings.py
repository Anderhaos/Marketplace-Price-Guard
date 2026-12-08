from datetime import timedelta
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from billing.models import AccessGrant, SubscriptionPayment
from billing.trial import access_snapshot


class SubscriptionSettingsTests(TestCase):
    def test_paid_amount_matches_active_payment_not_future_or_foreign(self):
        user=get_user_model().objects.create_user("paid-settings")
        other=get_user_model().objects.create_user("foreign-settings")
        now=timezone.now()
        payment=SubscriptionPayment.objects.create(user=user,amount_kopeks=59900,status="paid",plan="standard")
        foreign=SubscriptionPayment.objects.create(user=other,amount_kopeks=99900,status="paid",plan="standard")
        grant=AccessGrant.objects.create(user=user,source="payment",source_ref=f"nosale:tochka:{payment.pk}",plan="standard",
            starts_at=now-timedelta(days=1),ends_at=now+timedelta(days=29))
        self.assertEqual(access_snapshot(user.pk,include_payment=True)["paid_amount_rub"],599)
        grant.source_ref=f"nosale:tochka:{foreign.pk}"
        grant.save(update_fields=["source_ref"])
        self.assertIsNone(access_snapshot(user.pk,include_payment=True)["paid_amount_rub"])

    def test_trial_and_unlinked_grant_never_invent_payment(self):
        user=get_user_model().objects.create_user("trial-settings")
        now=timezone.now()
        AccessGrant.objects.create(user=user,source="trial",source_ref="test-trial",ends_at=now+timedelta(days=3))
        state=access_snapshot(user.pk,include_payment=True)
        self.assertEqual(state["access_source"],"trial")
        self.assertIsNone(state["paid_amount_rub"])
