"""Read-only WB Standard resource projection, never a settlement or admission.

The selected provider tariff and scoped metering ledger are the only money
sources. Known scheduled quantities and recent metered quantities are merged
per method/store, then pooled once per package. No estimated infrastructure
or invented traffic for an incomplete history.
"""
from collections import defaultdict
from hashlib import sha256
import json
from datetime import timedelta
from django.db.models import Count, F, Q, Sum, Value, BigIntegerField, Min, Max
from django.db.models.functions import Coalesce
from django.utils import timezone

from .access import capabilities_for_plan
from .api_budget import package_bound
from .api_usage import classify_revision
from .marketplace_limits import min_interval
from .models import MarketplaceAPIAttempt, MarketplacePriceRevision
from .package_projection import projection
from .pricing_formula import READ_METHODS, DAYS, _integer, MAX_CATALOG
from .wb_rate_gate import PRICE_METHODS, PROMO_METHODS

LIMIT_GROUPS = 1000
TARGET = ("POST", "discounts-prices-api:/api/v2/list/goods/filter")
CALENDAR = ("GET", "dp-calendar-api:/api/v1/calendar/promotions")
STANDARD_METHODS = frozenset(
    [(method, "discounts-prices-api:"+path) for method,path in PRICE_METHODS]
    + [(method, "dp-calendar-api:"+path) for method,path in PROMO_METHODS]
    + [(method, host+path) for method,path,host,_,_ in READ_METHODS]
    + [("GET","discounts-prices-api:/ping"),("GET","content-api:/ping"),
       ("GET","dp-calendar-api:/ping")]
)


def _cycles(minutes):
    return (DAYS*1440 + minutes-1)//minutes


def _rule(revision, key):
    method,label = key
    if key not in STANDARD_METHODS or ":" not in label:
        return "unknown", None
    status, _, rule = classify_revision("wb",method,label.split(":",1)[1],label,revision)
    return status,rule


def _terms(rule):
    if not rule:
        return None
    size,price = rule.get("size"),rule.get("price_kopecks")
    package = rule.get("package")
    if (not _integer(size,1,10**9) or not _integer(price,0,10**9)
            or not isinstance(package,str) or not package):
        return None
    return package,size,price


def _shape(rule):
    return (rule.get("basis"),rule.get("selector")) if rule else None


