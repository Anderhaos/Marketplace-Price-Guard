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
from uuid import UUID, uuid4

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from .api_usage import db_alias
from .models import WBRateWindow,MarketplaceAPIAttempt,OwnerWBServiceSecret

logger = logging.getLogger(__name__)

PRICE_HOST = "https://discounts-prices-api.wildberries.ru"
PRICE_METHODS = frozenset({
    ("GET", "/api/v2/list/goods/filter"),
    ("POST", "/api/v2/list/goods/filter"),
    ("POST", "/api/v2/upload/task"),
    ("POST", "/api/v2/upload/task/size"),
    ("POST", "/api/v2/upload/task/club-discount"),
    ("GET", "/api/v2/list/goods/size/nm"),
    ("GET", "/api/v2/quarantine/goods"),
    ("GET", "/api/v2/history/tasks"),
    ("GET", "/api/v2/buffer/tasks"),
    ("GET", "/api/v2/history/goods/task"),
})
# WB documents 4 requests/hour, one per 15 min for the basic price group.
# Preserve NoSale's existing 16-minute conservative spacing.
PRICE_INTERVAL = timedelta(minutes=16)
CONTENT_HOST = "https://content-api.wildberries.ru"
PROMO_HOST = "https://dp-calendar-api.wildberries.ru"
FINANCE_HOST = "https://finance-api.wildberries.ru"
FINANCE_PERIOD_PATH = "/api/finance/v1/sales-reports/detailed"
FINANCE_SIGNED_INTERVAL = timedelta(seconds=75)
CONTENT_INTERVAL = timedelta(seconds=1)
PROMO_INTERVAL = timedelta(minutes=65)
PROMO_METHODS = frozenset({
    ("GET","/api/v1/calendar/promotions"),
    ("GET","/api/v1/calendar/promotions/details"),
    ("GET","/api/v1/calendar/promotions/nomenclatures"),
    ("POST","/api/v1/calendar/promotions/upload"),
})
# Official signed basic profile: 10 requests/6s, 600ms interval, burst 5.
# Deliberately use 700ms and no bursts as a conservative local policy.
SIGNED_PRICE_INTERVAL = timedelta(milliseconds=700)
# Stable service-wide key: neither seller nor secret rotation creates capacity.
SIGNED_PRICE_KEY = sha256(b"wb:registered:prices").hexdigest()
UNKNOWN_RESPONSE_PAUSE = timedelta(hours=1)
PENDING_RECHECK_SECONDS = 60
PENDING_FIELDS = ("pending_request", "pending_since", "pending_customer_id", "pending_store_id")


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
    observation_id: UUID | None = None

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


PROFILE_EVIDENCE_AGE=timedelta(hours=24)


def profile_evidence(scope, group, *, now=None):
    """A recent actual signed response for the same verified seller/group.

    Secret rotation invalidates old observations. A known smaller current
    burst must not be hidden by an earlier larger one. Missing observations
    retain the conservative base profile. Financial attribution remains a
    separate explicit release gate; this is only technical evidence.
    """
    identity=getattr(scope,"provider_identity",None)
    prefixes={"prices":"discounts-prices-api:","calendar":"dp-calendar-api:"}
    if not isinstance(identity,str) or not re.fullmatch(r"[a-f0-9]{64}",identity) or group not in prefixes:
        return False
    now=now or timezone.now()
    try:
        config=OwnerWBServiceSecret.objects.using(db_alias()).filter(pk=1,enabled=True).exclude(
            encrypted_secret="").values("updated_at").first()
        if config is None:
            return False
        cutoff=max(now-PROFILE_EVIDENCE_AGE,config["updated_at"])
        observations=MarketplaceAPIAttempt.objects.using(db_alias()).filter(
            marketplace="wb",provider_store_key=identity,signed=True,
            endpoint__in=[prefixes[group]+path for method,path in
                (PRICE_METHODS if group=="prices" else PROMO_METHODS) if method=="GET"],
            method="GET",status__gte=200,status__lt=300,
            outcome="ok",started_at__gte=cutoff,started_at__lte=now,
        ).order_by("-started_at","-pk").values_list("wb_rate_headers",flat=True)[:20]
        for headers in observations:
            if not isinstance(headers,dict):
                continue
            limit=headers.get("x-ratelimit-limit")
            remaining=headers.get("x-ratelimit-remaining")
            if type(limit) is not int:
                continue
            # The documented base burst is 1, signed base burst is 5.
            # Do not infer extra capacity beyond the documented profile.
            if limit<5:
                return False
            if type(remaining) is int and 2<=remaining<=limit:
                return True
        return False
    except DatabaseError:
        return False


