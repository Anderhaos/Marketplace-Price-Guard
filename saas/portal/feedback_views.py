"""Authenticated early-access feedback; recipient never comes from the client."""
import logging
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from guard.models import FeedbackRateGate

_log = logging.getLogger(__name__)
# Internal routing only; not rendered, returned to the browser or exposed in JS.
_FEEDBACK_RECIPIENT = "office@svdev.pro"


class FeedbackForm(forms.Form):
    email = forms.EmailField(max_length=254)
    subject = forms.CharField(max_length=120)
    message = forms.CharField(max_length=5000)

    def clean_subject(self):
        subject = self.cleaned_data["subject"]
        if any(c in subject for c in ("\r", "\n", "\x00")):
            raise forms.ValidationError("Укажите тему одной строкой.")
        return subject


def _reserve_attempt(user_id):
    """Serialize per-account attempts; do not hold DB locks during SMTP."""
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user_id)
        now = timezone.now()
        gate, _ = FeedbackRateGate.objects.get_or_create(user_id=user_id)
        if gate.last_attempt_at and now - gate.last_attempt_at < timedelta(seconds=30):
            return False
        if now - gate.window_started_at >= timedelta(hours=1):
            gate.window_started_at = now
            gate.attempts = 0
        if gate.attempts >= 5:
            return False
        gate.last_attempt_at = now
        gate.attempts += 1
        gate.save(update_fields=["window_started_at", "last_attempt_at", "attempts"])
        return True


@require_POST
@never_cache
def submit_feedback(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Войдите в аккаунт и повторите отправку."}, status=401)
    form = FeedbackForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"error": "Проверьте email, тему (до 120 символов) и сообщение (до 5000 символов)."}, status=400)
    if not _reserve_attempt(request.user.pk):
        return JsonResponse({"error": "Слишком много сообщений. Попробуйте немного позже."}, status=429)
    data = form.cleaned_data
    body = (
        "NoSale — обратная связь раннего доступа\n\n"
        f"Адрес для ответа: {data['email']}\n"
        f"Аккаунт: {request.user.email}\n"
        f"Тема: {data['subject']}\n\n{data['message']}"
    )
    try:
        accepted = send_mail(
            f"NoSale · {data['subject']}", body, settings.DEFAULT_FROM_EMAIL,
            [_FEEDBACK_RECIPIENT], fail_silently=False,
        )
        if accepted != 1:
            raise OSError("Mail backend did not confirm acceptance")
    except Exception:
        # SMTP errors may contain addresses or credentials; do not expose them.
        _log.warning("nosale_feedback_delivery_unconfirmed")
        return JsonResponse({"error": "Не удалось подтвердить отправку. Сообщение сохранено в форме — попробуйте позже."}, status=503)
    return JsonResponse({"ok": True, "message": "Сообщение отправлено. Спасибо за обратную связь!"})
