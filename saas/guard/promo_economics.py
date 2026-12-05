"""Read-only Smart promo scenarios. No provider/AI calls or action submission."""
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from django.conf import settings
from django.utils import timezone
from billing.access import effective_plan, has_plan_capability
from .manual_price_edits import OBSERVATION_AGE
from .promotion_sync import policy_assessment, _stamp, MAX_MATCHED_ROWS
from .wb_price_floor import money, uniform_base, discounted_range, target_meets_floor

CENT=Decimal("0.01")
HUNDRED=Decimal("100")
COST_MAX_AGE=timedelta(days=30)
PROMO_MAX_AGE=timedelta(hours=24)
FIELDS=("cost_rub","commission_pct","logistics_rub","returns_rub","other_rub","target_margin_pct")
PERCENT_FIELDS=frozenset(("commission_pct","target_margin_pct"))


def entitled(user):
    return bool(getattr(settings,"NOSALE_SMART_PROMO_ECONOMICS_READY",False)
        and user.is_authenticated and user.is_active and not user.is_superuser
        and effective_plan(user.pk)=="smart"
        and all(has_plan_capability(user.pk,cap) for cap in ("promotion_audit","store_advice","discount_guard")))


def safe_stamp(value):
    try:
        return _stamp(value)
    except (ValueError,TypeError,OverflowError):
        return None


def fresh(stamp, now, max_age):
    return bool(stamp and timezone.is_aware(stamp) and timedelta(0)<=now-stamp<=max_age)


def inputs(record):
    values={}
    for name in FIELDS:
        value=money(getattr(record,name,None))
        limit=HUNDRED if name in PERCENT_FIELDS else Decimal("1000000000")
        values[name]=value if value is not None and value<=limit else None
    return values


def scenario(price, values):
    """Conservative per-successful-sale contribution, not net profit.
    Commission rounded up per unit. Returns allocated per successful sale.
    Other expenses include all remaining assumed costs/taxes/ads.
    """
    price=money(price)
    if price is None or price<=0 or any(values.get(k) is None for k in FIELDS):
        return None
    fixed=sum(values[k] for k in ("cost_rub","logistics_rub","returns_rub","other_rub"))
    commission=(price*values["commission_pct"]/HUNDRED).quantize(CENT,rounding=ROUND_CEILING)
    contribution=price-fixed-commission
    margin=contribution*HUNDRED/price
    return {"price":price,"commission":commission,"contribution":contribution,
            "margin":margin.quantize(CENT,rounding=ROUND_FLOOR),
            "meets":contribution>0 and contribution*HUNDRED>=price*values["target_margin_pct"]}


def minimum_price(values):
    if any(values.get(k) is None for k in FIELDS):
        return None
    fixed=sum(values[k] for k in ("cost_rub","logistics_rub","returns_rub","other_rub"))
    ratio=(HUNDRED-values["commission_pct"]-values["target_margin_pct"])/HUNDRED
    if ratio<=0:
        return None
    # Cover commission rounding conservatively (one extra kopeck), and
    # require positive contribution even when target margin is zero.
    return ((fixed+CENT)/ratio).quantize(CENT,rounding=ROUND_CEILING)


def campaign_candidates(snapshot,promotion_id):
    """Only candidate IDs from the owned cached ordinary campaign. No client list."""
    if not snapshot or not isinstance(snapshot.promotions,list):
        return None,[],False
    campaigns=[r for r in snapshot.promotions if isinstance(r,dict)
               and type(r.get("id")) is int and r["id"]==promotion_id]
    if len(campaigns)!=1 or campaigns[0].get("type")!="regular":
        return None,[],False
    campaign=campaigns[0]
    cohort=campaign.get("candidates")
    if not isinstance(cohort,dict) or not isinstance(cohort.get("matched"),list):
        return campaign,[],False
    rows=cohort["matched"]
    if len(rows)>MAX_MATCHED_ROWS:
        return campaign,[],False
    ids=set()
    for row in rows:
        nm=row.get("nm_id") if isinstance(row,dict) else None
        if type(nm) is not int or not 0<nm<2**63 or nm in ids:
            return campaign,[],False
        ids.add(nm)
    complete=bool(cohort.get("mode")=="eligible" and cohort.get("possibly_incomplete") is False
                  and type(cohort.get("matched_count")) is int and cohort["matched_count"]==len(rows))
    return campaign,sorted(rows,key=lambda row:row["nm_id"]),complete


