"""Closed signed WB advertising read adapter. No trading endpoints."""
import json,re
from datetime import date,timedelta
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlencode
from urllib.request import Request
from urllib.error import HTTPError,URLError
from zoneinfo import ZoneInfo
from django.conf import settings
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing import api_usage,api_budget,wb_rate_gate,wb_service_secret
from billing.access import effective_plan,has_plan_capability
from .crypto import decrypt_token
from .store_identity import wb_identity
from .wb import get_token_permissions,get_token_expiry,urlopen
from .wb_price_floor import money

HOST="https://advert-api.wildberries.ru"
CAT="/api/advert/v3/adverts"
STATS="/api/advert/v4/fullstats"
BUDGET="/api/advert/v2/budget"
MAX_CAMPAIGNS=250
PAGE=50
MAX_ROWS=3000
MAX_BYTES=2*1024*1024
STATUSES={4:"Готова",7:"Завершена",9:"Активна",11:"Пауза"}
PLACEMENTS={"search","recommendations","combined"}
CONVERSIONS={"direct","associated","multicard"}
class AdsError(Exception): pass

def entitled(user):
    return bool(settings.NOSALE_SMART_ADS_READY and user.is_active and not user.is_superuser
        and effective_plan(user.pk)=="smart" and has_plan_capability(user.pk,"store_advice"))

def id_ok(n):
    return type(n) is int and 0<n<2**63

def count(n):
    return n if type(n) is int and 0<=n<2**31 else None

def cursor_ok(value):
    return isinstance(value,str) and len(value)<=2048 and (not value or bool(re.fullmatch(r"[A-Za-z0-9._~+/=-]+",value)))

@sensitive_variables()
def check_token(account,token):
    if not settings.NOSALE_SMART_ADS_READY or not settings.SAAS_WB_NETWORK_ENABLED:
        raise AdsError("Рекламный API пока отключён.")
    rights=get_token_permissions(token) if isinstance(token,str) and 32<=len(token)<=4096 and not any(c.isspace() for c in token) else None
    expiry=get_token_expiry(token) if rights else None
    if not rights or rights["token_type"]!="base" or set(rights["categories"])!={"Продвижение"} or (expiry and expiry<=timezone.now()):
        raise AdsError("Нужен отдельный базовый токен категории «Продвижение».")
    try:
        if (account.marketplace!="wb" or not account.initial_sync_completed_at
                or not account.external_store_identity or wb_identity(token)!=account.external_store_identity
                or token==decrypt_token(account.token_ciphertext)):
            raise ValueError()
    except (ValueError,TypeError):
        raise AdsError("Токен должен принадлежать подключённому магазину WB.") from None
    return token

def normalize_catalog(raw):
    if not isinstance(raw,dict) or not isinstance(raw.get("adverts"),list) or len(raw["adverts"])>PAGE or not cursor_ok(raw.get("next")):
        raise AdsError("WB не подтвердил страницу кампаний.")
    rows=[]; seen=set()
    for item in raw["adverts"]:
        if not isinstance(item,dict) or not id_ok(item.get("advertId")) or item["advertId"] in seen:
            raise AdsError("Неоднозначный состав кампаний.")
        seen.add(item["advertId"])
        s=item.get("settings"); nms=item.get("nms")
        if not isinstance(s,dict) or not isinstance(nms,list) or len(nms)>1000:
            raise AdsError("Не подтверждён состав товаров кампании.")
        ids=set(); products=[]
        for nm in nms:
            if not isinstance(nm,dict) or not id_ok(nm.get("nmId")) or nm["nmId"] in ids:
                raise AdsError("Неоднозначные товары кампании.")
            ids.add(nm["nmId"]); bids={}
            for b in nm.get("bids",[]) if isinstance(nm.get("bids"),list) else []:
                if not isinstance(b,dict) or not isinstance(b.get("type"),str) or b["type"] not in PLACEMENTS:
                    continue
                if b["type"] in bids:
                    raise AdsError("Неоднозначная ставка WB.")
                bids[b["type"]]=count(b.get("value"))
            products.append({"nm_id":nm["nmId"],"bids":{k:str((Decimal(v)/100).quantize(Decimal("0.01"))) if v is not None and item.get("currency")=="RUB" else None for k,v in bids.items()}})
        status=item.get("status")
        rows.append({"id":item["advertId"],"name":s["name"][:100] if isinstance(s.get("name"),str) else "",
            "status":status if type(status) is int and status in STATUSES else None,
            "status_label":STATUSES.get(status,"Неизвестно") if type(status) is int else "Неизвестно",
            "payment":s["paymentType"] if s.get("paymentType") in ("cpm","cpc") else None,
            "currency":item["currency"] if item.get("currency")=="RUB" else None,"products":products})
    return rows,raw["next"]