def signed_profile_ready(token, scope, *, group="prices"):
    """Scheduler eligibility; transport checks actual signing and evidence."""
    if not (settings.SAAS_WB_SHARED_PRICE_GATE_READY and settings.SAAS_WB_SIGNED_PRICE_PROFILE_READY):
        return False
    if not scope or not isinstance(scope.provider_identity,str) or not re.fullmatch(r"[a-f0-9]{64}",scope.provider_identity):
        return False
    from guard.wb import get_token_type
    from .wb_service_secret import header_for, SecretUnavailable
    if get_token_type(token) != "base":
        return False
    try:
        host={"prices":PRICE_HOST,"calendar":PROMO_HOST}.get(group)
        return bool(host and header_for(host,token,scope=scope) and profile_evidence(scope,group))
    except SecretUnavailable:
        return False


def reserve(token_type, base, method, path, scope, *, signed=False, now=None, track_response=True, require_accelerated=False):
    """All network callers track response; false is for synthetic quota tests."""

    if token_type != "base":
        if require_accelerated:
            raise RateGateUnavailable("Verified accelerated basic profile required")
        return None
    if base == PRICE_HOST and (method,path) in PRICE_METHODS:
        group, slow, fast = "prices", PRICE_INTERVAL, SIGNED_PRICE_INTERVAL
    elif base == CONTENT_HOST and (method,path) == ("POST","/content/v2/get/cards/list"):
        # Listings have their own documented 80/min, 750ms interval.
        group, slow, fast = "listings", CONTENT_INTERVAL, CONTENT_INTERVAL
    elif base == PROMO_HOST and (method,path) in PROMO_METHODS:
        # Calendar GET list/details and nomenclatures share a local group.
        # Apply the stricter documented basic list/details limit to all.
        group, slow, fast = "calendar", PROMO_INTERVAL, SIGNED_PRICE_INTERVAL
    elif base == FINANCE_HOST and (method,path) == ("POST",FINANCE_PERIOD_PATH):
        # Independent reviewed Finance fence. Never fall back to unsigned
        # traffic (documented two calls/day). Persist the same seller and
        # registered service windows and response fence as other WB calls.
        if not signed or not getattr(settings,"NOSALE_WB_FINANCE_PERIOD_READY",False):
            raise RateGateUnavailable("Signed Finance period profile unavailable")
        group, slow, fast = "finance", FINANCE_SIGNED_INTERVAL, FINANCE_SIGNED_INTERVAL
    elif base=="https://advert-api.wildberries.ru" and (method,path) in (
            ("GET","/api/advert/v3/adverts"),("GET","/api/advert/v4/fullstats"),("POST","/api/advert/v2/budget")):
        if not signed or not getattr(settings,"NOSALE_SMART_ADS_READY",False):
            raise RateGateUnavailable("Signed advertising profile unavailable")
        # A single conservative window across all three read methods.
        group, slow, fast = "advertising", timedelta(seconds=75), timedelta(seconds=75)
    elif base=="https://advert-api.wildberries.ru" and (method,path)==("GET","/adv/v0/pause"):
        if not signed or not getattr(settings,"NOSALE_SMART_ADS_PAUSE_READY",False):
            raise RateGateUnavailable("Advertising pause profile unavailable")
        group, slow, fast = "advertising", timedelta(seconds=75), timedelta(seconds=75)
    elif base=="https://seller-analytics-api.wildberries.ru" and method=="POST" and path in (
            "/api/analytics/v3/sales-funnel/products","/api/analytics/v3/sales-funnel/products/history","/api/v2/search-report/product/search-texts"):
        if not signed or not getattr(settings,"NOSALE_SMART_ANALYTICS_READY",False):
            raise RateGateUnavailable("Signed analytics profile unavailable")
        group, slow, fast = "analytics", timedelta(seconds=75), timedelta(seconds=75)
    elif base=="https://seller-analytics-api.wildberries.ru" and method=="POST" and path in ("/api/v2/stocks-report/products/products","/api/analytics/v1/stocks-report/wb-warehouses","/api/analytics/v1/order-feed"):
        if not signed or not getattr(settings,"NOSALE_SMART_FULFILLMENT_READY",False):
            raise RateGateUnavailable("Signed fulfillment analytics profile unavailable")
        group, slow, fast = "analytics", timedelta(seconds=75), timedelta(seconds=75)
    elif base=="https://supplies-api.wildberries.ru" and (method,path)==("POST","/api/v1/supplies"):
        if not signed or not getattr(settings,"NOSALE_SMART_FULFILLMENT_READY",False):
            raise RateGateUnavailable("Signed supplies profile unavailable")
        group, slow, fast = "supplies", timedelta(seconds=75), timedelta(seconds=75)
    elif base=="https://feedbacks-api.wildberries.ru" and method=="GET" and path in ("/api/v1/questions","/api/v1/feedbacks","/api/v1/question","/api/v1/feedback"):
        if not signed or not getattr(settings,"NOSALE_SMART_CONTENT_READY",False):
            raise RateGateUnavailable("Signed feedback profile unavailable")
        group, slow, fast = "feedbacks", timedelta(seconds=5), timedelta(seconds=5)
    elif base=="https://feedbacks-api.wildberries.ru" and (method,path) in (
            ("PATCH","/api/v1/questions"),("POST","/api/v1/feedbacks/answer")):
        if not signed or not getattr(settings,"NOSALE_SMART_REPLY_READY",False) or settings.SAAS_WB_READ_ONLY:
            raise RateGateUnavailable("Signed reply write profile unavailable")
        group, slow, fast = "feedbacks", timedelta(seconds=5), timedelta(seconds=5)
    elif base==CONTENT_HOST and method=="GET" and re.fullmatch(r"/content/v2/object/charcs/[0-9]+",path):
        if not signed or not getattr(settings,"NOSALE_SMART_CONTENT_READY",False):
            raise RateGateUnavailable("Signed content schema unavailable")
        group, slow, fast = "content_schema", timedelta(seconds=10), timedelta(seconds=10)
    elif base==CONTENT_HOST and (method,path)==("POST","/content/v2/cards/error/list"):
        if not signed or not getattr(settings,"NOSALE_SMART_CONTENT_READY",False):
            raise RateGateUnavailable("Signed content errors unavailable")
        group, slow, fast = "content_errors", timedelta(seconds=10), timedelta(seconds=10)
    elif base==CONTENT_HOST and (method,path)==("POST","/content/v2/cards/update"):
        if not signed or not getattr(settings,"NOSALE_SMART_CARD_EDIT_READY",False) or settings.SAAS_WB_READ_ONLY:
            raise RateGateUnavailable("Signed content write unavailable")
        group, slow, fast = "content_update", timedelta(seconds=10), timedelta(seconds=10)
    else:
        return None
    key = _window_key(scope,group)
    # Signing alone does not establish the provider's actual extended quota.
    accelerated = (signed and settings.SAAS_WB_SIGNED_PRICE_PROFILE_READY and
                   (group=="listings" or profile_evidence(scope,group,now=now)))
    if require_accelerated and (group!="prices" or not accelerated):
        raise RateGateUnavailable("Verified accelerated price profile required")
    interval = fast if accelerated else slow
    service_key = sha256(("wb:registered:"+group).encode()).hexdigest() if signed else None
    intervals = {key:interval}
    if service_key:
        intervals[service_key] = fast
    supplied_now = now
    now = now or timezone.now()
    observation_id = uuid4() if track_response else None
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
            if any(row.pending_request is not None for row in rows.values()):
                # No timeout can prove the provider's missing rate headers.
                raise RateDeferred(max(PENDING_RECHECK_SECONDS,
                                       math.ceil((next_at-stamp).total_seconds())))
            if next_at > stamp:
                raise RateDeferred(max(1, math.ceil((next_at-stamp).total_seconds())))
            for window_key, row in rows.items():
                row.next_at = stamp + intervals[window_key]
                if observation_id:
                    row.pending_request = observation_id
                    row.pending_since = stamp
                    row.pending_customer_id = scope.customer_id
                    row.pending_store_id = scope.store_id
                row.save(using=db_alias(), update_fields=["next_at", "updated_at", *PENDING_FIELDS])
    except DatabaseError:
        raise RateGateUnavailable("Cannot persist WB rate reservation") from None
    return Reservation(key, interval, service_key, observation_id)


