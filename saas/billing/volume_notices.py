"""Paid-volume warnings using the existing inbox/outbox, no external calls."""
import logging

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, CharField, Exists, IntegerField, OuterRef, Value, When
from django.db.models.functions import Cast, Concat
from django.utils import timezone

from .access import feature_disabled_for_active_plan
from .formula_checkout import paid_volume_status
from .models import AccessGrant, FormulaPaymentSnapshot, OwnerOperationsSettings
from .pricing_formula import customer_workload

logger = logging.getLogger(__name__)


def _active(now):
    return AccessGrant.objects.filter(starts_at__lte=now, ends_at__gt=now,
                                      revoked_at__isnull=True)


def _effective_grant(user_id, now):
    return _active(now).filter(user_id=user_id).order_by(
        Case(When(plan="smart", then=Value(0)), default=Value(1),
             output_field=IntegerField()), "-ends_at", "-pk").first()


def queue_paid_volume_notices(*, now=None):
    """Deduplicate by immutable paid grant; never alter access or price.

    Query only verified-payment candidates with formula snapshots. Stream the
    scan in the notification worker, not the marketplace protection worker.
    Recheck active grant under the customer lock used by bank events.
    """
    from push.models import NotificationPreference, PushMessage
    from push.service import _enqueue_for_devices

    now = now or timezone.now()
    snapshots = FormulaPaymentSnapshot.objects.filter(
        payment__status="paid", payment__plan="standard",
        payment__user_id=OuterRef("user_id"),
    ).annotate(ref=Concat(Value("nosale:tochka:"), Cast("payment_id", CharField()))
    ).filter(ref=OuterRef("source_ref"))
    candidates = _active(now).filter(
        source="payment", plan="standard", user__is_active=True,
        user__is_superuser=False, volume_notice__isnull=True,
    ).filter(Exists(snapshots)).order_by("pk").values_list("pk", "user_id")
    User = get_user_model()
    count = 0
    for grant_id, user_id in candidates.iterator(chunk_size=100):
        with transaction.atomic():
            user = User.objects.select_for_update().filter(
                pk=user_id, is_active=True, is_superuser=False).first()
            if user is None:
                continue
            grant = _effective_grant(user_id, now)
            if grant is None or grant.pk != grant_id:
                continue
            if (PushMessage.objects.filter(volume_grant_id=grant_id).exists()
                    or feature_disabled_for_active_plan(user_id, "notifications", at=now)):
                continue
            workload = customer_workload(user_id, wb_only=True)
            if workload is None:
                continue
            try:
                status = paid_volume_status(grant, workload["products"], now=now)
            except ValidationError:
                logger.warning("invalid_formula_snapshot_for_volume_notice")
                continue
            if status is None or not status["exceeds"]:
                continue
            message, created = PushMessage.objects.get_or_create(
                volume_grant=grant, defaults={
                    "user_id": user_id, "kind": "volume",
                    "title": "Каталог превышает оплаченный объём",
                    "body": (f"Оплачено товаров: {status['paid_products']}. "
                             f"С учётом допуска: {status['tolerated_products']}. "
                             f"Сейчас в каталоге: {status['observed_products']}. "
                             "Стоимость действующего периода и защита не меняются. "
                             "Новый расчёт будет при продлении подписки."),
                    "url": "/notifications/",
                },
            )
            if created:
                operations = OwnerOperationsSettings.runtime()
                if operations and operations.instant_events_enabled:
                    pref, _ = NotificationPreference.objects.get_or_create(user_id=user_id)
                    if pref.instant_enabled:
                        _enqueue_for_devices(message)
                count += 1
    return count
