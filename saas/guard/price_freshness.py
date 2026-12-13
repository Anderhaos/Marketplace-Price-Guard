"""Observed price freshness against the configured target, not a protection SLA."""
from datetime import timedelta
from django.utils import timezone
from billing.marketplace_limits import min_interval


def target_minutes(account):
    # This is the seller/plan target, not a claim that the API can meet it.
    return min_interval(account,"min_price_minutes",max(1,account.interval_minutes))


def periodic_minutes(account, *, token_type, signed_fast):
    """Same planned interval for the worker and seller-facing diagnostics.

    The selected target remains visible even if WB forces a slower cadence.
    A provider cooldown may delay a particular cycle beyond this plan.
    """
    from billing.wb_rate_gate import PRICE_INTERVAL
    target = target_minutes(account)
    if token_type == "base" and not signed_fast:
        return max(target, int(PRICE_INTERVAL.total_seconds() // 60))
    return target


def classify(stamp,now,minutes):
    if stamp is None or stamp>now:
        return "unknown"
    if stamp < now-timedelta(minutes=minutes):
        return "stale"
    return "fresh"


def annotate_prices(account,products,*,now=None,priority_intervals=None):
    now=now or timezone.now()
    minutes=target_minutes(account)
    counts={"fresh":0,"stale":0,"unknown":0}
    for product in products:
        target=(priority_intervals or {}).get(product.nm_id,minutes)
        product.effective_check_minutes=target
        state=classify(product.checked_at,now,target)
        # A timestamp without a usable price is not proof of price freshness.
        if product.price is None or product.discounted_price is None:
            state="unknown"
        product.price_freshness=state
        counts[state]+=1
    return dict(**counts,total=len(products),target_minutes=minutes,
                attention=counts["stale"]+counts["unknown"])
