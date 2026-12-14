"""Conservative admission budget, not the WB settlement ledger.

The upper bound charges a full package for every admitted request, independent
of already open capacity. Pending/unknown outcomes retain the reservation.
Actual modeled shared-package exposure remains in the economics report.
"""
import re
from django.db.models import Q, Sum, F, BigIntegerField
from django.db.models.functions import Coalesce
from django.utils import timezone
from .models import MarketplaceAPIAttempt, OwnerAPIBudgetPolicy
from .api_pricing import entity_count, PriceListError
from .marketplace_limits import selected_limits


class BudgetDenied(RuntimeError):
    pass


class ProtectionBudgetDenied(BudgetDenied):
    """Optional request denied before network to preserve base-budget headroom."""
    pass


def optional_ceiling(cap,percent):
    return None if cap is None else cap*(100-percent)//100


def month_start(now=None):
    local = timezone.localtime(now or timezone.now())
    return local.replace(day=1,hour=0,minute=0,second=0,microsecond=0)


def month_budget_receipts(queryset=None, *, now=None):
    """Conservative cap window, not provider settlement or package lifetime.

    A request begun in a previous month can still consume resources in this
    month. Keep its known reserve until a definite outcome, and count a
    completion crossing the boundary in the new month too. Old completed
    requests wholly before the boundary do not consume the new allowance.
    Only retained local receipts are covered by this policy.
    """
    now = now or timezone.now()
    start = month_start(now)
    qs = MarketplaceAPIAttempt.objects.all() if queryset is None else queryset
    return qs.filter(marketplace="wb", started_at__lte=now).filter(
        Q(started_at__gte=start) |
        (~Q(classification="free") &
            (Q(status__isnull=True) | Q(finished_at__gte=start)))
    )


