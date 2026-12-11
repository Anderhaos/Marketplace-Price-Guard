"""Marketplace HTTP accounting. No request/response data or credentials persisted."""
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
import logging
import re
import time
from urllib.error import HTTPError
from uuid import uuid4

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from .api_pricing import PriceListError, charge_units, match_rule
from .models import MarketplaceAPIAttempt, MarketplacePriceSelection
from . import api_budget

logger = logging.getLogger(__name__)
_SCOPE = ContextVar("marketplace_api_scope", default=None)
_OPTIONAL = ContextVar("marketplace_optional_work", default=False)
_RECONCILIATION = ContextVar("marketplace_reconciliation_work", default=None)
# Only read contracts used by the three existing dedicated receipt verifiers.
_RECONCILIATION_READS = frozenset({
    ("https://advert-api.wildberries.ru","GET","/api/advert/v3/adverts"),
    ("https://feedbacks-api.wildberries.ru","GET","/api/v1/question"),
    ("https://feedbacks-api.wildberries.ru","GET","/api/v1/feedback"),
    ("https://content-api.wildberries.ru","POST","/content/v2/get/cards/list"),
    ("https://content-api.wildberries.ru","POST","/content/v2/cards/error/list"),
})
WB_BASES = frozenset({
    "https://discounts-prices-api.wildberries.ru",
    "https://content-api.wildberries.ru",
    "https://dp-calendar-api.wildberries.ru",
    "https://finance-api.wildberries.ru",
    "https://advert-api.wildberries.ru",
    "https://seller-analytics-api.wildberries.ru",
    "https://supplies-api.wildberries.ru",
    "https://feedbacks-api.wildberries.ru",
})
WB_PATHS = frozenset({
    "/ping", "/api/v2/list/goods/filter", "/api/v2/upload/task",
    "/api/v2/upload/task/size", "/api/v2/upload/task/club-discount", "/api/v2/list/goods/size/nm",
    "/api/v2/history/tasks", "/api/v2/buffer/tasks", "/api/v2/history/goods/task",
    "/api/v2/quarantine/goods",
    "/content/v2/get/cards/list", "/api/v1/calendar/promotions",
    "/api/v1/calendar/promotions/details", "/api/v1/calendar/promotions/nomenclatures",
    "/api/v1/calendar/promotions/upload",
    "/api/finance/v1/sales-reports/list",
})
OZON_PATHS = frozenset({
    "/v3/product/list", "/v3/product/info/list", "/v5/product/info/prices",
    "/v1/roles", "/v1/product/action/timer/status", "/v2/actions/products", "/v1/actions",
    "/v1/product/import/prices", "/v1/product/action/timer/update", "/v2/actions/products/deactivate",
})


class UsageUnavailable(RuntimeError):
    """Signed WB traffic requires a durable pre-request receipt."""


@dataclass(frozen=True)
class Scope:
    customer_id: int
    store_id: int | None = None
    provider_identity: str | None = None


def scope_for(account):
    return Scope(account.user_id, account.pk, account.external_store_identity)


@contextmanager
def use_scope(scope):
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current_scope(explicit=None):
    return explicit if explicit is not None else _SCOPE.get()


@contextmanager
def optional_work():
    """Only trusted server-owned optional jobs may mark shared calls; mandatory onboarding remains base."""
    token=_OPTIONAL.set(True)
    try:
        yield
    finally:
        _OPTIONAL.reset(token)


@contextmanager
def reconciliation_work(scope,*contracts):
    """Only existing, authorized sent-receipt verifiers enter this context.

    The exception is monetary headroom only, restricted to exact read
    contracts and the selected server scope. Hard caps, unknown prices,
    rate gates and emergency stop remain in force. Never mark a write.
    """
    allowed=frozenset(contracts)
    if scope is None or current_scope()!=scope or not allowed or not allowed<=_RECONCILIATION_READS:
        raise UsageUnavailable("Invalid reconciliation scope or read contract")
    token=_RECONCILIATION.set((scope,allowed))
    try:
        yield
    finally:
        _RECONCILIATION.reset(token)


