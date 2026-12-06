"""Read-only signed Analytics contract. No order-level buyer data or CSV jobs."""
import json,re
from datetime import timedelta,date
from decimal import Decimal
from urllib.request import Request
from urllib.error import HTTPError,URLError
from zoneinfo import ZoneInfo
from django.conf import settings
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing import api_usage,api_budget,wb_rate_gate,wb_service_secret
from billing.access import effective_plan,has_plan_capability
from .crypto import decrypt_token
from .models import Product
from .store_identity import wb_identity
from .wb import get_token_permissions,get_token_expiry,urlopen
from .wb_price_floor import money
from .ai_safety import contains_credential

HOST="https://seller-analytics-api.wildberries.ru"
FUNNEL="/api/analytics/v3/sales-funnel/products"
SEARCH="/api/v2/search-report/product/search-texts"
HISTORY="/api/analytics/v3/sales-funnel/products/history"
PAGE=50
CAP=250
SEARCH_LIMIT=20
MAX_BYTES=2*1024*1024
AGE=timedelta(hours=2)
class AnalyticsError(Exception): pass

def entitled(user):
    return bool(settings.NOSALE_SMART_ANALYTICS_READY and user.is_active and not user.is_superuser
        and effective_plan(user.pk)=="smart" and has_plan_capability(user.pk,"store_advice"))

def id_ok(n): return type(n) is int and 0<n<2**63
def count(n): return n if type(n) is int and 0<=n<2**31 else None

@sensitive_variables()
def check_token(account,token):
    rights=get_token_permissions(token) if isinstance(token,str) and 32<=len(token)<=4096 and not any(c.isspace() for c in token) else None
    expiry=get_token_expiry(token) if rights else None
    if not settings.NOSALE_SMART_ANALYTICS_READY or not settings.SAAS_WB_NETWORK_ENABLED:
        raise AnalyticsError("Аналитика API отключена.")
    if (not rights or rights["token_type"]!="base" or set(rights["categories"])!={"Аналитика"}
            or rights["access"]!="Только чтение" or (expiry and expiry<=timezone.now())):
        raise AnalyticsError("Нужен отдельный базовый токен «Аналитика» с правом только чтения.")
    try:
        if (account.marketplace!="wb" or not account.initial_sync_completed_at or not account.external_store_identity
                or wb_identity(token)!=account.external_store_identity or token==decrypt_token(account.token_ciphertext)):
            raise ValueError()
    except (ValueError,TypeError):
        raise AnalyticsError("Токен должен принадлежать подключённому магазину WB.") from None
    return token

def periods(now=None):
    today=(now or timezone.now()).astimezone(ZoneInfo("Europe/Moscow")).date()
    end=today-timedelta(days=1)
    start=end-timedelta(days=6)
    return {"selected":{"start":start.isoformat(),"end":end.isoformat()},
            "past":{"start":(start-timedelta(days=7)).isoformat(),"end":(start-timedelta(days=1)).isoformat()}}

def valid_periods(p,now=None):
    if not isinstance(p,dict) or set(p)!={"selected","past"}: return False
    try:
        s,e,ps,pe=[date.fromisoformat(p[k][x]) for k,x in (("selected","start"),("selected","end"),("past","start"),("past","end"))]
        today=(now or timezone.now()).astimezone(ZoneInfo("Europe/Moscow")).date()
        return all(set(p[k])=={"start","end"} for k in p) and e-s==pe-ps==timedelta(days=6) and s-pe==timedelta(days=1) and 0<(today-e).days<=2
    except (TypeError,KeyError,ValueError,AttributeError): return False

def _stat(raw,period,currency):
    if not isinstance(raw,dict) or raw.get("period")!=period:
        raise AnalyticsError("Период отчёта WB не совпал.")
    out={k:count(raw.get(v)) for k,v in (("opens","openCount"),("carts","cartCount"),("orders","orderCount"),("buyouts","buyoutCount"),("cancels","cancelCount"))}
    for k,v in (("order_amount","orderSum"),("buyout_amount","buyoutSum")):
        m=money(raw.get(v)) if currency=="RUB" else None
        out[k]=str(m) if m is not None else None
    conv=raw.get("conversions")
    for k,v in (("cart_pct","addToCartPercent"),("order_pct","cartToOrderPercent"),("buyout_pct","buyoutPercent")):
        n=money(conv.get(v)) if isinstance(conv,dict) else None
        out[k]=str(n) if n is not None and 0<=n<=100 else None
    return out

