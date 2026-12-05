"""Historical WB evidence, never actual profit or an automatic cost edit.

Only a complete bounded period may produce observed aggregates. Keep
provider fields separate; for_pay already includes commission/acquiring.
No provider calls, writes, inferred funding or allocation of store charges.
"""
from datetime import date,timedelta
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo
from django.utils import timezone
from .finance import MAX_DETAIL_STORED_ROWS
from .finance_period import MODE,enabled
from .promo_economics import fresh,inputs

AGE=timedelta(days=7)
PERIOD_AGE=timedelta(days=30)
CENT=Decimal("0.01")
LIMIT=Decimal("100000000000")
# Exclude unknown operation types rather than silently treating them as zero.
# A sale/return requires matching document and operation classifications.
KNOWN=("sale","return","logistics")


def _amount(raw):
    if not isinstance(raw,str) or not re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,6})?",raw):
        return None
    try:
        n=Decimal(raw)
        return n if n.is_finite() and abs(n)<=LIMIT else None
    except InvalidOperation:
        return None


def _count(value):
    return value if type(value) is int and 0<=value<2**31 else None


def _id(value):
    return type(value) is int and 0<value<2**63


def _day(raw):
    if not isinstance(raw,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _unavailable(reason):
    return {"status":reason,"products":{},"profit_verified":False}


def _round(value):
    return value.quantize(CENT,rounding=ROUND_HALF_UP)


def _mean(total,denominator):
    return _round(total/denominator) if denominator else None


def period_history(account,snapshot,ids,*,now):
    """Single pass over <=300 stored rows; caller enforces Smart + Finance entitlement.

    Complete means API pagination ended (204), NOT accounting reconciliation.
    Per-SKU metrics only for classifiable rows. Store-wide unallocated
    adjustments suppress any claim of full expenses, not the independent
    observed sums of recognized item transactions.
    """
    if account.marketplace!="wb" or not enabled() or not snapshot or snapshot.mode!=MODE:
        return _unavailable("unavailable")
    if (snapshot.account_id!=account.pk or not account.external_store_identity
            or snapshot.period_identity!=account.external_store_identity
            or not snapshot.encrypted_finance_token or not snapshot.consented_at):
        return _unavailable("unavailable")
    if snapshot.detail_partial is not False or snapshot.last_error or snapshot.locked_until:
        return _unavailable("partial")
    if (not fresh(snapshot.detail_fetched_at,now,AGE)
            or not snapshot.consented_at or not timezone.is_aware(snapshot.consented_at)
            or snapshot.consented_at>now
            or snapshot.consented_at>snapshot.detail_fetched_at):
        return _unavailable("stale")
    start,end=snapshot.period_start,snapshot.period_end
    today=now.astimezone(ZoneInfo("Europe/Moscow")).date()
    if type(start) is not date or type(end) is not date or not 0<=(end-start).days<=30 or end>=today:
        return _unavailable("invalid")
    if today-end>PERIOD_AGE:
        return _unavailable("stale")
    rows=snapshot.detail_rows
    if not isinstance(rows,list) or len(rows)>MAX_DETAIL_STORED_ROWS:
        return _unavailable("invalid")
    groups={nm:[] for nm in ids}
    previous=0
    unallocated=0
    for row in rows:
        if not isinstance(row,dict) or not _id(row.get("rrd_id")) or row["rrd_id"]<=previous or not _id(row.get("report_id")):
            return _unavailable("invalid")
        previous=row["rrd_id"]
        nm=row.get("nm_id")
        if not _id(nm):
            unallocated+=1
            continue
        if nm in groups:
            groups[nm].append(row)
    result={}
    for nm,group in groups.items():
        result[nm]=_product_history(group,start,end)
    return {"status":"observed","start":start,"end":end,"fetched_at":snapshot.detail_fetched_at,
            "unallocated_rows":unallocated,"products":result,"profit_verified":False}


def _product_history(rows,start,end):
    if not rows:
        return {"status":"no_rows","profit_verified":False}
    sales=returns=delivery_rows=0
    excluded=0
    sale_pay=return_pay=sale_price=commission_weight=logistics=Decimal(0)
    sale_pay_known=return_pay_known=price_known=commission_known=logistics_known=True
    for row in rows:
        day=_day(row.get("operation_date"))
        op=row.get("operation")
        doc=row.get("document_type")
        if row.get("currency")!="RUB" or not day or not start<=day<=end:
            excluded+=1
            continue
        if op in ("sale","return") and doc==op:
            # Delivery fees on other operations and rebilled logistics are
            # not safely additive. Suppress the comparison, not sale counts.
            for field in ("logistics","rebill_logistics"):
                raw=row.get(field)
                if raw is not None and _amount(raw)!=Decimal(0):
                    logistics_known=False
            qty=_count(row.get("quantity"))
            if not qty:
                excluded+=1
                continue
            pay=_amount(row.get("for_pay"))
            # Do not impose a sign convention on provider returns.
            # Report return amounts separately as reported, never subtract
            # them automatically from sale proceeds.
            if op=="return":
                returns+=qty
                if pay is None:
                    return_pay_known=False
                else:
                    return_pay+=pay
                continue
            sales+=qty
            if pay is None or pay<0:
                sale_pay_known=False
            else:
                sale_pay+=pay
            # retailPriceWithDisc is the seller unit price, not retailAmount.
            price=_amount(row.get("price_with_discount"))
            pct=_amount(row.get("commission_pct"))
            if price is None or price<=0:
                price_known=False
            else:
                sale_price+=price*qty
            if pct is None or not 0<=pct<=100:
                commission_known=False
            else:
                commission_weight+=pct*qty
        elif op=="logistics" and doc=="unknown":
            delivery_rows+=1
            value=_amount(row.get("logistics"))
            if value is None or value<0 or (row.get("rebill_logistics") is not None and _amount(row["rebill_logistics"])!=Decimal(0)):
                logistics_known=False
            else:
                logistics+=value
        else:
            excluded+=1
    # Mixed unknown/non-RUB/malformed operation rows for this SKU mean
    # even the denominator is incomplete: no unit comparison.
    if excluded:
        return {"status":"ambiguous","rows":len(rows),"excluded":excluded,"profit_verified":False}
    return {"status":"observed","rows":len(rows),"sales":sales,"returns":returns,
        "sale_pay":_round(sale_pay) if sales and sale_pay_known else None,
        "return_pay":_round(return_pay) if returns and return_pay_known else None,
        "sale_pay_per_unit":_mean(sale_pay,sales) if sale_pay_known else None,
        "seller_price_per_unit":_mean(sale_price,sales) if price_known else None,
        "commission_pct":_mean(commission_weight,sales) if commission_known else None,
        "logistics":_round(logistics) if delivery_rows and logistics_known else None,
        "logistics_per_sale":_mean(logistics,sales) if delivery_rows and logistics_known else None,
        "profit_verified":False}


def compare(history,record):
    """Compare assumptions vs observed separate metrics; no inferred margin."""
    if history.get("status")!="observed":
        return {}
    values=inputs(record)
    result={}
    for key,actual,assumed in (
        ("commission",history.get("commission_pct"),values["commission_pct"]),
        ("logistics",history.get("logistics_per_sale"),values["logistics_rub"]),
    ):
        result[key]={"actual":actual,"assumed":assumed,
            "difference":_round(actual-assumed) if actual is not None and assumed is not None else None}
    return result
