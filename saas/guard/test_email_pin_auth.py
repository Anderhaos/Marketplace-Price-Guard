import re
from datetime import timedelta

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import EmailPinChallenge, EmailPinLoginThrottle, GuardAccount


@override_settings(
    SAAS_PIN_AUTH_ENABLED=True,
    REQUIRE_EMAIL_VERIFICATION=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="MP NoSale <noreply@svdev.pro>",
)
class EmailPinAuthTests(TestCase):
    def _send(self, email="seller@example.test", url="/register/"):
        response = self.client.post(url, {"email": email})
        self.assertRedirects(response, "/auth/code/")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("noreply@svdev.pro", mail.outbox[0].from_email)
        self.assertEqual(len(mail.outbox[0].alternatives), 1)
        self.assertEqual(mail.outbox[0].alternatives[0].mimetype, "text/html")
        self.assertIn("MP NoSale", mail.outbox[0].alternatives[0].content)
        code = re.search(r"Код: (\d{4})", mail.outbox[0].body)
        self.assertIsNotNone(code)
        return code.group(1)

    def _create(self, email="seller@example.test", pin="6184"):
        code = self._send(email)
        self.assertRedirects(self.client.post("/auth/code/", {"code": code}), "/auth/pin/")
        self.assertRedirects(
            self.client.post("/auth/pin/", {"pin": pin, "confirm_pin": pin, "accept_offer":"on", "accept_data":"on", "legal_edition":"1.5"}),
            "/",
        )
        user = User.objects.get(email=email)
        self.assertTrue(user.is_active)
        self.assertTrue(user.check_password(pin))
        self.assertEqual(GuardAccount.objects.filter(user=user).count(), 1)
        return user

    def test_signup_requires_separate_current_acceptances_and_records_both(self):
        from .models import LegalAcceptance
        code=self._send("legal-test@example.test")
        self.client.post("/auth/code/", {"code":code})
        base={"pin":"6184","confirm_pin":"6184","legal_edition":"1.5"}
        for partial in ({},{"accept_offer":"on"},{"accept_data":"on"},
                        {"accept_offer":"on","accept_data":"on","legal_edition":"old"}):
            self.assertEqual(self.client.post("/auth/pin/",{**base,**partial}).status_code,200)
            self.assertFalse(User.objects.filter(email="legal-test@example.test").exists())
            self.assertFalse(LegalAcceptance.objects.exists())
        self.assertRedirects(self.client.post("/auth/pin/",{**base,"accept_offer":"on","accept_data":"on"}),"/")
        self.assertEqual(set(LegalAcceptance.objects.values_list("kind","edition")),
                         {("offer","1.5"),("personal_data","1.5")})
        self.assertEqual(LegalAcceptance.objects.values("user_id").distinct().count(),1)

    def test_registration_code_pin_and_authenticated_dashboard(self):
        self._create()
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertFalse(EmailPinChallenge.objects.exists())
        self.assertTrue(self.client.session.get("_auth_user_id"))

    def test_code_wrong_five_times_blocks_then_correct_code_still_rejected(self):
        code = self._send()
        for unused in range(5):
            wrong = "0000" if code != "0000" else "9999"
            self.assertEqual(self.client.post("/auth/code/", {"code": wrong}).status_code, 200)
        self.assertEqual(EmailPinChallenge.objects.get().attempts, 5)
        self.assertEqual(self.client.post("/auth/code/", {"code": code}).status_code, 200)
        self.assertEqual(self.client.get("/auth/pin/").status_code, 302)
        self.assertFalse(User.objects.filter(email="seller@example.test").exists())

    def test_failed_relay_shows_registration_error_without_storing_code(self):
        from unittest.mock import patch
        private_error = "private relay endpoint diagnostic"
        with patch("guard.email_pin.send_pin_verification_email",
                   side_effect=OSError(private_error)):
            response = self.client.post("/register/", {"email": "retry@example.test"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Не удалось отправить код")
        self.assertNotContains(response, private_error)
        self.assertFalse(EmailPinChallenge.objects.filter(email="retry@example.test").exists())
        self.assertNotIn("mpno_saas_email_challenge_id", self.client.session)
        self.assertNotIn("mpno_saas_test_preview_code", self.client.session)
        self.assertEqual(len(mail.outbox), 0)
        # Failed attempt does not consume the 60-second resend cooldown.
        self._send(email="retry@example.test")

    def test_failed_relay_on_email_first_login_does_not_crash(self):
        from unittest.mock import patch
        with patch("guard.email_pin.send_pin_verification_email",
                   side_effect=TimeoutError("synthetic timed-out relay")):
            result = self.client.post("/login/", {"email": "first@example.test"})
        self.assertEqual(result.status_code, 200)
        self.assertContains(result, "Не удалось отправить код")
        self.assertFalse(EmailPinChallenge.objects.filter(email="first@example.test").exists())
        self.assertNotIn("mpno_saas_email_challenge_id", self.client.session)

    def test_recovery_email_relay_failure_keeps_existing_user_and_pin(self):
        from unittest.mock import patch
        user = User.objects.create_user(
            username="recover@example.test", email="recover@example.test", password="7894"
        )
        with patch("guard.email_pin.send_pin_verification_email",
                   side_effect=ValueError("private relay settings")):
            result = self.client.post("/password-reset/", {"email": user.email})
        self.assertEqual(result.status_code, 200)
        self.assertContains(result, "Не удалось отправить код")
        self.assertNotContains(result, "private relay settings")
        self.assertTrue(User.objects.get(pk=user.pk).check_password("7894"))
        self.assertFalse(EmailPinChallenge.objects.filter(email=user.email).exists())

    def test_resend_cooldown_does_not_issue_new_code_or_reset_attempts(self):
        self._send()
        challenge = EmailPinChallenge.objects.get()
        self.client.post("/auth/code/", {"code": "9999"})
        self.client.post("/register/", {"email": "seller@example.test"})
        self.assertEqual(len(mail.outbox), 1)
        challenge.refresh_from_db()
        self.assertEqual(challenge.attempts, 1)

    def test_reset_pin_using_email_code(self):
        self._create()
        self.client.post("/logout/")
        mail.outbox.clear()
        code = self._send(url="/password-reset/")
        self.assertRedirects(self.client.post("/auth/code/", {"code": code}), "/auth/pin/")
        self.assertRedirects(self.client.post(
            "/auth/pin/", {"pin": "8956", "confirm_pin": "8956", "accept_offer":"on", "accept_data":"on", "legal_edition":"1.5"},
        ), "/")
        recovered = User.objects.get(email="seller@example.test")
        self.assertEqual(self.client.session.get("_auth_user_id"), str(recovered.pk))
        self.assertTrue(recovered.check_password("8956"))
        self.assertFalse(recovered.check_password("6184"))
        self.assertFalse(EmailPinChallenge.objects.filter(
            email=recovered.email, purpose=EmailPinChallenge.PURPOSE_RECOVER,
        ).exists())
        # A subsequent ordinary login still works, but is not needed after reset.
        self.client.post("/logout/")
        self.assertRedirects(self.client.post("/login/", {
            "email": "seller@example.test", "pin": "8956",
        }), "/")

    def test_recovery_unknown_email_never_sends(self):
        result = self.client.post("/password-reset/", {"email": "missing@example.test"})
        self.assertRedirects(result, "/auth/code/")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.client.post("/auth/code/", {"code": "0000"}).status_code, 200)

    def test_login_pin_locks_out_after_five_failed_attempts(self):
        self._create()
        self.client.post("/logout/")
        for unused in range(5):
            self.assertEqual(self.client.post("/login/", {
                "email": "seller@example.test", "pin": "0000",
            }).status_code, 200)
        throttle = EmailPinLoginThrottle.objects.get(email="seller@example.test")
        self.assertEqual(throttle.attempts, 5)
        self.assertTrue(throttle.locked_until > timezone.now())
        self.assertEqual(self.client.post("/login/", {
            "email": "seller@example.test", "pin": "6184",
        }).status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_simple_pin_rejected(self):
        self._send()
        code = re.search(r"Код: (\d{4})", mail.outbox[0].body).group(1)
        self.client.post("/auth/code/", {"code": code})
        self.assertEqual(self.client.post("/auth/pin/", {
            "pin": "1111", "confirm_pin": "1111", "accept_offer":"on", "accept_data":"on", "legal_edition":"1.5",
        }).status_code, 200)
        self.assertFalse(User.objects.filter(email="seller@example.test").exists())


    def test_otp_preserves_leading_zeroes(self):
        from unittest.mock import patch
        with patch("guard.email_pin.secrets.randbelow", return_value=7):
            code = self._send()
        self.assertEqual(code, "0007")
        self.assertRedirects(self.client.post("/auth/code/", {"code": code}), "/auth/pin/")

    def test_new_pin_requires_exactly_four_digits(self):
        self._send()
        code = re.search(r"Код: (\d{4})", mail.outbox[0].body).group(1)
        self.client.post("/auth/code/", {"code": code})
        result = self.client.post("/auth/pin/", {
            "pin": "123456", "confirm_pin": "123456", "accept_offer":"on", "accept_data":"on", "legal_edition":"1.5",
        })
        self.assertEqual(result.status_code, 200)
        self.assertFalse(User.objects.filter(email="seller@example.test").exists())