def normalize_funnel(raw,ids,period):
    data=raw.get("data") if isinstance(raw,dict) else None
    if not isinstance(data,dict) or not isinstance(data.get("products"),list) or len(data["products"])>len(ids):
        raise AnalyticsError("Не подтверждён состав воронки WB.")
    out=[]; seen=set()
    for item in data["products"]:
        p=item.get("product") if isinstance(item,dict) else None
        st=item.get("statistic") if isinstance(item,dict) else None
        nm=p.get("nmId") if isinstance(p,dict) else None
        if not id_ok(nm) or nm not in ids or nm in seen or not isinstance(st,dict):
            raise AnalyticsError("Лишний или повторный артикул в отчёте.")
        seen.add(nm)
        currency=data.get("currency")
        # No currency assumption if provider omits it.
        out.append({"nm_id":nm,"selected":_stat(st.get("selected"),period["selected"],currency),
            "past":_stat(st.get("past"),period["past"],currency)})
    return sorted(out,key=lambda row:row["nm_id"])

def normalize_history(raw,nm,period):
    if not isinstance(raw,list) or len(raw)>1:
        raise AnalyticsError("Не подтверждена дневная история.")
    if not raw: return []
    item=raw[0]
    p=item.get("product") if isinstance(item,dict) else None
    if not isinstance(p,dict) or type(p.get("nmId")) is not int or p["nmId"]!=nm or not isinstance(item.get("history"),list) or len(item["history"])>7:
        raise AnalyticsError("Неоднозначная дневная история.")
    out=[];seen=set()
    for day in item["history"]:
        stamp=day.get("date") if isinstance(day,dict) else None
        if not isinstance(stamp,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",stamp) or not period["start"]<=stamp<=period["end"] or stamp in seen:
            raise AnalyticsError("Дата истории не подтверждена.")
        try: date.fromisoformat(stamp)
        except ValueError: raise AnalyticsError("Дата истории не подтверждена.") from None
        seen.add(stamp)
        out.append({"date":stamp,**{key:count(day.get(field)) for key,field in (
            ("opens","openCount"),("carts","cartCount"),("orders","orderCount"),("buyouts","buyoutCount"))}})
    return sorted(out,key=lambda row:row["date"])


def normalize_search(raw,nm):
    data=raw.get("data") if isinstance(raw,dict) else None
    if not isinstance(data,dict) or not isinstance(data.get("items"),list) or len(data["items"])>SEARCH_LIMIT:
        raise AnalyticsError("Не подтверждён отчёт поисковых запросов.")
    out=[];seen=set()
    for item in data["items"]:
        if not isinstance(item,dict) or type(item.get("nmId")) is not int or item["nmId"]!=nm:
            raise AnalyticsError("Поисковый отчёт содержит чужой артикул.")
        text=item.get("text")
        if not isinstance(text,str) or not text.strip() or len(text)>200 or text in seen:
            raise AnalyticsError("Неоднозначная поисковая строка.")
        seen.add(text)
        if contains_credential(text) or any(ord(c)<32 for c in text): continue
        def value(k):
            field=item.get(k)
            return count(field.get("current")) if isinstance(field,dict) else None
        out.append({"text":text,"frequency":value("frequency"),"position":value("avgPosition"),
            "opens":value("openCard"),"carts":value("addToCart"),"orders":value("orders")})
    return out

def detail_fresh(report,nm,period,now):
    from django.utils.dateparse import parse_datetime
    if not isinstance(report,dict) or report.get("nm_id")!=nm or report.get("period")!=period:
        return False
    try:
        stamp=parse_datetime(report.get("fetched_at",""))
    except (ValueError,TypeError):
        return False
    return bool(stamp and timezone.is_aware(stamp) and timedelta(0)<=now-stamp<=AGE)


def recommendation(row):
    """Deterministic comparison only; never attribute causes or forecast."""
    a,b=row["selected"],row["past"]
    if a["orders"] is None or b["orders"] is None: return ""
    if a["orders"]<b["orders"]:
        return "Заказов меньше прошлого периода: проверьте доступность товара и изменения карточки."
    if a["opens"] is not None and b["opens"] is not None and a["opens"]<b["opens"]:
        return "Переходов меньше прошлого периода: проверьте видимость карточки."
    return ""

@sensitive_variables()
def fetch(account,token,action,ids,period):
    check_token(account,token)
    if not entitled(account.user) or not valid_periods(period) or type(ids) is not list or not 1<=len(ids)<=PAGE or any(not id_ok(n) for n in ids) or len(set(ids))!=len(ids):
        raise AnalyticsError("Некорректная выборка аналитики.")
    if set(ids)!=set(Product.objects.filter(account=account,active=True,nm_id__in=ids).values_list("nm_id",flat=True)):
        raise AnalyticsError("Товар не относится к текущему ассортименту.")
    scope=api_usage.scope_for(account)
    if api_usage.current_scope()!=scope: raise AnalyticsError("Нет контекста магазина.")
    if action=="funnel":
        path=FUNNEL
        body={"selectedPeriod":period["selected"],"pastPeriod":period["past"],
            "nmIds":ids,"skipDeletedNm":True,"limit":len(ids),"offset":0}
    elif action=="history" and len(ids)==1 and period==periods():
        path=HISTORY
        body={"selectedPeriod":period["selected"],"nmIds":ids,"skipDeletedNm":True,"aggregationLevel":"day"}
    elif action=="search" and len(ids)==1:
        path=SEARCH
        body={"currentPeriod":period["selected"],"pastPeriod":period["past"],
            "nmIds":ids,"topOrderBy":"orders","includeSubstitutedSKUs":False,
            "includeSearchTexts":True,"orderBy":{"field":"avgPosition","mode":"asc"},"limit":SEARCH_LIMIT}
    else: raise AnalyticsError("Недопустимый метод.")
    reservation=None; attempted=False; status=None; headers=None
    try:
        secret=wb_service_secret.header_for(HOST,token,scope=scope)
        if not secret.get("X-Client-Secret"): raise AnalyticsError("Подписанный доступ WB не подтверждён.")
        reservation=wb_rate_gate.reserve("base",HOST,"POST",path,scope,signed=True)
        if reservation is None: raise AnalyticsError("Лимит не подтверждён.")
        request=Request(HOST+path,method="POST",data=json.dumps(body).encode(),
            headers={"Authorization":token,"Content-Type":"application/json",**secret})
        with api_usage.attempt("wb","POST",HOST,path,body,scope=scope,signed=True) as receipt:
            attempted=True
            try:
                with urlopen(request,timeout=20) as response:
                    status=response.status;headers=response.headers
                    receipt.response(status,headers=headers)
                    payload=response.read(MAX_BYTES+1)
            except HTTPError as exc:
                status,headers=exc.code,exc.headers
                raise
            if status!=200 or len(payload)>MAX_BYTES: raise AnalyticsError("Ответ WB неполный.")
            raw=json.loads(payload)
            expected=list if action=="history" else dict
            receipt.decoded(raw,business_error=not isinstance(raw,expected) or (isinstance(raw,dict) and bool(raw.get("error"))))
            if not isinstance(raw,expected) or (isinstance(raw,dict) and raw.get("error")):
                raise AnalyticsError("WB не подтвердил отчёт.")
            if action=="history": return normalize_history(raw,ids[0],period["selected"])
            return normalize_funnel(raw,ids,period) if action=="funnel" else normalize_search(raw,ids[0])
    except HTTPError as exc:
        if exc.code==402 and action=="search":
            raise AnalyticsError("WB требует оплату или подписку «Джем». Доступ не подтверждён.") from None
        raise AnalyticsError("WB не подтвердил доступ или лимит аналитики.") from None
    except (wb_service_secret.SecretUnavailable,wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,
            api_budget.BudgetDenied,api_usage.UsageUnavailable,URLError,OSError,ValueError,TypeError):
        raise AnalyticsError("Аналитика недоступна: подпись, бюджет, лимит или ответ API.") from None
    finally:
        if reservation is not None:
            if attempted: wb_rate_gate.observe(reservation,status,headers)
            else: wb_rate_gate.cancel_unsent(reservation)