def is_optional_request(base,method,path,body,*,scope=None):
    """Dedicated Smart adapters plus explicit server job context and selected-card reads.
    Shared Standard audit methods stay in the base budget; recovery is not a new job.
    """
    recovery=_RECONCILIATION.get()
    if recovery and recovery[0]==current_scope(scope) and (base,method,path) in recovery[1]:
        return False
    if _OPTIONAL.get():
        return True
    if base in ("https://advert-api.wildberries.ru","https://seller-analytics-api.wildberries.ru",
                "https://supplies-api.wildberries.ru","https://feedbacks-api.wildberries.ru"):
        return True
    if base=="https://content-api.wildberries.ru":
        if path.startswith(("/content/v2/object/charcs/","/content/v2/cards/")):
            return True
        if method=="POST" and path=="/content/v2/get/cards/list" and isinstance(body,dict):
            options=body.get("settings")
            filters=options.get("filter") if isinstance(options,dict) else None
            return isinstance(filters,dict) and "textSearch" in filters
    return False


def db_alias():
    return settings.MARKETPLACE_API_USAGE_ALIAS


def endpoint_label(marketplace, base, path):
    if marketplace == "wb" and base in WB_BASES:
        if path == "/api/finance/v1/sales-reports/detailed" and base=="https://finance-api.wildberries.ru":
            return "finance-api:"+path
        if base=="https://advert-api.wildberries.ru":
            return "advert-api:"+path if path in ("/api/advert/v3/adverts","/api/advert/v4/fullstats","/api/advert/v2/budget","/adv/v0/pause") else "(неизвестный метод)"
        if base=="https://seller-analytics-api.wildberries.ru":
            return "seller-analytics-api:"+path if path in ("/api/analytics/v3/sales-funnel/products","/api/analytics/v3/sales-funnel/products/history","/api/v2/search-report/product/search-texts","/api/v2/stocks-report/products/products","/api/analytics/v1/stocks-report/wb-warehouses","/api/analytics/v1/order-feed") else "(неизвестный метод)"
        if base=="https://supplies-api.wildberries.ru":
            return "supplies-api:"+path if path=="/api/v1/supplies" else "(неизвестный метод)"
        if base=="https://feedbacks-api.wildberries.ru":
            return "feedbacks-api:"+path if path in ("/api/v1/questions","/api/v1/feedbacks","/api/v1/question","/api/v1/feedback","/api/v1/feedbacks/answer") else "(неизвестный метод)"
        if base=="https://content-api.wildberries.ru":
            if path in ("/content/v2/cards/update","/content/v2/cards/error/list"):
                return "content-api:"+path
            if re.fullmatch(r"/content/v2/object/charcs/[0-9]+",path):
                return "content-api:/content/v2/object/charcs/{subjectId}"
        if path in WB_PATHS:
            return base.removeprefix("https://").split(".")[0] + ":" + path
        if base == "https://finance-api.wildberries.ru" and re.fullmatch(r"/api/finance/v1/sales-reports/detailed/[0-9]+", path):
            return "finance-api:/api/finance/v1/sales-reports/detailed/{reportId}"
    if marketplace == "ozon" and base == "https://api-seller.ozon.ru" and path in OZON_PATHS:
        return path
    return "(неизвестный метод)"


def _pricing(marketplace, method, path, label):
    if marketplace != "wb" or label == "(неизвестный метод)":
        return "unknown", None, None
    selected = MarketplacePriceSelection.objects.using(db_alias()).select_related("revision").filter(
        marketplace="wb").first()
    return classify_revision(marketplace,method,path,label,selected.revision if selected else None)

def classify_revision(marketplace,method,path,label,revision,*,today=None):
    """Same classification for request admission and an immutable reporting snapshot."""
    if marketplace!="wb" or label=="(неизвестный метод)" or not revision or revision.marketplace!=marketplace:
        return "unknown",None,None
    if revision.effective_date > (today or timezone.localdate()):
        return "unknown",None,None
    try:
        rule = match_rule(revision.rules, method, path)
    except PriceListError:
        return "unknown", revision.pk, None
    # New advertising endpoints absent from the existing price revision are not proven free.
    if (label.startswith(("advert-api:","seller-analytics-api:","supplies-api:","feedbacks-api:"))
            or label in ("content-api:/content/v2/cards/update","content-api:/content/v2/cards/error/list",
                         "content-api:/content/v2/object/charcs/{subjectId}")) and rule is None:
        return "unknown", revision.pk, None
    return ("paid" if rule else "free"), revision.pk, rule


def _wb_rate_headers(headers):
    """Allowlist numeric quota observations; never persist arbitrary headers."""
    result = {}
    if headers is None:
        return result
    for name in ("X-Ratelimit-Remaining", "X-Ratelimit-Limit",
                 "X-Ratelimit-Reset", "X-Ratelimit-Retry", "Retry-After"):
        value = headers.get(name)
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
            number = int(value)
            if number <= 365 * 86400:
                result[name.lower()] = number
    return result