def assess(product,evidence,record,campaign,snapshot,complete,*,now):
    values=inputs(record)
    current=money(product.discounted_price)
    planned=money(evidence.get("planned"))
    facts=product.wb_price_facts if isinstance(product.wb_price_facts,dict) and isinstance(product.wb_price_facts.get("sizes"),list) else None
    base=uniform_base(facts)
    # Display a scenario only for unambiguous RUB prices; mismatched/stale
    # observations are labeled and never become a recommendation.
    before=scenario(current,values) if product.currency=="RUB" else None
    after=scenario(planned,values) if product.currency=="RUB" and evidence.get("currency")=="RUB" else None
    minimum=minimum_price(values) if product.currency=="RUB" and evidence.get("currency")=="RUB" else None
    discount=None
    if minimum is not None and base and minimum<=base:
        discount=max(0,min(product.allowed_discount,int(((base-minimum)*HUNDRED/base).to_integral_value(rounding=ROUND_FLOOR))))
        if product.price_floor_rub is not None:
            if Decimal(product.price_floor_rub)>base:
                discount=None
            else:
                floor_ceiling=int(((base-Decimal(product.price_floor_rub))*HUNDRED/base).to_integral_value(rounding=ROUND_FLOOR))
                discount=min(discount,floor_ceiling)
    start,end=safe_stamp(campaign.get("starts_at")),safe_stamp(campaign.get("ends_at"))
    observed=safe_stamp(campaign.get("candidates_checked_at"))
    reasons=[]
    if not start or not end or not start<=now<end:
        reasons.append("Акция не действует сейчас")
    if not complete or snapshot.refresh_requested or snapshot.scan_state or snapshot.last_error:
        reasons.append("Состав кандидатов не подтверждён полностью")
    if not fresh(observed,now,PROMO_MAX_AGE) or not fresh(snapshot.fetched_at,now,PROMO_MAX_AGE):
        reasons.append("Условия акции устарели")
    if not fresh(product.checked_at,now,OBSERVATION_AGE):
        reasons.append("Цена товара устарела")
    low,high=discounted_range(facts)
    plan_discount=evidence.get("plan_discount")
    if (product.currency!="RUB" or evidence.get("currency")!="RUB"
            or base is None or base!=product.price or base!=base.to_integral_value()
            or current is None or current<=0 or current!=low or current!=high
            or current!=money(evidence.get("current"))
            or type(evidence.get("wb_discount")) is not int or evidence["wb_discount"]!=product.current_discount
            or type(plan_discount) is not int or not 0<=plan_discount<=99
            or planned is None or planned<=0
            or base*(HUNDRED-plan_discount)!=planned*HUNDRED):
        reasons.append("Цены, скидки или размеры не совпадают")
    elif policy_assessment(product,evidence)!="within" or not target_meets_floor(base,plan_discount,product.price_floor_rub):
        reasons.append("Нарушение действующей защиты цены или скидки")
    if any(v is None for v in values.values()):
        reasons.append("Не все расходы и целевая маржа указаны")
    elif not record or not fresh(record.updated_at,now,COST_MAX_AGE):
        reasons.append("Подтвердите актуальность расходов")
    if after is not None and not after["meets"]:
        reasons.append("Сценарная маржа ниже цели или нет положительного вклада")
    return {"before":before,"after":after,"minimum":minimum,"max_discount":discount,
            "recommended":not reasons and after is not None and after["meets"],
            "reasons":reasons,"observed_at":observed,"profit_verified":False}
