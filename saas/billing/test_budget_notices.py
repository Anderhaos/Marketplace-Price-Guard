from datetime import timedelta
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from guard.models import GuardAccount
from guard.notifications_feed import unread_notification_groups, notification_page
from push.models import PushMessage
from .models import MarketplaceAPIAttempt, OwnerAPIBudgetPolicy
from .budget_notices import queue_budget_notices,purge_budget_notices


@override_settings(SAAS_ACCESS_ENFORCED=False)
class BudgetNoticeTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_superuser("budget-notice-owner",password="test")
        self.seller=User.objects.create_user("budget-notice-seller")
        self.other=User.objects.create_user("budget-notice-other")
        self.store=GuardAccount.objects.create(user=self.seller,marketplace="wb",name="Own shop",
            external_store_identity="a"*64,token_ciphertext="opaque")
        self.policy=OwnerAPIBudgetPolicy.objects.create(pk=1,enabled=True,service_kopecks=100,
            customer_kopecks=100,store_kopecks=100,warning_percent=80)
        self.now=timezone.now()
        MarketplaceAPIAttempt.objects.create(request_id=uuid4(),started_at=self.now,
            marketplace="wb",method="GET",endpoint="synthetic",customer_id=self.seller.pk,
            store_id=self.store.pk,provider_store_key="a"*64,classification="paid",
            budget_exposure_kopecks=80)

    def test_monthly_deduplication_and_tenant_inbox(self):
        self.assertEqual(queue_budget_notices(now=self.now),3)
        self.assertEqual(queue_budget_notices(now=self.now),0)
        self.assertEqual(PushMessage.objects.filter(user=self.seller,kind="budget").count(),2)
        self.assertEqual(PushMessage.objects.filter(user=self.owner,kind="budget").count(),1)
        self.assertFalse(PushMessage.objects.filter(user=self.other).exists())
        self.assertEqual(unread_notification_groups(self.seller),2)
        self.assertEqual(notification_page(self.seller)["notification_counts"]["reports"],2)
        self.assertEqual(notification_page(self.other)["notification_counts"]["reports"],0)

    def test_disabled_caps_do_not_warn_but_emergency_separate(self):
        self.policy.enabled=False
        self.policy.save()
        self.assertEqual(queue_budget_notices(now=self.now),0)
        self.policy.emergency_stop=True
        self.policy.save()
        self.assertEqual(queue_budget_notices(now=self.now),1)
        self.assertEqual(queue_budget_notices(now=self.now),0)
        self.assertIn("остановлены",PushMessage.objects.get().title)

    def test_retention_only_budget_notices(self):
        queue_budget_notices(now=self.now)
        old=self.now-timedelta(days=91)
        PushMessage.objects.filter(kind="budget").update(created_at=old)
        PushMessage.objects.create(user=self.seller,kind="digest",title="Other",body="Keep",created_at=old)
        self.assertEqual(purge_budget_notices(now=self.now),3)
        self.assertEqual(PushMessage.objects.count(),1)