class Capture:
    def __init__(self, marketplace=None):
        self.marketplace = marketplace
        self.status = None
        self.response_json = None
        self.outcome = "ok"
        self.wb_rate_headers = {}

    def response(self, status, data=None, *, headers=None):
        self.status = status if type(status) is int and 100 <= status <= 599 else None
        self.response_json = data
        if self.marketplace == "wb":
            self.wb_rate_headers = _wb_rate_headers(headers)

    def decoded(self, data, *, business_error=False):
        self.response_json = data
        if business_error:
            self.outcome = "business_error"


@contextmanager
def attempt(marketplace, method, base, path, body=None, *, scope=None,
            request_id=None, signed=False, params=None):
    """One durable starting receipt per HTTP attempt, completion once.

    All SaaS entry points bind trusted server-side scope. Missing scope
    fails closed before network, except isolated mocked transport unit tests.
    """
    capture = Capture(marketplace)
    scope = current_scope(scope)
    label = endpoint_label(marketplace, base, path)
    started = time.monotonic()
    event_id = None
    rule = None
    exposure = None
    if scope is None:
        logger.warning("marketplace_api_usage_unbound market=%s", marketplace)
        if signed or settings.MARKETPLACE_API_REQUIRE_SCOPE:
            raise UsageUnavailable("No server scope for marketplace request")
    else:
        try:
            with transaction.atomic(using=db_alias()):
                classification, revision_id, rule = _pricing(marketplace, method, path, label)
                exposure = api_budget.reserve(alias=db_alias(), marketplace=marketplace,
                    classification=classification, rule=rule, method=method, path=path,
                    body=body, params=params, scope=scope, optional=is_optional_request(base,method,path,body,scope=scope))
                event_id = MarketplaceAPIAttempt.objects.using(db_alias()).create(
                    request_id=request_id or uuid4(), started_at=timezone.now(),
                    marketplace=marketplace, method=method, endpoint=label,
                    customer_id=scope.customer_id, store_id=scope.store_id,
                    provider_store_key=api_budget.verified_store_key(scope) if marketplace == "wb" else "",
                    classification=classification, revision_id=revision_id,
                    package=rule["package"] if rule else "",
                    package_size=rule["size"] if rule else None,
                    package_price_kopecks=rule["price_kopecks"] if rule else None,
                    signed=signed, budget_exposure_kopecks=exposure,
                    estimated_max_units=api_budget.estimated_max_units(rule,method,path,body,params),
                ).pk
        except DatabaseError:
            logger.error("marketplace_api_usage_start_failed market=%s", marketplace)
            if signed or marketplace == "wb":
                # Cannot verify an owner budget during a DB fault. Fail
                # closed rather than let unmetered paid WB traffic escape.
                raise UsageUnavailable("Cannot persist WB request receipt") from None
    try:
        yield capture
    except HTTPError as exc:
        capture.response(exc.code, headers=exc.headers)
        capture.outcome = "http_error"
        raise
    except BaseException:
        capture.outcome = ("invalid_response" if capture.status is not None
                           and 200 <= capture.status < 300 else
                           "http_error" if capture.status is not None else "transport_error")
        raise
    finally:
        if event_id is not None:
            units = None
            if capture.status is not None and not 200 <= capture.status < 300:
                units = 0
            elif rule is not None:
                try:
                    units = charge_units(rule, capture.status, request_data=body,
                                         response_data=capture.response_json)
                except (PriceListError, TypeError, ValueError):
                    units = None
            try:
                with transaction.atomic(using=db_alias()):
                    MarketplaceAPIAttempt.objects.using(db_alias()).filter(
                        pk=event_id, outcome="pending").update(
                        finished_at=timezone.now(), status=capture.status,
                        outcome=capture.outcome if capture.status is not None else "transport_unknown",
                        units=units, wb_rate_headers=capture.wb_rate_headers,
                        latency_ms=min(2147483647, max(0, int((time.monotonic()-started)*1000))),
                        budget_exposure_kopecks=api_budget.settled_bound(rule, exposure, capture.status, units),
                    )
            except DatabaseError:
                # The pre-request pending row survives; do not retry an upstream operation.
                logger.error("marketplace_api_usage_finish_failed market=%s receipt=%s",
                             marketplace, event_id)