def _planned(revision, store, workload, capabilities, now):
    """Desired load, even if an existing runtime rate/budget gate pauses it."""
    from guard.wb_priority import allocation, selected
    products,prices,cards = workload
    if not _integer(products,0,MAX_CATALOG) or not all(_integer(v,1,10080) for v in (prices,cards)):
        return {}, {(method,host+path) for method,path,host,_,_ in READ_METHODS}
    units = {}
    unknown = set()
    for (method,path,host,selector,page),minutes in zip(READ_METHODS,(prices,cards)):
        key=(method,host+path)
        status,rule=_rule(revision,key)
        # A missing core sync rule cannot prove an entire catalogue free.
        # Zero-price rules still work when explicitly present in the tariff.
        if status=="paid" and _shape(rule)==("response",selector):
            units[key]=products*_cycles(minutes)
        elif status=="paid" and rule.get("basis")=="call":
            units[key]=(products//page+1)*_cycles(minutes)
        else:
            unknown.add(key)
    # All selected due-article cycles, conservatively no overlap deduction.
    # This is intended workload, not permission to issue accelerated requests.
    row=allocation(store,now=now)
    if row:
        items=selected(store,row,base=prices)
        if items:
            status,rule=_rule(revision,TARGET)
            total=sum(_cycles(p.priority_interval_minutes) for p in items)
            if status=="free":
                units[TARGET]=0
            elif status=="paid" and (_shape(rule)==("response","$.data.listGoods[*]")
                                     or rule.get("basis")=="call"):
                # Separate deadlines may require separate requests; call count
                # is bounded by the sum of individual due cycles.
                units[TARGET]=total
            else:
                unknown.add(TARGET)
    if "promotion_audit" in capabilities:
        status,rule=_rule(revision,CALENDAR)
        if status=="free":
            units[CALENDAR]=0
        elif status=="paid" and rule.get("basis")=="call":
            units[CALENDAR]=_cycles(min_interval(store,"min_promotion_minutes",1440))
        else:
            unknown.add(CALENDAR)
    return units,unknown


def _history(qs, revision):
    """Reprice current method shapes, never reuse units after a shape change.

    A non-2xx response follows existing metering's zero-unit convention.
    Unknown outcomes use the validated recorded maximum when available.
    """
    possible = qs.filter(Q(status__isnull=True)|Q(status__gte=200,status__lt=300))
    grouped = list(possible.values("method","endpoint","classification","revision_id").annotate(
        attempts=Count("pk"),
        upper=Sum(Coalesce("units","estimated_max_units",Value(0),output_field=BigIntegerField())),
        missing=Count("pk",filter=Q(units__isnull=True,estimated_max_units__isnull=True)),
        exceeded=Count("pk",filter=Q(units__gt=F("estimated_max_units"))),
    ).order_by("method","endpoint","classification","revision_id")[:LIMIT_GROUPS+1])
    truncated = len(grouped)>LIMIT_GROUPS
    grouped=grouped[:LIMIT_GROUPS]
    revisions=MarketplacePriceRevision.objects.in_bulk(
        {r["revision_id"] for r in grouped if r["revision_id"] is not None})
    totals=defaultdict(int)
    unknown=set()
    excluded=set()
    for g in grouped:
        key=g["method"],g["endpoint"]
        if key not in STANDARD_METHODS:
            excluded.add(key)
            continue
        status,rule=_rule(revision,key)
        if status=="free":
            totals[key]+=0
            continue
        if status!="paid" or not _terms(rule):
            unknown.add(key)
            continue
        if rule["basis"]=="call":
            # Exactly one unit per possible billable call, even if the old
            # revision was unknown or had different response counting.
            totals[key]+=g["attempts"]
            continue
        old=revisions.get(g["revision_id"])
        old_status,old_rule=_rule(old,key)
        if (g["classification"]!="paid" or old_status!="paid"
                or _shape(old_rule)!=_shape(rule)):
            unknown.add(key)
            continue
        if g["missing"] or g["exceeded"]:
            unknown.add(key)
        # Preserve known quantities as a partial subtotal, even when other
        # rows in the same group have no bounded quantity.
        totals[key]+=g["upper"] or 0
    return totals,unknown,excluded,truncated


def _pooled_cost(revision, units):
    groups={}
    unknown=set()
    for key,count in units.items():
        status,rule=_rule(revision,key)
        if status=="free":
            continue
        terms=_terms(rule)
        if status!="paid" or terms is None:
            unknown.add(key)
            continue
        package,size,price=terms
        previous=groups.get(package,(size,price,0))
        if previous[:2]!=(size,price):
            # Do not silently add an inconsistent package tariff.
            return None,[],set(units)
        groups[package]=(size,price,previous[2]+count)
    rows=[]
    for package,(size,price,count) in sorted(groups.items()):
        cost=package_bound({"size":size,"price_kopecks":price},count)
        if cost is None:
            return None,[],set(units)
        rows.append(dict(package=package,units=count,cost_kopecks=cost,
                         size=size,price_kopecks=price))
    return sum(r["cost_kopecks"] for r in rows),rows,unknown


def _receipts(store, start, now):
    # Both tenant and provider identity must match. Old receipt IDs alone
    # cannot attribute usage to a reconnected/rotated store.
    return MarketplaceAPIAttempt.objects.filter(
        marketplace="wb", customer_id=store.user_id,
        provider_store_key=store.external_store_identity,
        started_at__gte=start, started_at__lte=now)


def standard_forecast(workload, revision, *, now=None):
    """30-day WB tariff basis. Settlement and service overhead are separate."""
    now=now or timezone.now()
    start=now-timedelta(days=DAYS)
    plan_units=defaultdict(int)
    observed_units=defaultdict(int)
    forecast_units=defaultdict(int)
    unknown=set()
    excluded=set()
    truncated=False
    identities=Q(pk__in=[])
    observed_attempts=0
    first=None
    last=None
    capabilities=capabilities_for_plan("standard")
    for store,work in workload["wb_stores"]:
        q=_receipts(store,start,now)
        identities |= Q(customer_id=store.user_id,provider_store_key=store.external_store_identity)
        evidence=q.aggregate(n=Count("pk"),first=Min("started_at"),last=Max("started_at"))
        observed_attempts+=evidence["n"]
        if evidence["first"] is not None:
            first=min(first,evidence["first"]) if first else evidence["first"]
            last=max(last,evidence["last"]) if last else evidence["last"]
        planned,missing=_planned(revision,store,work,capabilities,now)
        historical,missing_history,other,cut=_history(q,revision)
        unknown.update(missing|missing_history)
        excluded.update(other)
        truncated |= cut
        for key in planned.keys()|historical.keys():
            p,h=planned.get(key,0),historical.get(key,0)
            plan_units[key]+=p
            observed_units[key]+=h
            forecast_units[key]+=max(p,h)
    if not workload["wb_stores"] or revision is None:
        known=None
        packages=[]
        planned_cost=observed_cost=None
    else:
        known,packages,missing=_pooled_cost(revision,forecast_units)
        planned_cost,_,missing_plan=_pooled_cost(revision,plan_units)
        observed_cost,_,missing_observed=_pooled_cost(revision,observed_units)
        unknown.update(missing|missing_plan|missing_observed)
        if truncated:
            known=None
    # Same existing projection, scoped to this customer's current verified
    # stores. Calendar-month budget evidence is not the 30-day forecast.
    shadow=projection(now=now,queryset=MarketplaceAPIAttempt.objects.filter(identities))
    blockers = [reason for reason, blocked in (
        ("other_marketplace_cost_missing", workload["unsupported"]),
        ("wb_method_cost_unknown", unknown),
        ("nonstandard_usage_excluded", excluded),
        ("history_truncated", truncated),
        ("wb_forecast_unavailable", known is None),
    ) if blocked]
    # The tariff covers this customer's WB synchronization only. Bind the
    # quote to its inputs, never to wall clock time or other sellers' usage.
    source = None
    if not blockers:
        terms = dict(model="standard-wb-sync-v1", days=DAYS,
                     revision=revision.pk, price=revision.source_sha256,
                     packages=packages,
                     methods=sorted((method, endpoint, count)
                                    for (method, endpoint), count in forecast_units.items()))
        source = sha256(json.dumps(terms, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(known_kopecks=known,planned_kopecks=planned_cost,observed_kopecks=observed_cost,
                packages=packages,unknown_methods=sorted(" ".join(k) for k in unknown),
                excluded_methods=sorted(" ".join(k) for k in excluded),
                truncated=truncated,attempts=observed_attempts,first=first,last=last,
                history_start=start,history_end=now,unsupported=workload["unsupported"],
                shadow_kopecks=shadow["projected_cost"],
                hard_reserve_kopecks=sum(r["hard_reserve"] for r in shadow["rows"]) if not shadow["truncated"] else None,
                unreserved=sum(r["unreserved"] for r in shadow["rows"]),
                shadow_unknown=shadow["incomplete"],
                full_cost_kopecks=None if blockers else known,
                full_cost_source_fingerprint=source,
                full_cost_blockers=blockers)