def package_bound(rule, units):
    if type(units) is not int or units < 0:
        return None
    size = rule["size"]
    price = rule["price_kopecks"]
    if type(size) is not int or size <= 0 or type(price) is not int or price < 0:
        return None
    return ((units + size - 1) // size) * price


def _max_units(rule, method, path, body, params):
    basis = rule["basis"]
    if basis == "call":
        return 1
    if basis == "request":
        try:
            return entity_count(rule["selector"],body)
        except (PriceListError,TypeError,ValueError):
            return None
    # Only verified bounded response shapes; do not invent maximum entities.
    if basis == "response":
        if (method,path,rule["selector"]) in {
            ("GET","/api/v2/list/goods/filter","$.data.listGoods[*]"),
            ("GET","/api/v2/list/goods/size/nm","$.data.listGoods[*]"),
            ("GET","/api/v2/quarantine/goods","$.data.quarantineGoods[*]"),
        }:
            limit = (params or {}).get("limit")
            return limit if type(limit) is int and 1 <= limit <= 1000 else None
        if (method,path,rule["selector"]) == ("POST","/api/v2/list/goods/filter","$.data.listGoods[*]"):
            ids=body.get("nmList") if isinstance(body,dict) and set(body)=={"nmList"} else None
            if (isinstance(ids,list) and 1<=len(ids)<=1000 and
                    all(type(nm) is int and 0<nm<2**63 for nm in ids) and len(set(ids))==len(ids)):
                return len(ids)
            return None
        if (method,path,rule["selector"]) == ("POST","/content/v2/get/cards/list","$.cards[*]"):
            settings_body = body.get("settings") if isinstance(body,dict) else None
            cursor = settings_body.get("cursor") if isinstance(settings_body,dict) else None
            limit = cursor.get("limit") if isinstance(cursor,dict) else None
            return limit if type(limit) is int and 1 <= limit <= 100 else None
    return None


def estimated_max_units(rule, method, path, body, params):
    """Record only a validated numeric estimate; unknown never means zero."""
    if not rule:
        return None
    maximum = _max_units(rule, method, path, body, params)
    return maximum if type(maximum) is int and 0 <= maximum <= 10**12 else None


def exposure_expression():
    # A legacy opening row is only a fallback, never a second debit.
    return Coalesce(F("budget_exposure_kopecks"), F("opening_exposure__amount_kopecks"),
                    output_field=BigIntegerField())


def _total(qs):
    return qs.aggregate(n=Sum(exposure_expression()))["n"] or 0


def verified_store_key(scope):
    identity = getattr(scope, "provider_identity", None)
    return identity if isinstance(identity, str) and re.fullmatch(r"[a-f0-9]{64}", identity) else ""


def store_receipts(qs, scope):
    key = verified_store_key(scope)
    # Legacy rows without proof are counted on the current internal ID only.
    # Do not silently attach historic rows from another account to a new one.
    if key:
        return qs.filter(Q(provider_store_key=key) | Q(provider_store_key="", store_id=scope.store_id))
    return qs.filter(store_id=scope.store_id)


def reserve(*, alias, marketplace, classification, rule, method, path, body, params, scope, optional=False):
    """Called in the same independent transaction as starting receipt insert.

    The singleton policy row serializes all budget admissions and edits.
    No implicit Ozon price: Ozon remains measured but excluded from WB budget.
    """
    if marketplace != "wb":
        return None
    policy, _ = OwnerAPIBudgetPolicy.objects.using(alias).get_or_create(pk=1)
    policy = OwnerAPIBudgetPolicy.objects.using(alias).select_for_update().get(pk=policy.pk)
    if classification == "free":
        return None
    if policy.emergency_stop:
        raise BudgetDenied("Платные и неизвестные запросы WB остановлены владельцем.")
    percent=policy.protection_reserve_percent if optional else 0
    if percent and (not 0<percent<=100 or not policy.enabled or not policy.service_kopecks):
        raise ProtectionBudgetDenied("Не настроен резерв бюджета базовых операций.")
    limits = selected_limits(scope.customer_id,using=alias)
    plan_cap = limits.monthly_api_kopecks if limits else None
    # An explicitly activated tariff cap is independent of the global
    # owner budget switch. Disabling global caps must not bypass it.
    enforcing = policy.enabled or plan_cap is not None
    customer_caps = [x for x in (policy.customer_kopecks if policy.enabled else None,plan_cap) if x is not None]
    customer_cap = min(customer_caps) if customer_caps else None
    if classification != "paid" or not rule:
        if not enforcing:
            return None  # Unknown remains unknown in observation mode.
        raise BudgetDenied("Стоимость запроса WB неизвестна; бюджет не может быть подтверждён.")
    maximum = _max_units(rule,method,path,body,params)
    bound = package_bound(rule,maximum)
    if bound is None or bound > 10**15:
        if not enforcing:
            return None
        raise BudgetDenied("Максимальная стоимость запроса WB неизвестна.")
    # Record the same conservative amount in observation mode, without
    # denying requests merely because enforcement is not yet activated.
    if not enforcing:
        return bound
    now = timezone.now()
    qs = month_budget_receipts(MarketplaceAPIAttempt.objects.using(alias), now=now)
    for cap, group, label in (
        (policy.service_kopecks if policy.enabled else None,qs,"сервиса"),
        (customer_cap,qs.filter(customer_id=scope.customer_id),"клиента"),
        (policy.store_kopecks if policy.enabled else None,store_receipts(qs,scope),"магазина"),
    ):
        if cap is not None:
            # Unknown liability from a previous period must not be silently
            # read as zero when an already-active cap crosses the month.
            if group.filter(started_at__lt=month_start(now),
                    budget_exposure_kopecks__isnull=True, opening_exposure__isnull=True
                    ).filter(Q(status__isnull=True) | Q(status__gte=200,status__lt=300)).exists():
                error = ProtectionBudgetDenied if percent else BudgetDenied
                raise error(f"Не учтён переходящий расход API WB {label}; нужна сверка.")
            total=_total(group)
            if percent and total+bound>optional_ceiling(cap,percent):
                raise ProtectionBudgetDenied(f"Резерв базовых операций WB {label}; дополнительный запрос остановлен.")
            if total+bound>cap:
                raise BudgetDenied(f"Исчерпан бюджет API WB {label}.")
    return bound


def settled_bound(rule, original, status, units):
    if status is not None and not 200 <= status < 300:
        return 0 if original is not None else None
    # In observation mode a request may lack a validated preflight bound.
    # A definite successful result can still supply an exact local amount.
    actual = package_bound(rule,units) if rule and status is not None else None
    return actual if actual is not None else original


def budget_summary(policy):
    now = timezone.now()
    qs = month_budget_receipts(now=now)
    carried = qs.filter(started_at__lt=month_start(now))
    counted = qs.filter(Q(budget_exposure_kopecks__isnull=False) | Q(opening_exposure__isnull=False))
    total = _total(counted)
    cap = policy.service_kopecks if policy and policy.enabled else None
    percent=policy.protection_reserve_percent if policy else 0
    ceiling=optional_ceiling(cap,percent) if 0<percent<=100 else None
    return dict(total=total, carryover=_total(carried), carryover_attempts=carried.count(),
                optional_ceiling=ceiling, optional_remaining=max(0,ceiling-total) if ceiling is not None else None,
                warning=cap is not None and total*100 >= cap*policy.warning_percent,
                unreserved=qs.filter(budget_exposure_kopecks__isnull=True,opening_exposure__isnull=True)
                    .exclude(classification="free").filter(Q(status__isnull=True) | Q(status__gte=200,status__lt=300)).count(),
                opening=qs.filter(budget_exposure_kopecks__isnull=True).aggregate(n=Sum("opening_exposure__amount_kopecks"))["n"] or 0,
                pending=counted.filter(outcome__in=("pending","transport_unknown")).count(),
                customers=list(counted.values("customer_id").annotate(total=Sum(exposure_expression())).order_by("-total")[:50]),
                stores=list(counted.values("store_id").annotate(total=Sum(exposure_expression())).order_by("-total")[:50]))
