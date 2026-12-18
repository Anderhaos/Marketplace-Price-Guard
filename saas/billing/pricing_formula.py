"""Versioned draft pricing. Integer kopecks/basis points, no live checkout.

Only the existing provider price selection can supply scheduled WB read costs.
Missing resource families are explicit unknowns, not an invoice or a hard budget.
"""
from dataclasses import dataclass
from fractions import Fraction
from django.core.exceptions import ValidationError
from django.utils import timezone

from .api_usage import classify_revision
from .api_budget import package_bound
from .models import MarketplacePriceSelection, OwnerOperationsSettings

BPS = 10000
PLANS = ("standard", "pro", "smart", "enterprise")
DAYS = 30
MAX_CATALOG = 10_000_000
CURRENT_QUOTE_VERSION = 2


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def validate_policy(policy):
    def invalid(message):
        raise ValidationError(message)
    if not _integer(policy.base_kopecks, 100, 10_000_000):
        invalid("Базовая стоимость должна быть от 1 до 100 000 ₽.")
    plans = policy.plan_coefficients
    if (not isinstance(plans, dict) or "standard" not in plans
            or not set(plans) <= set(PLANS)
            or any(not _integer(v, BPS, 100*BPS) for v in plans.values())):
        invalid("Нужен Standard; коэффициенты известных пакетов от 1 до 100.")
    bands = policy.scale_bands
    if not isinstance(bands, list) or not 1 <= len(bands) <= 100:
        invalid("Задайте от 1 до 100 диапазонов масштаба.")
    previous_min, previous_bps = -1, BPS
    for band in bands:
        if (not isinstance(band, dict) or set(band) != {"min_products", "multiplier_bps"}
                or not _integer(band["min_products"], 0, MAX_CATALOG)
                or not _integer(band["multiplier_bps"], BPS, 100*BPS)
                or band["min_products"] <= previous_min
                or band["multiplier_bps"] < previous_bps):
            invalid("Пороги должны строго возрастать, коэффициенты — не уменьшаться.")
        previous_min, previous_bps = band["min_products"], band["multiplier_bps"]
    if bands[0]["min_products"] != 0:
        invalid("Первый порог должен быть 0 товаров.")
    if not _integer(policy.expense_markup_bps, BPS, 100*BPS):
        invalid("Наценка на расходы: коэффициент от 1 до 100.")
    if not _integer(policy.tolerance_percent, 0, 100):
        invalid("Допустимое превышение: от 0 до 100%.")