def normalize_stats(raw,campaign,start,end):
    if not isinstance(raw,dict) or not isinstance(raw.get("rows"),list) or len(raw["rows"])>MAX_ROWS:
        raise AdsError("Статистика неполная или превышает предел.")
    out=[]; seen=set()
    for row in raw["rows"]:
        if not isinstance(row,dict) or type(row.get("advertId")) is not int or row["advertId"]!=campaign or not id_ok(row.get("nmId")):
            raise AdsError("Некорректный состав статистики.")
        day=row.get("date"); placement=row.get("placement"); conversion=row.get("conversionType")
        if (not isinstance(day,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",day) or not start<=day<=end
                or not isinstance(placement,str) or placement not in PLACEMENTS
                or not isinstance(conversion,str) or conversion not in CONVERSIONS):
            raise AdsError("Неизвестное измерение рекламной статистики.")
        try: date.fromisoformat(day)
        except ValueError: raise AdsError("Некорректная дата статистики.") from None
        key=(day,row["nmId"],placement,conversion)
        if key in seen: raise AdsError("Повтор статистической строки.")
        seen.add(key)
        spend=money(row.get("sum")) if row.get("currency")=="RUB" else None
        orders_amount=money(row.get("sumPrice")) if row.get("currency")=="RUB" else None
        out.append({"date":day,"nm_id":row["nmId"],"placement":placement,"conversion":conversion,
            "spend":str(spend) if spend is not None else None,"order_amount":str(orders_amount) if orders_amount is not None else None,
            "orders":count(row.get("orders")),"views":count(row.get("views")),"clicks":count(row.get("clicks"))})
    return out

def metrics(rows):
    # Direct, associated and multicard attribution are shown separately.
    # No claim of realized revenue, profit or additive cross-type attribution.
    result=[]
    for typ in ("direct","associated","multicard"):
        group=[x for x in rows if x["conversion"]==typ]
        if not group: continue
        def total(k):
            vals=[money(x.get(k)) for x in group]
            return sum(vals,Decimal(0)) if all(v is not None for v in vals) else None
        spend,orders=total("spend"),total("order_amount")
        # DRR/ROAS on direct orders only, not a net sales ratio.
        result.append({"conversion":typ,"label":{"direct":"Прямые","associated":"Ассоциированные","multicard":"Мультикарточка"}[typ],"spend":spend,"order_amount":orders,
            "drr":round(spend*100/orders,2) if typ=="direct" and spend is not None and orders else None,
            "roas":round(orders/spend,2) if typ=="direct" and orders is not None and spend else None})
    return result

def normalize_budget(raw,campaign):
    if not isinstance(raw,dict) or not isinstance(raw.get("adverts"),list) or len(raw["adverts"])!=1:
        raise AdsError("Остаток бюджета не подтверждён.")
    row=raw["adverts"][0]
    if not isinstance(row,dict) or type(row.get("advertId")) is not int or row["advertId"]!=campaign:
        raise AdsError("Остаток бюджета не подтверждён.")
    # WB September digest (published Oct 2): total is in BASE units;
    # CPC daily limits and bid values are in MINOR units. Never divide total.
    total=money(row.get("total")) if row.get("currency")=="RUB" else None
    return {"total_rub":str(total) if total is not None else None,
            "currency":"RUB" if row.get("currency")=="RUB" else None}

@sensitive_variables()
def fetch(account,token,action,*,cursor="",campaign=None):
    check_token(account,token)
    scope=api_usage.scope_for(account)
    if api_usage.current_scope()!=scope:
        raise AdsError("Нет подтверждённого контекста магазина.")
    end=timezone.now().astimezone(ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)
    start=(end-timedelta(days=6)).isoformat(); end=end.isoformat()
    if action=="catalog" and cursor_ok(cursor):
        method,path,params,body="GET",CAT,{"limit":PAGE},None
        if cursor: params["next"]=cursor
    elif action=="detail" and id_ok(campaign):
        method,path,params,body="GET",CAT,{"advertIds":str(campaign)},None
    elif action=="stats" and id_ok(campaign):
        method,path,params,body="GET",STATS,{"advertIds":str(campaign),"beginDate":start,"endDate":end},None
    elif action=="budget" and id_ok(campaign):
        method,path,params,body="POST",BUDGET,None,{"advertIds":[campaign]}
    else: raise AdsError("Недопустимый запрос.")
    try:
        headers=wb_service_secret.header_for(HOST,token,scope=scope)
        if not headers.get("X-Client-Secret"): raise AdsError("Подписанный доступ WB не подтверждён.")
        reservation=wb_rate_gate.reserve("base",HOST,method,path,scope,signed=True)
        if reservation is None: raise AdsError("Лимит не подтверждён.")
        attempted=False; status=None; response_headers=None
        try:
            request=Request(HOST+path+("?"+urlencode(params) if params else ""),method=method,
                data=json.dumps(body).encode() if body else None,headers={"Authorization":token,"Content-Type":"application/json",**headers})
            with api_usage.attempt("wb",method,HOST,path,body,scope=scope,signed=True,params=params) as receipt:
                attempted=True
                try:
                    with urlopen(request,timeout=20) as response:
                        status=response.status; response_headers=response.headers
                        receipt.response(status,headers=response_headers)
                        payload=response.read(MAX_BYTES+1)
                except HTTPError as exc:
                    status,response_headers=exc.code,exc.headers
                    raise
                if status!=200 or len(payload)>MAX_BYTES: raise AdsError("Ответ WB неполный.")
                raw=json.loads(payload)
                receipt.decoded(raw,business_error=not isinstance(raw,dict) or bool(raw.get("error")))
                if not isinstance(raw,dict) or raw.get("error"): raise AdsError("WB не подтвердил запрос.")
        finally:
            if attempted: wb_rate_gate.observe(reservation,status,response_headers)
            else: wb_rate_gate.cancel_unsent(reservation)
        if action=="catalog": return normalize_catalog(raw)
        if action=="detail":
            rows,nxt=normalize_catalog(raw)
            if nxt or len(rows)!=1 or rows[0]["id"]!=campaign:
                raise AdsError("Статус конкретной кампании не подтверждён.")
            return rows[0]
        if action=="stats": return {"campaign":campaign,"start":start,"end":end,"rows":normalize_stats(raw,campaign,start,end)}
        return {"campaign":campaign,**normalize_budget(raw,campaign)}
    except (wb_service_secret.SecretUnavailable,wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,
            api_budget.BudgetDenied,api_usage.UsageUnavailable,HTTPError,URLError,OSError,ValueError,TypeError):
        raise AdsError("WB не подтвердил запрос: доступ, лимит, бюджет или ответ API.") from None
