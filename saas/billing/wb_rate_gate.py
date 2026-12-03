"""Conservative, durable WB basic-token price quota.

Not a commercial limit. Activation is fenced until resumable inventory and
upload-status flows have been integrated and accepted. No extended quota is
inferred from a service secret or from a successful HTTP response.
"""
from datetime import timedelta
from hashlib import sha256
import math
import logging
import re
from dataclasses import dataclass

from django.db import DatabaseError, transaction
from django.utils import timezone

from .api_usage import db_alias
from .models import WBRateWindow

logger = logging.getLogger(__name__)

PRICE_HOST = "https://discounts-prices-api.wildberries.ru"
PRICE_METHODS = frozenset({
    ("GET", "/api/v2/list/goods/filter"),
    ("POST", "/api/v2/upload/task"),
    ("GET", "/api/v2/history/tasks"),
    ("GET", "/api/v2/buffer/tasks"),
    ("GET", "/api/v2/history/goods/task"),
})
# WB documents 4 requests/hour, one per 15 min for the basic price group.
# Preserve NoSale's existing 16-minute conservative spacing.
PRICE_INTERVAL = timedelta(minutes=16)


class RateGateUnavailable(RuntimeError):
    pass


class RateDeferred(RuntimeError):
    def __init__(self, retry_after):
        super().__init__("Local WB rate window has not reopened")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Reservation:
    key: str
    interval: timedelta


def _window_key(scope, group):
    # This identity comes from the existing server-owned, connected store,
    # never from a browser parameter or an unverified candidate JWT.
    identity = scope.provider_identity if scope else None
    if not identity or not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise RateGateUnavailable("Verified WB store identity required")
    return sha256(("wb:basic:" + group + ":" + identity).encode()).hexdigest()


def reserve(token_type, base, method, path, scope, *, now=None):
    if token_type != "base" or base != PRICE_HOST or (method, path) not in PRICE_METHODS:
        return None
    key = _window_key(scope, "prices")
    supplied_now = now
    now = now or timezone.now()
    try:
        # Same independent autocommit connection as usage receipts. It must
        # not roll back with seller rule/catalog transactions. Unique key +
        # row lock serialize simultaneous processes and credential rotation.
        with transaction.atomic(using=db_alias()):
            qs = WBRateWindow.objects.using(db_alias())
            row, _ = qs.get_or_create(key=key, defaults={"next_at": now})
            row = qs.select_for_update().get(key=row.pk)
            # Sample time after acquiring lock in actual runtime.
            stamp = supplied_now if supplied_now is not None else timezone.now()
            if row.next_at > stamp:
                raise RateDeferred(max(1, math.ceil((row.next_at-stamp).total_seconds())))
            row.next_at = stamp + PRICE_INTERVAL
            row.save(using=db_alias(), update_fields=["next_at", "updated_at"])
    except DatabaseError:
        raise RateGateUnavailable("Cannot persist WB rate reservation") from None
    return Reservation(key, PRICE_INTERVAL)


def _seconds(headers, name):
    value = headers.get(name) if headers else None
    if value is None:
        return None
    try:
        value = int(value)
        return value if 0 <= value <= 86400 * 365 else None
    except (ValueError, TypeError, OverflowError):
        return None


def observe(reservation, status, headers, *, now=None):
    """Provider cooldown can only extend an already reserved window."""
    if reservation is None:
        return
    now = now or timezone.now()
    delay = None
    if status == 429:
        delay = _seconds(headers, "X-Ratelimit-Retry")
        if delay is None:
            delay = _seconds(headers, "Retry-After")
        if delay is None:
            delay = 3600
    elif _seconds(headers, "X-Ratelimit-Remaining") == 0:
        delay = _seconds(headers, "X-Ratelimit-Reset")
    if delay is None:
        return
    until = now + timedelta(seconds=delay + 5)
    try:
        # Conditional update is atomic; a later response cannot shorten a
        # longer cooldown established by a different worker.
        WBRateWindow.objects.using(db_alias()).filter(
            key=reservation.key, next_at__lt=until,
        ).update(next_at=until, updated_at=timezone.now())
    except DatabaseError:
        raise RateGateUnavailable("Cannot persist WB provider cooldown") from None


def purge_expired(*, now=None, limit=5000):
    """Only expired, inactive windows; a future provider cooldown survives."""
    cutoff = (now or timezone.now()) - timedelta(days=90)
    qs = WBRateWindow.objects.using(db_alias())
    ids = list(qs.filter(next_at__lt=cutoff, updated_at__lt=cutoff)
               .order_by("next_at", "pk").values_list("pk", flat=True)[:max(1, min(5000, limit))])
    if not ids:
        return 0
    count, _ = qs.filter(pk__in=ids, next_at__lt=cutoff, updated_at__lt=cutoff).delete()
    return count
