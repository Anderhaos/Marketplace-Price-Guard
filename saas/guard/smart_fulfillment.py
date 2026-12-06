"""Bounded signed WB inventory, order-feed and FBW supply observations. No mutations."""
import json
from datetime import date, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables
from billing import api_usage, api_budget, wb_rate_gate, wb_service_secret
from billing.access import effective_plan, has_plan_capability
from . import smart_analytics as analytics
from .ai_safety import contains_credential
from .crypto import decrypt_token
from .models import Product
from .store_identity import wb_identity
from .wb import get_token_permissions, get_token_expiry, urlopen

HOST = analytics.HOST
SUPPLY_HOST = "https://supplies-api.wildberries.ru"
STOCK = "/api/v2/stocks-report/products/products"
WAREHOUSES = "/api/analytics/v1/stocks-report/wb-warehouses"
ORDERS = "/api/analytics/v1/order-feed"
SUPPLIES = "/api/v1/supplies"
LIMIT = 100
CAP = 250
MAX_OFFSET = 900
PAGED = frozenset(("warehouses", "orders", "supplies"))
AVAILABILITY = {"deficient": "Дефицит", "actual": "Хорошо продаётся", "balanced": "Сбалансировано",
                "nonActual": "Слабый спрос", "nonLiquid": "Неликвид", "invalidData": "Не рассчитано"}
STATUSES = {"order": "Заказ", "buyout": "Выкуп", "cancel": "Отмена",
            "return": "Возврат", "returnDefective": "Возврат брака"}
SUPPLY_STATUS = {1:"Не запланирована",2:"Запланирована",3:"Разрешена отгрузка",
                 4:"Приёмка",5:"Принята",6:"Разгружена"}
ACTIONS = {"stock_wb":"analytics","stock_mp":"analytics","warehouses":"analytics",
           "orders":"analytics","supplies":"supplies"}
LABELS = {"stock_wb":"Остатки WB (FBW)", "stock_mp":"Остатки продавца (сводно)",
          "warehouses":"Склады WB и размеры", "orders":"Лента заказов", "supplies":"Поставки FBW"}
AGES = {"stock_wb":timedelta(hours=2),"stock_mp":timedelta(hours=2),
        "warehouses":timedelta(minutes=30),"orders":timedelta(minutes=5),
        "supplies":timedelta(minutes=15)}


class FulfillmentError(Exception):
    pass


def entitled(user):
    return bool(settings.NOSALE_SMART_FULFILLMENT_READY and user.is_active and not user.is_superuser
                and effective_plan(user.pk) == "smart" and has_plan_capability(user.pk, "store_advice"))


@sensitive_variables()
def check_token(account, token, kind):
    if not entitled(account.user) or not settings.SAAS_WB_NETWORK_ENABLED:
        raise FulfillmentError("Доступ к остаткам и поставкам отключён.")
    if kind == "analytics":
        try:
            return analytics.check_token(account, token)
        except analytics.AnalyticsError as exc:
            raise FulfillmentError(str(exc)) from None
    if kind != "supplies":
        raise FulfillmentError("Неизвестный тип доступа.")
    rights = get_token_permissions(token) if isinstance(token,str) and 32<=len(token)<=4096 and not any(c.isspace() for c in token) else None
    expiry = get_token_expiry(token) if rights else None
    if (not rights or rights["token_type"]!="base" or set(rights["categories"])!={"Поставки"}
            or rights["access"]!="Только чтение" or (expiry and expiry<=timezone.now())):
        raise FulfillmentError("Нужен базовый токен «Поставки», только чтение.")
    try:
        if (account.marketplace!="wb" or not account.initial_sync_completed_at or not account.external_store_identity
                or wb_identity(token)!=account.external_store_identity or token==decrypt_token(account.token_ciphertext)):
            raise ValueError()
    except (ValueError,TypeError):
        raise FulfillmentError("Токен должен принадлежать подключённому магазину WB.") from None
    return token