def _seconds(headers, name):
    value = headers.get(name) if headers else None
    if value is None:
        return None
    try:
        value = int(value)
        return value if 0 <= value <= 86400 * 365 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _finish(reservation, until=None):
    if reservation is None:
        return
    try:
        # All windows are completed together; a failed commit leaves the
        # pre-network fence intact in the independent database connection.
        with transaction.atomic(using=db_alias()):
            qs = WBRateWindow.objects.using(db_alias())
            rows = list(qs.select_for_update().filter(key__in=reservation.keys).order_by("key"))
            if len(rows) != len(reservation.keys):
                raise RateGateUnavailable("WB rate reservation missing")
            if reservation.observation_id and any(
                    row.pending_request != reservation.observation_id for row in rows):
                # Never clear a newer reservation using a delayed response.
                raise RateGateUnavailable("WB rate observation is no longer current")
            for row in rows:
                fields = ["updated_at"]
                if until is not None and row.next_at < until:
                    row.next_at = until
                    fields.append("next_at")
                if reservation.observation_id:
                    for field in PENDING_FIELDS:
                        setattr(row, field, None)
                    fields.extend(PENDING_FIELDS)
                row.save(using=db_alias(), update_fields=fields)
    except DatabaseError:
        raise RateGateUnavailable("Cannot persist WB provider cooldown") from None