def purge_expired_attempts(*, now=None, limit=5000):
    cutoff = (now or timezone.now()) - timedelta(days=90)
    qs = MarketplaceAPIAttempt.objects.using(db_alias())
    ids = list(qs.filter(started_at__lt=cutoff).order_by("started_at", "pk")
               .values_list("pk", flat=True)[:max(1, min(5000, limit))])
    if ids:
        qs.filter(pk__in=ids).delete()
    return len(ids)


def _rubles(kopecks):
    return f"{Decimal(kopecks.numerator) / Decimal(kopecks.denominator) / 100:.2f}"


def _bucket():
    return dict(attempts=0, paid=0, free=0, unknown=0, failed=0, limited=0, signed=0,
                pending=0, unattributed=0, units=0, marginal=Fraction(0))


def _add(bucket, row):
    bucket["attempts"] += 1
    bucket[row.classification if row.classification in ("paid", "free") else "unknown"] += 1
    bucket["failed"] += int(row.outcome not in ("ok", "pending"))
    bucket["limited"] += int(row.status == 429)
    bucket["signed"] += int(row.signed)
    bucket["pending"] += int(row.outcome == "pending")
    bucket["unattributed"] += int(row.store_id is None)
    if row.classification == "paid" and row.units is not None and row.package_size:
        bucket["units"] += row.units
        bucket["marginal"] += Fraction(row.units * row.package_price_kopecks, row.package_size)


def _render_bucket(key, bucket):
    return {"label": key, **bucket, "marginal_rub": _rubles(bucket["marginal"])}


def package_step(remaining, opened_day, day, units, size):
    """Replay one known quantity into the shared package pool.

    Preserve the old pool's expiry/size semantics across price revisions.
    Return remaining units, opening date and number of newly opened packages.
    """
    if (day - opened_day).days >= 30:
        remaining = 0
    if units <= remaining:
        return remaining - units, opened_day, 0
    units -= remaining
    count = (units + size - 1) // size
    return count * size - units, day, count


def usage_report(*, now=None, limit=100000):
    """Local estimate: replay earlier observations to model shared package openings.

    An already opened package retains its remaining capacity across price
    revisions. New packages use the revision observed on the new request.
    Concurrent provider completion order is unknown; this is not settlement.
    """
    now = now or timezone.now()
    today = timezone.localdate(now)
    start = today - timedelta(days=29)
    cutoff = now - timedelta(days=61)
    rows = list(MarketplaceAPIAttempt.objects.filter(started_at__gte=cutoff,
                started_at__lte=now).order_by("started_at", "pk")[:limit+1])
    truncated = len(rows) > limit
    rows = rows[:limit]
    totals = _bucket()
    groups = {name: defaultdict(_bucket) for name in ("methods", "packages", "stores", "customers")}
    opened = {}
    liability = Fraction(0)
    unknown_units = 0
    for row in rows:
        day = timezone.localdate(row.started_at)
        in_period = day >= start
        if in_period:
            _add(totals, row)
            if row.status is None or row.outcome == "pending" or (row.classification == "paid" and row.units is None):
                unknown_units += 1
            _add(groups["methods"][row.marketplace + " " + row.method + " " + row.endpoint], row)
            _add(groups["packages"][row.marketplace + " " + (row.package or row.classification)], row)
            _add(groups["stores"][str(row.store_id) if row.store_id is not None else "Не привязан"], row)
            _add(groups["customers"][str(row.customer_id) if row.customer_id is not None else "Не привязан"], row)
        if row.classification != "paid" or not row.units or not row.package_size:
            continue
        key = (row.marketplace, row.package)
        remaining, opened_day = opened.get(key, (0, day))
        remaining, opened_day, packages = package_step(
            remaining, opened_day, day, row.units, row.package_size,
        )
        opened[key] = (remaining, opened_day)
        if in_period:
            liability += packages * row.package_price_kopecks
    result = {}
    for name, group in groups.items():
        items = sorted(group.items(), key=lambda item: (-item[1]["attempts"], item[0]))
        result[name] = [_render_bucket(key, bucket) for key, bucket in items[:100]]
    return {
        **result, "total": _render_bucket("Всего", totals),
        "start": start, "end": today, "unknown_units": unknown_units,
        "package_liability_rub": None if truncated else _rubles(liability),
        "truncated": truncated,
        "earliest_observation": rows[0].started_at if rows else None,
        "coverage": "Локальные наблюдения; пропуски при недоступности БД и предыдущий трафик не восстановлены.",
    }
