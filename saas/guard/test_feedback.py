"""Feedback transport contract and server-side recipient isolation."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from guard.models import FeedbackRateGate


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EarlyAccessFeedbackTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.seller = User.objects.create_user(username="feedback@example.test", email="feedback@example.test")
        cls.other = User.objects.create_user(username="other-feedback@example.test", email="other-feedback@example.test")

    def setUp(self):
        self.client.force_login(self.seller)
        self.url = reverse("submit_feedback")
        self.data = {"email": "reply@example.test", "subject": "Проблема", "message": "Описание проблемы"}

    def test_delivery_recipient_is_server_owned_and_private(self):
        response = self.client.post(self.url, {**self.data, "to": "attacker@example.test",
                                                "recipient": "attacker@example.test"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertNotContains(response, "office@svdev.pro")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["office@svdev.pro"])
        self.assertEqual(message.subject, "NoSale · Проблема")
        self.assertIn(self.data["email"], message.body)
        self.assertIn(self.seller.email, message.body)
        self.assertIn(self.data["message"], message.body)

    def test_requires_auth_post_csrf_and_valid_fields(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        anonymous = Client()
        self.assertEqual(anonymous.post(self.url, self.data).status_code, 401)
        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.seller)
        self.assertEqual(secured.post(self.url, self.data).status_code, 403)
        for bad in ({"email": "not-an-email"}, {"subject": "Subject\r\nBcc: other@example.test"},
                    {"subject": "a"*121}, {"message": " "}, {"message": "a"*5001}):
            with self.subTest(bad=str(bad)[:40]):
                self.assertEqual(self.client.post(self.url, {**self.data, **bad}).status_code, 400)
        self.assertFalse(FeedbackRateGate.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_account_rate_limit_independent_of_session_and_other_sellers(self):
        self.assertEqual(self.client.post(self.url, self.data).status_code, 200)
        another_browser = Client()
        another_browser.force_login(self.seller)
        self.assertEqual(another_browser.post(self.url, self.data).status_code, 429)
        gate = FeedbackRateGate.objects.get(user=self.seller)
        gate.attempts = 5
        gate.last_attempt_at = timezone.now() - timedelta(minutes=2)
        gate.save()
        self.assertEqual(another_browser.post(self.url, self.data).status_code, 429)
        another_browser.force_login(self.other)
        self.assertEqual(another_browser.post(self.url, self.data).status_code, 200)
        gate.window_started_at = timezone.now() - timedelta(hours=2)
        gate.save()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 200)
        self.assertEqual(len(mail.outbox), 3)

    @patch("portal.feedback_views.send_mail", side_effect=OSError("private SMTP error office@svdev.pro"))
    def test_delivery_failure_is_generic_and_throttled(self, send):
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, 503)
        self.assertNotContains(response, "office@svdev.pro", status_code=503)
        self.assertNotContains(response, "private SMTP error", status_code=503)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 429)
        send.assert_called_once()
