"""Durable WB price quotas: stable seller windows and a signed service window.

Not a commercial limit. Both rollout and faster seller cadence are fenced.
No extended quota is inferred from a secret or a successful HTTP response.
"""
from datetime import timedelta
from hashlib import sha256
import math
import logging
import re
from dataclasses import dataclass

from django.conf import settings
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
# Official signed basic profile: 10 requests/6s, 600ms interval, burst 5.
# Deliberately use 700ms and no bursts as a conservative local policy.
SIGNED_PRICE_INTERVAL = timedelta(milliseconds=700)
# Stable service-wide key: neither seller nor secret rotation creates capacity.
SIGNED_PRICE_KEY = sha256(b"wb:registered:prices").hexdigest()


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
    service_key: str | None = None

    @property
    def keys(self):
        return (self.key, self.service_key) if self.service_key else (self.key,)


def _window_key(scope, group):
    # This identity comes from the existing server-owned, connected store,
    # never from a browser parameter or an unverified candidate JWT.
    identity = scope.provider_identity if scope else None
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise RateGateUnavailable("Verified WB store identity required")
    return sha256(("wb:basic:" + group + ":" + identity).encode()).hexdigest()


def reserve(token_type, base, method, path, scope, *, signed=False, now=None):
    if token_type != "base" or base != PRICE_HOST or (method, path) not in PRICE_METHODS:
        return None
    key = _window_key(scope, "prices")
    # Signing alone does not establish the provider's actual extended quota.
    interval = SIGNED_PRICE_INTERVAL if (
        signed and settings.SAAS_WB_SIGNED_PRICE_PROFILE_READY
    ) else PRICE_INTERVAL
    service_key = SIGNED_PRICE_KEY if signed else None
    intervals = {key: interval}
    if service_key:
        intervals[service_key] = SIGNED_PRICE_INTERVAL
    supplied_now = now
    now = now or timezone.now()
    try:
        # Reserve both windows in one independent transaction. Stable lock
        # ordering prevents cross-store deadlocks; a denied admission cannot
        # spend the other window. Same seller key preserves prior cooldown.
        with transaction.atomic(using=db_alias()):
            qs = WBRateWindow.objects.using(db_alias())
            rows = {}
            for window_key in sorted(intervals):
                row, _ = qs.get_or_create(key=window_key, defaults={"next_at": now})
                rows[window_key] = qs.select_for_update().get(key=row.pk)
            stamp = supplied_now if supplied_now is not None else timezone.now()
            next_at = max(row.next_at for row in rows.values())
            if next_at > stamp:
                raise RateDeferred(max(1, math.ceil((next_at-stamp).total_seconds())))
            for window_key, row in rows.items():
                row.next_at = stamp + intervals[window_key]
                row.save(using=db_alias(), update_fields=["next_at", "updated_at"])
    except DatabaseError:
        raise RateGateUnavailable("Cannot persist WB rate reservation") from None
    return Reservation(key, interval, service_key)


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
        # A provider header may reflect either the seller or service quota.
        # Apply its pause conservatively to both; never shorten either one.
        with transaction.atomic(using=db_alias()):
            qs = WBRateWindow.objects.using(db_alias())
            for key in sorted(reservation.keys):
                qs.filter(key=key, next_at__lt=until).update(
                    next_at=until, updated_at=timezone.now(),
                )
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
