"""Read-only local preflight for enabling the existing conservative WB budget.

This is not a provider balance, invoice, or a new admission algorithm. No
historical receipts, owner settings, seller grants or provider data are changed.
"""
from collections import defaultdict
import re

from django.db.models import Q
from django.utils import timezone

from .api_budget import month_start, month_budget_receipts, package_bound
from .models import MarketplaceAPIAttempt

MAX_ROWS = 100_000


def _local_upper(row):
    """Known per-request conservative amount; unresolved evidence is explicit."""
    status = row["status"]
    reserved = row["budget_exposure_kopecks"]
    units = row["units"]
    maximum = row["estimated_max_units"]
    if status is not None and not 200 <= status < 300:
        return max(0, reserved or 0), bool(reserved)
    if row["classification"] == "free":
        return reserved or 0, bool(reserved)
    if (row["classification"] != "paid" or not row["revision_id"]
            or not row["package"] or not row["package_size"]
            or row["package_price_kopecks"] is None):
        return reserved or 0, True
    # Transport-unknown and in-flight requests require the original bound.
    # A decoded successful result may use observed units instead.
    count = maximum if status is None or units is None else units
    cost = package_bound({"size": row["package_size"],
                          "price_kopecks": row["package_price_kopecks"]}, count)
    exceeded = units is not None and maximum is not None and units > maximum
    if cost is None:
        return reserved or 0, True
    # Never reduce an existing hard reservation in an audit.
    return max(cost, reserved or 0), exceeded


def opening_report(policy=None, *, now=None):
    """Scope-aware upper subtotal and blockers for current local calendar month.

    A receipt without a reservation can represent expenditure omitted by the
    existing runtime counter. Do not silently grandfather it. Cross-month
    unresolved attempts are also flagged (limited to retained local receipts).
    """
    now = now or timezone.now()
    start = month_start(now)
    qs = MarketplaceAPIAttempt.objects.filter(marketplace="wb", started_at__lte=now)
    rows = month_budget_receipts(qs, now=now).filter(
        ~Q(classification="free") | Q(budget_exposure_kopecks__gt=0))
    fields = ("started_at", "customer_id", "store_id", "provider_store_key", "status",
              "classification", "revision_id", "package", "package_size",
              "package_price_kopecks", "units", "estimated_max_units",
              "budget_exposure_kopecks", "opening_exposure__amount_kopecks")
    total = reserved = opening_covered = unreserved_upper = unknown = unreserved = unattributed = count = 0
    underreserved = carried_attempts = carried_upper = 0
    customers = defaultdict(int)
    stores = defaultdict(int)
    for row in rows.order_by("pk").values(*fields)[:MAX_ROWS+1].iterator(chunk_size=2000):
        count += 1
        if count > MAX_ROWS:
            break
        exposure = row["budget_exposure_kopecks"]
        reserved += exposure or 0
        if exposure is None:
            exposure = row["opening_exposure__amount_kopecks"]
            opening_covered += exposure or 0
        row["budget_exposure_kopecks"] = exposure
        upper, incomplete = _local_upper(row)
        total += upper
        if row["started_at"] < start:
            carried_attempts += 1
            carried_upper += upper
        unknown += int(incomplete)
        if exposure is None and (upper > 0 or incomplete):
            unreserved += 1
            unreserved_upper += upper
        if exposure is not None and upper > exposure:
            underreserved += 1
        if upper or incomplete:
            customer = row["customer_id"]
            key = row["provider_store_key"]
            # Internal store id alone cannot establish continuity after token
            # rotation/reconnection. Do not claim a complete store budget.
            if not customer or not re.fullmatch(r"[a-f0-9]{64}", key or ""):
                unattributed += 1
            if customer:
                customers[customer] += upper
            if re.fullmatch(r"[a-f0-9]{64}", key or ""):
                stores[key] += upper
    truncated = count > MAX_ROWS
    prior_open = qs.filter(started_at__lt=start, status__isnull=True).exclude(
        classification="free").count()
    peak_customer = max(customers.values(), default=0)
    peak_store = max(stores.values(), default=0)
    caps = {"service": getattr(policy, "service_kopecks", None),
            "customer": getattr(policy, "customer_kopecks", None),
            "store": getattr(policy, "store_kopecks", None)}
    used = {"service": total, "customer": peak_customer, "store": peak_store}
    # Need headroom, not just a cap equal to already known usage.
    exhausted = [key for key, cap in caps.items() if cap is not None and used[key] >= cap]
    complete = not (unknown or unattributed or prior_open or truncated)
    counter_covered = not (unreserved or underreserved or truncated)
    configured = bool(policy and policy.enabled and not policy.emergency_stop
                      and all(type(v) is int and v > 0 for v in caps.values()))
    return dict(as_of=now.isoformat(), period_start=start.isoformat(),
                attempts=min(count, MAX_ROWS), truncated=truncated,
                known_upper_kopecks=total, hard_reserved_kopecks=reserved,
                opening_covered_kopecks=opening_covered, runtime_covered_kopecks=reserved+opening_covered,
                unreserved_upper_kopecks=unreserved_upper,
                unreserved_attempts=unreserved, underreserved_attempts=underreserved,
                unknown_attempts=unknown, unattributed_attempts=unattributed,
                prior_open_attempts=prior_open, carryover_attempts=carried_attempts,
                carryover_upper_kopecks=carried_upper, peak_customer_kopecks=peak_customer,
                peak_store_kopecks=peak_store, caps=caps, exhausted_scopes=exhausted,
                local_evidence_complete=complete, runtime_counter_covered=counter_covered,
                configured=configured,
                ready_local=bool(configured and complete and counter_covered and not exhausted),
                provider_settlement_verified=False, activation_authorized=False)


def newly_armed_scopes(previous_enabled, previous_caps, policy):
    """New or tighter positive caps; never prevent protective shutdown."""
    if not policy.enabled or policy.emergency_stop:
        return {}
    result = {}
    for scope in ("service", "customer", "store"):
        new = getattr(policy, scope+"_kopecks")
        old = previous_caps[scope] if previous_enabled else None
        if new is not None and new > 0 and (old is None or old == 0 or new < old):
            result[scope] = new
    return result


def activation_blocker(caps, *, now=None):
    """Caller holds singleton admission lock in its write transaction.

    Necessary local opening evidence, not provider settlement or approval.
    No backfill of historical receipts or implicit zero opening balance.
    """
    if not caps:
        return None
    report = opening_report(now=now)
    if not report["local_evidence_complete"] or not report["runtime_counter_covered"]:
        return ("Бюджет не включён: начальный учёт WB неполон. "
                "Неучтённых операций: %s, неизвестных: %s, "
                "недорезервированных: %s. Проверьте сверку расходов."
                % (report["unreserved_attempts"], report["unknown_attempts"],
                   report["underreserved_attempts"]))
    used = {"service": report["known_upper_kopecks"],
            "customer": report["peak_customer_kopecks"],
            "store": report["peak_store_kopecks"]}
    if any(used[scope] >= cap for scope,cap in caps.items()):
        return "Бюджет не включён: заданный лимит не оставляет запаса после начального учёта WB."
    return None