def _ceil(value):
    return -(-value.numerator // value.denominator)


@dataclass(frozen=True)
class FormulaResult:
    service_kopecks: int
    resource_kopecks: int | None
    total_kopecks: int | None
    scale_bps: int
    tolerated_products: int


def calculate(policy, *, plan, products, resource_costs, version=CURRENT_QUOTE_VERSION):
    """Inclusive price for new quotes; v1 is historical snapshot validation only.

    The resource amount is an internal cost target, not a seller surcharge.
    Unknown resource evidence still blocks an eligible payable quote.
    """
    if type(version) is not int or version not in (1, CURRENT_QUOTE_VERSION):
        raise ValidationError("Неизвестная версия расчёта.")
    validate_policy(policy)
    if not _integer(products, 0, MAX_CATALOG):
        raise ValidationError("Размер полного каталога неизвестен или вне диапазона.")
    if plan not in policy.plan_coefficients:
        raise ValidationError("Коэффициент выбранного пакета не задан.")
    scale = next(b["multiplier_bps"] for b in reversed(policy.scale_bands)
                 if products >= b["min_products"])
    exact = Fraction(policy.base_kopecks * policy.plan_coefficients[plan] * scale, BPS*BPS)
    service = _ceil(exact) if version == 1 else 100 * _ceil(exact / 100)
    costs = tuple(resource_costs)
    if any(v is not None and not _integer(v, 0, 10**15) for v in costs):
        raise ValidationError("Недопустимая себестоимость.")
    resource = None if not costs or any(v is None for v in costs) else _ceil(
        Fraction(sum(costs)*policy.expense_markup_bps, BPS))
    total = None if resource is None else service+resource if version == 1 else service
    return FormulaResult(service, resource, total, scale, products*(100+policy.tolerance_percent)//100)


def exceeds_paid_volume(policy, *, paid_products, observed_products):
    """Always compare to the paid snapshot, not the preceding observation."""
    if not all(_integer(v, 0, MAX_CATALOG) for v in (paid_products, observed_products)):
        raise ValidationError("Неизвестный размер каталога.")
    validate_policy(policy)
    return observed_products > paid_products*(100+policy.tolerance_percent)//100


def selected_price():
    row = MarketplacePriceSelection.objects.select_related("revision").filter(
        marketplace="wb", revision__marketplace="wb",
        revision__effective_date__lte=timezone.localdate()).first()
    return row.revision if row else None


# Exact response-count contracts used by the existing WB readers. Missing or
# changed charge selectors are unknown. All quantities are per 30 days.
READ_METHODS = (
    ("GET", "/api/v2/list/goods/filter", "discounts-prices-api:", "$.data.listGoods[*]", 1000),
    ("POST", "/content/v2/get/cards/list", "content-api:", "$.cards[*]", 100),
)


def scheduled_read_cost(revision, workloads):
    """Aggregate one scenario by provider package, never per-request reserve.

    workloads: iterable of (verified product count, price interval, card interval).
    No writes, retries, promotions, accelerated reads or infrastructure included.
    """
    if revision is None:
        return None
    packages = {}
    for products, prices, cards in workloads:
        if not _integer(products, 0, MAX_CATALOG) or not all(
                _integer(v, 1, 10080) for v in (prices, cards)):
            return None
        for (method, path, host, selector, page), minutes in zip(READ_METHODS, (prices, cards)):
            cycles = (DAYS*1440 + minutes-1)//minutes
            classification, _, rule = classify_revision("wb", method, path, host+path, revision)
            # Like the Standard forecast, require explicit tariff terms for
            # both core synchronization methods. An absent rule is not proof
            # of a free catalogue; an explicit zero-price rule is valid.
            if classification != "paid" or not rule:
                return None
            if rule["basis"] == "response" and rule["selector"] == selector:
                units = products*cycles
            elif rule["basis"] == "call":
                # Both adapters read a terminal empty page at exact page multiples.
                units = (products//page+1)*cycles
            else:
                return None
            key = rule["package"]
            terms = (rule["size"], rule["price_kopecks"])
            if key in packages and packages[key][:2] != terms:
                return None
            previous = packages.get(key, (*terms, 0))[2]
            packages[key] = (*terms, previous+units)
    total = 0
    for size, price, units in packages.values():
        bound = package_bound({"size": size, "price_kopecks": price}, units)
        if bound is None:
            return None
        total += bound
    return total


def card_interval(price_interval):
    settings = OwnerOperationsSettings.runtime()
    configured = settings.wb_card_refresh_minutes if settings else 0
    return max(price_interval, configured or price_interval)


def customer_workload(user_id, *, wb_only=False):
    """Complete, server-observed catalogue only. No seller-entered quantity."""
    from guard.models import GuardAccount, Product, OzonProduct
    from guard.wb_priority import base_minutes
    connected = GuardAccount.objects.filter(user_id=user_id, token_ciphertext__gt="")
    if wb_only:
        connected = connected.filter(marketplace="wb")
    stores = list(connected.order_by("pk"))
    if not stores:
        return None
    total = 0
    wb = []
    wb_stores = []
    unsupported = False
    for store in stores:
        if (not store.initial_sync_completed_at or store.wb_reconnecting
                or not store.external_store_identity):
            return None
        if store.marketplace not in ("wb", "ozon"):
            return None
        model = Product if store.marketplace == "wb" else OzonProduct
        count = model.objects.filter(account=store, active=True).count()
        count = max(count, store.catalog_required_products or 0)
        total += count
        if store.marketplace == "wb":
            interval = base_minutes(store)
            workload = (count, interval, card_interval(interval))
            wb.append(workload)
            wb_stores.append((store, workload))
        else:
            unsupported = True
    if total > MAX_CATALOG:
        return None
    return dict(products=total, wb=wb, wb_stores=wb_stores, unsupported=unsupported)


def preview(policy, *, plan, products, workloads, revision, unsupported=False):
    """Known read subtotal and core; full quote is intentionally unavailable."""
    read_cost = scheduled_read_cost(revision, workloads) if workloads else (None if unsupported else 0)
    # Ozon/infra/other methods aren't priced in this slice. No complete price.
    result = calculate(policy, plan=plan, products=products, resource_costs=(read_cost, None))
    partial = (calculate(policy, plan=plan, products=products, resource_costs=(read_cost,))
               if read_cost is not None else None)
    return dict(products=products, service_kopecks=result.service_kopecks,
                read_cost_kopecks=read_cost, partial_kopecks=partial.total_kopecks if partial else None,
                total_kopecks=result.total_kopecks, tolerated_products=result.tolerated_products,
                scale_bps=result.scale_bps, unsupported=unsupported)
