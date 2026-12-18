"""Server-owned quote contract; no formula publication or bank calls in this slice."""
from hashlib import sha256
import json
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import FormulaPaymentSnapshot, PricingFormulaRevision, SubscriptionPayment
from .pricing_formula import calculate, customer_workload, selected_price, MAX_CATALOG, CURRENT_QUOTE_VERSION
from .resource_forecast import standard_forecast
from .tochka import AcquiringUnavailable


class FormulaQuoteUnavailable(AcquiringUnavailable):
    pass


def fingerprint(payload):
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode("ascii")).hexdigest()


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


QUOTE_KEYS = frozenset({
    "version", "customer_id", "plan", "currency", "period_months", "policy_id",
    "provider_revision_id", "provider_price_sha256", "catalogue_fingerprint",
    "resource_source_fingerprint", "products", "tolerance_percent", "scale_bps",
    "service_kopecks", "resource_cost_kopecks", "resource_charge_kopecks",
    "amount_kopecks",
})


def prepare_standard_quote(user_id, policy, *, now=None):
    """Read-only; never take price, product count or cost from a seller form."""
    if not isinstance(policy, PricingFormulaRevision) or policy.pk is None:
        raise FormulaQuoteUnavailable("Не задана версия формулы.")
    policy = PricingFormulaRevision.objects.get(pk=policy.pk)
    now = now or timezone.now()
    workload = customer_workload(user_id, wb_only=True)
    revision = selected_price()
    if workload is None or workload["unsupported"] or not workload["wb_stores"] or revision is None:
        raise FormulaQuoteUnavailable("Полный каталог или стоимость ресурсов пока не подтверждены.")
    forecast = standard_forecast(workload, revision, now=now)
    cost = forecast.get("full_cost_kopecks")
    source = forecast.get("full_cost_source_fingerprint")
    # Full cost source must explicitly version its automatic calculation.
    # An incomplete WB estimate can be displayed but must never be sold.
    if (not _integer(cost, 0, 10**15) or not _digest(source)
            or forecast.get("full_cost_blockers") or forecast.get("unknown_methods") or forecast.get("excluded_methods")
            or forecast.get("unsupported") or forecast.get("truncated")
            or not _integer(forecast.get("known_kopecks"), 0, 10**15)
            or cost < forecast["known_kopecks"]):
        raise FormulaQuoteUnavailable("Нет полного подтверждённого расчёта расходов.")
    result = calculate(policy, plan="standard", products=workload["products"], resource_costs=(cost,))
    if not _integer(result.total_kopecks, 100, 10_000_000):
        raise FormulaQuoteUnavailable("Цена вне допустимого диапазона оплаты.")
    catalogue = sorted((store.pk, store.external_store_identity, list(work))
                       for store, work in workload["wb_stores"])
    payload = dict(version=CURRENT_QUOTE_VERSION, customer_id=user_id, plan="standard", currency="RUB", period_months=1,
        policy_id=policy.pk, provider_revision_id=revision.pk,
        provider_price_sha256=revision.source_sha256, catalogue_fingerprint=fingerprint(catalogue),
        resource_source_fingerprint=source, products=workload["products"],
        tolerance_percent=policy.tolerance_percent, scale_bps=result.scale_bps,
        service_kopecks=result.service_kopecks, resource_cost_kopecks=cost,
        resource_charge_kopecks=0, amount_kopecks=result.total_kopecks)
    return payload, fingerprint(payload)


