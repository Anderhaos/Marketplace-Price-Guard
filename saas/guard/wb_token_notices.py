"""Local WB JWT-expiration reminders; no provider call or credential output."""
from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from billing.access import feature_disabled_for_active_plan
from .crypto import decrypt_token
from .models import GuardAccount,GuardEvent
from .wb import get_token_expiry


def expiry_for_account(account):
    if account.marketplace!="wb" or not account.token_ciphertext:
        return None
    try:
        return get_token_expiry(decrypt_token(account.token_ciphertext))
    except (ValueError,TypeError,ImproperlyConfigured):
        return None


def queue_token_notices(*,now=None):
    now=now or timezone.now()
    count=0
    stores=GuardAccount.objects.filter(marketplace="wb",user__is_active=True,
        user__is_superuser=False).exclude(token_ciphertext="").order_by("pk")
    for store in stores.iterator(chunk_size=100):
        expiry=expiry_for_account(store)
        if expiry is None or expiry>now+timedelta(days=7):
            continue
        stage="expired" if expiry<=now else "soon"
        if feature_disabled_for_active_plan(store.user_id,"notifications",at=now):
            continue
        # Lock only a candidate, and verify rotation did not occur while
        # decrypting. Dedupe by claimed expiry and warning stage, not token.
        with transaction.atomic():
            current=GuardAccount.objects.select_for_update().filter(pk=store.pk,
                user_id=store.user_id,token_ciphertext=store.token_ciphertext).first()
            if current is None:
                continue
            stamp=expiry.isoformat()
            if GuardEvent.objects.filter(account=current,kind="token_warning",
                    details__expiry=stamp,details__stage=stage).exists():
                continue
            message=("Срок действия API-токена WB истёк. Защита не подтверждена; замените ключ."
                if stage=="expired" else
                "Срок действия API-токена WB истекает в течение 7 дней. Замените ключ заранее.")
            GuardEvent.objects.create(account=current,kind="token_warning",message=message,
                details={"expiry":stamp,"stage":stage})
            count+=1
    return count