def cancel_unsent(reservation):
    """No provider call was made; preserve the reserved time, clear its fence."""
    if reservation is not None and reservation.observation_id:
        _finish(reservation)


def observe(reservation, status, headers, *, now=None):
    """Persist provider pause and clear response fence in a single transaction."""
    if reservation is None:
        return
    now = now or timezone.now()
    delay = None
    if status == 429:
        candidates = [_seconds(headers, name) for name in ("X-Ratelimit-Retry", "Retry-After")]
        delay = max((value for value in candidates if value is not None), default=3600)
    elif _seconds(headers, "X-Ratelimit-Remaining") == 0:
        delay = _seconds(headers, "X-Ratelimit-Reset")
        if delay is None:
            delay = 3600
    elif status is None and reservation.observation_id:
        # A transport failure may hide a provider response; do not retry
        # immediately. This fallback is conservative local policy, not proof.
        delay = int(UNKNOWN_RESPONSE_PAUSE.total_seconds())
    until = now + timedelta(seconds=delay + 5) if delay is not None else None
    if until is not None or reservation.observation_id:
        _finish(reservation, until)


def release_pending(observation_id, *, audit):
    """Owner-confirmed recovery of a lost observation; never accelerate quota."""
    try:
        observation_id = UUID(observation_id)
    except (ValueError, TypeError, AttributeError):
        raise RateGateUnavailable("Некорректный идентификатор запроса WB.") from None
    # Owner audit and row release must be atomic in the same default DB.
    with transaction.atomic():
        rows = list(WBRateWindow.objects.select_for_update().filter(
            pending_request=observation_id).order_by("key"))
        now = timezone.now()
        if not rows:
            raise RateGateUnavailable("Запрос уже обработан.")
        if any(not row.pending_since or row.pending_since > now-timedelta(minutes=15) for row in rows):
            raise RateGateUnavailable("Запрос ещё может выполняться; проверка пока недоступна.")
        for row in rows:
            audit(row)
            row.next_at = max(row.next_at, now+UNKNOWN_RESPONSE_PAUSE)
            for field in PENDING_FIELDS:
                setattr(row, field, None)
            row.save(update_fields=["next_at", "updated_at", *PENDING_FIELDS])


def purge_expired(*, now=None, limit=5000):
    """Only expired, inactive windows; a future provider cooldown survives."""
    cutoff = (now or timezone.now()) - timedelta(days=90)
    qs = WBRateWindow.objects.using(db_alias())
    ids = list(qs.filter(next_at__lt=cutoff, updated_at__lt=cutoff, pending_request__isnull=True)
               .order_by("next_at", "pk").values_list("pk", flat=True)[:max(1, min(5000, limit))])
    if not ids:
        return 0
    count, _ = qs.filter(pk__in=ids, next_at__lt=cutoff, updated_at__lt=cutoff, pending_request__isnull=True).delete()
    return count