def _list(raw,key,limit=LIMIT):
    data = raw.get("data") if isinstance(raw,dict) else None
    rows = data.get(key) if isinstance(data,dict) else None
    if not isinstance(rows,list) or len(rows)>limit:
        raise FulfillmentError("Некорректная или превышенная выборка WB.")
    return rows


def _count(value):
    return analytics.count(value)


def _stamp(value):
    try:
        d = parse_datetime(value) if isinstance(value,str) and len(value)<=64 else None
        return d if d and timezone.is_aware(d) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _duration(value):
    if not isinstance(value,dict):
        return None
    d,h = _count(value.get("days")), _count(value.get("hours"))
    return f"{d} д. {h} ч." if d is not None and h is not None and h<24 else None


def normalize_stock(raw,nm):
    rows = _list(raw,"items",1)
    if not rows:
        return []
    row=rows[0]
    if not isinstance(row,dict) or type(row.get("nmID")) is not int or row["nmID"]!=nm or row.get("isDeleted") is not False:
        raise FulfillmentError("Состав отчёта остатков не подтверждён.")
    metrics=row.get("metrics")
    if not isinstance(metrics,dict):
        raise FulfillmentError("Показатели остатков отсутствуют.")
    av=metrics.get("availability")
    return [{"stock":_count(metrics.get("stockCount")),"orders":_count(metrics.get("ordersCount")),
             "buyouts":_count(metrics.get("buyoutCount")),"turnover":_duration(metrics.get("avgStockTurnover")),
             "to_client":_count(metrics.get("toClientCount")),"from_client":_count(metrics.get("fromClientCount")),
             "availability":av if isinstance(av,str) and av in AVAILABILITY else None,
             "availability_label":AVAILABILITY.get(av) if isinstance(av,str) else None}]


def normalize_warehouses(raw,nm):
    out=[]; seen=set()
    for row in _list(raw,"items"):
        if not isinstance(row,dict) or type(row.get("nmId")) is not int or row["nmId"]!=nm or not analytics.id_ok(row.get("chrtId")):
            raise FulfillmentError("Отчёт содержит неизвестный товар или размер.")
        w=row.get("warehouseId")
        if type(w) is not int or not -(2**63)<w<2**63 or w==0 or (w,row["chrtId"]) in seen:
            raise FulfillmentError("Неоднозначная строка склада.")
        seen.add((w,row["chrtId"]))
        name=row.get("warehouseName")
        if not isinstance(name,str) or len(name)>160 or contains_credential(name) or any(ord(c)<32 for c in name):
            name=""
        out.append({"warehouse":w,"name":name,"size_id":row["chrtId"],"stock":_count(row.get("quantity")),
                    "to_client":_count(row.get("inWayToClient")),"from_client":_count(row.get("inWayFromClient"))})
    return out


def normalize_orders(raw,nm,period):
    rows=_list(raw,"orders")
    stamp=_stamp(raw["data"].get("snapshotTime"))
    if not stamp or stamp>timezone.now()+timedelta(minutes=1):
        raise FulfillmentError("Снимок ленты заказов не подтверждён.")
    start,end=(_stamp(period[k]) for k in ("start","end"))
    seen=set();counts={}
    for row in rows:
        if not isinstance(row,dict) or type(row.get("nmId")) is not int or row["nmId"]!=nm:
            raise FulfillmentError("Лента содержит другой товар.")
        srid=row.get("srid")
        updated=_stamp(row.get("updatedAt"))
        if not isinstance(srid,str) or not 1<=len(srid)<=128 or srid in seen or not updated or not start<=updated<=end:
            raise FulfillmentError("Неоднозначная строка ленты заказов.")
        seen.add(srid)
        status=row.get("status")
        label=STATUSES.get(status,"Прочий статус") if isinstance(status,str) else "Неизвестный статус"
        scheme="Склад продавца" if row.get("isMp") is True else "Склад WB" if row.get("isMp") is False else "Неизвестная схема"
        counts[(scheme,label)]=counts.get((scheme,label),0)+1
    return [{"scheme":k[0],"status":k[1],"count":v} for k,v in sorted(counts.items())],stamp.isoformat(),len(rows)