def validate_snapshot(snapshot):
    """Recompute all monetary terms; reject corrupted/misbound stored quotes."""
    q = snapshot.payload
    p = snapshot.payment
    policy = snapshot.policy
    rev = snapshot.provider_revision
    invalid = ValidationError("Некорректный сохранённый расчёт подписки.")
    if not isinstance(q, dict) or set(q) != QUOTE_KEYS:
        raise invalid
    if (type(q["version"]) is not int or q["version"] not in (1, CURRENT_QUOTE_VERSION)
            or not _integer(q["customer_id"], 1, 2**63-1)
            or not _integer(q["policy_id"], 1, 2**63-1)
            or not _integer(q["provider_revision_id"], 1, 2**63-1)
            or not _integer(q["period_months"], 1, 1)
            or q["plan"] != "standard" or q["currency"] != "RUB"
            or q["customer_id"] != p.user_id or q["policy_id"] != policy.pk
            or q["provider_revision_id"] != rev.pk or rev.marketplace != "wb"
            or q["provider_price_sha256"] != rev.source_sha256
            or not all(_digest(q[k]) for k in ("provider_price_sha256",
                "catalogue_fingerprint", "resource_source_fingerprint"))
            or p.provider != "tochka" or p.plan != "standard" or p.currency != "RUB"
            or p.period_months != 1 or p.standard_tier or p.standard_max_products is not None
            or not _integer(q["products"], 0, MAX_CATALOG)
            or not _integer(q["resource_cost_kopecks"], 0, 10**15)
            or not _integer(q["amount_kopecks"], 100, 10_000_000)
            or not all(type(q[k]) is int for k in ("service_kopecks",
                "resource_charge_kopecks", "tolerance_percent", "scale_bps"))
            or q["amount_kopecks"] != p.amount_kopeks
            or q["tolerance_percent"] != policy.tolerance_percent):
        raise invalid
    result = calculate(policy, plan="standard", products=q["products"],
                       resource_costs=(q["resource_cost_kopecks"],), version=q["version"])
    charge = result.resource_kopecks if q["version"] == 1 else 0
    if (result.total_kopecks != q["amount_kopecks"]
            or result.service_kopecks != q["service_kopecks"]
            or charge != q["resource_charge_kopecks"]
            or result.scale_bps != q["scale_bps"]
            or snapshot.fingerprint != fingerprint(q)):
        raise invalid


@transaction.atomic
def record_formula_snapshot(payment_id, user_id, policy, expected_fingerprint):
    """Future checkout adapter: lock, compare, persist BEFORE any bank link.

    Does not create payment links, publish an offer, or change grants.
    Existing snapshots can be retried, never repriced or overwritten.
    """
    get_user_model().objects.select_for_update().get(pk=user_id)
    payment = SubscriptionPayment.objects.select_for_update().get(pk=payment_id, user_id=user_id)
    existing = FormulaPaymentSnapshot.objects.filter(payment=payment).first()
    if existing is not None:
        validate_snapshot(existing)
        if existing.fingerprint != expected_fingerprint:
            raise FormulaQuoteUnavailable("Расчёт уже зафиксирован.")
        return existing
    if payment.status != "pending" or payment.operation_id or payment.payment_url:
        raise FormulaQuoteUnavailable("Платёж уже передан на обработку.")
    q, digest = prepare_standard_quote(user_id, policy)
    if not _digest(expected_fingerprint) or digest != expected_fingerprint:
        raise FormulaQuoteUnavailable("Расчёт изменился. Получите новую цену.")
    return FormulaPaymentSnapshot.objects.create(payment=payment,
        policy_id=q["policy_id"], provider_revision_id=q["provider_revision_id"],
        payload=q, fingerprint=digest)


def paid_volume_status(grant, observed_products, *, now=None):
    """Read active, verified paid baseline; no writes, notices or automatic fees."""
    now = now or timezone.now()
    if (grant.source != "payment" or grant.plan != "standard" or grant.revoked_at is not None
            or not grant.starts_at <= now < grant.ends_at
            or not _integer(observed_products, 0, MAX_CATALOG)):
        return None
    match = re.fullmatch(r"nosale:tochka:([0-9]{1,18})", grant.source_ref)
    if match is None:
        return None
    snap = FormulaPaymentSnapshot.objects.select_related("payment", "policy", "provider_revision").filter(
        payment_id=int(match[1]), payment__user_id=grant.user_id,
        payment__status="paid", payment__plan=grant.plan).first()
    if snap is None:
        return None
    validate_snapshot(snap)
    q = snap.payload
    allowed = q["products"] * (100+q["tolerance_percent"]) // 100
    return dict(paid_products=q["products"], tolerated_products=allowed,
                observed_products=observed_products, exceeds=observed_products > allowed,
                paid_amount_kopecks=q["amount_kopecks"], policy_id=q["policy_id"])