def normalize_supplies(raw):
    if not isinstance(raw,list) or len(raw)>LIMIT:
        raise FulfillmentError("Некорректная выборка поставок.")
    rows=[];seen=set()
    for row in raw:
        if not isinstance(row,dict):
            raise FulfillmentError("Некорректная поставка.")
        supply,preorder=row.get("supplyID"),row.get("preorderID")
        if supply is not None and not analytics.id_ok(supply) or preorder is not None and not analytics.id_ok(preorder):
            raise FulfillmentError("Некорректный идентификатор поставки.")
        key=("supply",supply) if supply else ("preorder",preorder)
        if not key[1] or key in seen:
            raise FulfillmentError("Повторная или неизвестная поставка.")
        seen.add(key)
        st=row.get("statusID")
        rows.append({"supply":supply,"preorder":preorder,
                     "status":SUPPLY_STATUS.get(st,"Неизвестно") if type(st) is int else "Неизвестно",
                     "planned":_stamp(row.get("supplyDate")).isoformat() if _stamp(row.get("supplyDate")) else None,
                     "accepted":_stamp(row.get("factDate")).isoformat() if _stamp(row.get("factDate")) else None})
    return rows


def fresh(report,action,nm=None,now=None):
    now=now or timezone.now()
    stamp=_stamp(report.get("fetched_at")) if isinstance(report,dict) else None
    return bool(stamp and report.get("nm_id")==nm and timedelta(0)<=now-stamp<=AGES[action]
                and (action not in ("stock_wb","stock_mp","orders") or report.get("day_period")==analytics.periods(now)["selected"]))


def recommendation(report,action):
    if action not in ("stock_wb","stock_mp") or not report.get("rows"):
        return ""
    row=report["rows"][0]
    if row["stock"] is not None and row["availability"]=="deficient":
        return ("Проверьте потребность в поставке FBW." if action=="stock_wb"
                else "Проверьте доступность товара на собственных складах.")
    return ""


@sensitive_variables()
def fetch(account,token,action,nm=None,*,offset=0,snapshot_time=None):
    kind=ACTIONS.get(action)
    check_token(account,token,kind)
    if kind=="analytics" and (not analytics.id_ok(nm) or not Product.objects.filter(account=account,active=True,nm_id=nm).exists()):
        raise FulfillmentError("Товар не относится к активному ассортименту.")
    if kind=="supplies" and nm is not None:
        raise FulfillmentError("Недопустимый параметр поставок.")
    if (type(offset) is not int or not 0<=offset<=MAX_OFFSET or offset%LIMIT
            or (offset and action not in PAGED) or
            (snapshot_time is not None and (action!="orders" or not _stamp(snapshot_time))) or
            (action=="orders" and offset and not snapshot_time)):
        raise FulfillmentError("Недопустимая страница отчёта.")
    scope=api_usage.scope_for(account)
    if api_usage.current_scope()!=scope:
        raise FulfillmentError("Нет контекста магазина.")
    day_period=analytics.periods()["selected"]; params=None; period=None; host=HOST
    if action in ("stock_wb","stock_mp"):
        path=STOCK
        body={"nmIDs":[nm],"currentPeriod":day_period,"stockType":"wb" if action=="stock_wb" else "mp",
              "skipDeletedNm":True,"orderBy":{"field":"avgOrders","mode":"asc"},
              "availabilityFilters":list(AVAILABILITY),"limit":1,"offset":0}
    elif action=="warehouses":
        path=WAREHOUSES; body={"nmIds":[nm],"limit":LIMIT,"offset":offset}
    elif action=="orders":
        path=ORDERS
        period={"start":day_period["start"]+"T00:00:00+03:00",
                "end":day_period["end"]+"T23:59:59.999999+03:00"}
        body={"nmIds":[nm],"selectedPeriod":period,"pagination":{"offset":offset,"limit":LIMIT}}
        if snapshot_time is not None:
            body["pagination"]["snapshotTime"]=snapshot_time
    elif action=="supplies":
        host=SUPPLY_HOST;path=SUPPLIES;params={"limit":LIMIT,"offset":offset}
        body={"statusIDs":[1,2,3,4,5,6]}
    else:
        raise FulfillmentError("Недопустимый метод.")
    reservation=None; attempted=False; status=None; headers=None
    try:
        secret=wb_service_secret.header_for(host,token,scope=scope)
        if not secret.get("X-Client-Secret"):
            raise FulfillmentError("Подписанный доступ WB не подтверждён.")
        reservation=wb_rate_gate.reserve("base",host,"POST",path,scope,signed=True)
        if reservation is None:
            raise FulfillmentError("Лимит не подтверждён.")
        req=Request(host+path+("?"+urlencode(params) if params else ""),method="POST",data=json.dumps(body).encode(),
                    headers={"Authorization":token,"Content-Type":"application/json",**secret})
        with api_usage.attempt("wb","POST",host,path,body,scope=scope,signed=True,params=params) as receipt:
            attempted=True
            try:
                with urlopen(req,timeout=20) as response:
                    status=response.status;headers=response.headers
                    receipt.response(status,headers=headers)
                    payload=response.read(analytics.MAX_BYTES+1)
            except HTTPError as exc:
                status,headers=exc.code,exc.headers
                raise
            if status==204 and action=="warehouses":
                return {"nm_id":nm,"rows":[],"fetched_at":timezone.now().isoformat(),"partial":True,
                        "no_data":True,"offset":offset,"has_next":False}
            if status!=200 or len(payload)>analytics.MAX_BYTES:
                raise FulfillmentError("Ответ WB неполный.")
            raw=json.loads(payload)
            expected=list if action=="supplies" else dict
            receipt.decoded(raw,business_error=not isinstance(raw,expected) or (isinstance(raw,dict) and bool(raw.get("error"))))
            if not isinstance(raw,expected) or (isinstance(raw,dict) and raw.get("error")):
                raise FulfillmentError("WB не подтвердил отчёт.")
            result={"nm_id":nm,"fetched_at":timezone.now().isoformat(),"day_period":day_period,"partial":True,
                    "offset":offset,"has_next":False}
            if action in ("stock_wb","stock_mp"):
                rows=normalize_stock(raw,nm)
                result.update(rows=rows,partial=not bool(rows))
            elif action=="warehouses":
                rows=normalize_warehouses(raw,nm)
                result.update(rows=rows,partial=bool(offset or len(rows)>=LIMIT or not rows),
                              has_next=len(rows)==LIMIT and offset<MAX_OFFSET)
            elif action=="orders":
                rows,stamp,count=normalize_orders(raw,nm,period)
                if snapshot_time is not None and _stamp(stamp)!=_stamp(snapshot_time):
                    raise FulfillmentError("WB изменил снимок. Начните отчёт заново.")
                result.update(rows=rows,snapshot_time=stamp,sample_count=count,partial=bool(offset or count),
                              has_next=count>0 and offset<MAX_OFFSET, next_offset=offset+LIMIT)
            else:
                rows=normalize_supplies(raw)
                result.update(rows=rows,partial=bool(offset or len(rows)>=LIMIT),
                              has_next=len(rows)==LIMIT and offset<MAX_OFFSET)
            return result
    except (wb_service_secret.SecretUnavailable,wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,
            api_budget.BudgetDenied,api_usage.UsageUnavailable,URLError,OSError,ValueError,TypeError):
        raise FulfillmentError("WB не подтвердил доступ, бюджет, лимит или ответ.") from None
    finally:
        if reservation is not None:
            if attempted: wb_rate_gate.observe(reservation,status,headers)
            else: wb_rate_gate.cancel_unsent(reservation)
