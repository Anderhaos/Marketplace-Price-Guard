"""Signed basic WB Finance detail by period; bounded manual reads only."""
import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.request import Request
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from billing import api_usage, api_budget, wb_rate_gate
from .crypto import decrypt_token
from .finance import (BASE_URL, FinanceUnavailable, MAX_DETAIL_ROWS, DETAIL_FIELDS,
    _date_bound, _positive_id, _bounded_percent, _finance_response, _secret_headers, _NO_CONTENT,
    normalize_report_detail_page)
from .store_identity import wb_identity
from .wb import get_token_permissions

PATH="/api/finance/v1/sales-reports/detailed"
MODE="base_period"
EXTRA_FIELDS=("docTypeName","sellerOperName","quantity","commissionPercent",
    "ppvzSalesCommission","deliveryService","acquiringFee","deliveryAmount","returnAmount",
    "paidStorage","paidAcceptance","penalty","deduction","additionalPayment",
    "rebillLogisticCost","retailPriceWithDisc","rrDate")
FIELDS=DETAIL_FIELDS+EXTRA_FIELDS
AMOUNTS={"commission_amount":"ppvzSalesCommission","logistics":"deliveryService",
    "acquiring":"acquiringFee","storage":"paidStorage","acceptance":"paidAcceptance",
    "penalty":"penalty","deduction":"deduction","additional_payment":"additionalPayment",
    "rebill_logistics":"rebillLogisticCost","price_with_discount":"retailPriceWithDisc"}
DOCUMENTS={"Продажа":"sale","Возврат":"return"}
OPERATIONS={**DOCUMENTS,"Логистика":"logistics","Доставка":"logistics"}


def enabled():
    return bool(settings.SAAS_WB_NETWORK_ENABLED and settings.NOSALE_WB_FINANCE_ENABLED
                and getattr(settings,"NOSALE_WB_FINANCE_PERIOD_READY",False))


def period_bounds(start,end,*,today=None):
    start,end=_date_bound(start),_date_bound(end)
    today=today or timezone.now().astimezone(ZoneInfo("Europe/Moscow")).date()
    if start.isoformat()<"2024-01-29" or end<start or (end-start).days>30 or end>=today:
        raise FinanceUnavailable("Выберите завершившийся период до 31 дня.")
    return start,end


@sensitive_variables()
def require_base_finance_token(value,store):
    """Claims are only a prefilter. Same already-connected WB seller identity."""
    if not enabled():
        raise FinanceUnavailable("Финансовый доступ по периоду пока отключён.")
    value=(value or "").strip()
    if not 32<=len(value)<=4096 or any(ch.isspace() for ch in value):
        raise FinanceUnavailable("Нужен отдельный базовый токен категории «Финансы».")
    rights=get_token_permissions(value)
    if not rights or rights["token_type"]!="base" or set(rights["categories"])!={"Финансы"}:
        raise FinanceUnavailable("Нужен отдельный базовый токен только категории «Финансы».")
    try:
        if (store.marketplace!="wb" or not store.external_store_identity or not store.initial_sync_completed_at
                or wb_identity(value)!=store.external_store_identity
                or value==decrypt_token(store.token_ciphertext)):
            raise ValueError("identity mismatch")
    except (ValueError,TypeError):
        raise FinanceUnavailable("Финансовый токен должен принадлежать подключённому магазину WB.") from None
    return value


def _fact(value):
    """Bound and preserve up to six decimal places; never guess missing amounts."""
    if isinstance(value,bool) or not isinstance(value,(str,int,float,Decimal)):
        return None
    if isinstance(value,str) and len(value)>48:
        return None
    try:
        n=Decimal(str(value))
        if not n.is_finite() or abs(n)>Decimal("100000000000") or n!=n.quantize(Decimal("0.000001")):
            return None
        return format(n.quantize(Decimal("0.000001")),"f").rstrip("0").rstrip(".")
    except (InvalidOperation,ValueError,OverflowError):
        return None


def _count(value):
    return value if type(value) is int and 0<=value<2**31 else None


def normalize_period_page(raw,*,after_rrd_id=0):
    if type(after_rrd_id) is not int or not 0<=after_rrd_id<2**63:
        raise FinanceUnavailable("Некорректный курсор WB.")
    if not isinstance(raw,list) or not 0<len(raw)<=MAX_DETAIL_ROWS:
        raise FinanceUnavailable("WB не подтвердил страницу финансовых операций.")
    rows=[]
    previous=after_rrd_id
    for item in raw:
        if not isinstance(item,dict):
            raise FinanceUnavailable("Некорректная финансовая строка.")
        # Each line carries its own report ID. Strict global cursor order
        # must advance even when several reports are returned in one page.
        report_id=_positive_id(item.get("reportId"))
        row=normalize_report_detail_page([item],report_id,after_rrd_id=previous)[0]
        previous=row["rrd_id"]
        op=item.get("sellerOperName")
        doc=item.get("docTypeName")
        row.update(operation=OPERATIONS.get(op,"unknown") if isinstance(op,str) else "unknown",
            document_type=DOCUMENTS.get(doc,"unknown") if isinstance(doc,str) else "unknown",
            quantity=_count(item.get("quantity")),delivery_count=_count(item.get("deliveryAmount")),
            reverse_delivery_count=_count(item.get("returnAmount")),
            commission_pct=_bounded_percent(item.get("commissionPercent")))
        try:
            row["operation_date"]=_date_bound(item.get("rrDate")).isoformat()
        except FinanceUnavailable:
            row["operation_date"]=None
        # Preserve provider amounts as reported; never add overlapping
        # components or assume signs of returns/deductions.
        row.update({name:_fact(item.get(field)) for name,field in AMOUNTS.items()})
        rows.append(row)
    return rows


@sensitive_variables()
def fetch_period_page(store,token,start,end,cursor=0):
    token=require_base_finance_token(token,store)
    start,end=period_bounds(start,end)
    if type(cursor) is not int or not 0<=cursor<2**63:
        raise FinanceUnavailable("Некорректный курсор WB.")
    scope=api_usage.current_scope()
    if scope!=api_usage.scope_for(store):
        raise FinanceUnavailable("Не подтверждён контекст магазина.")
    headers=_secret_headers(token)
    if not headers.get("X-Client-Secret"):
        raise FinanceUnavailable("Подписанный доступ WB Finance пока недоступен.")
    body=json.dumps({"dateFrom":start.isoformat(),"dateTo":end.isoformat(),
        "period":"weekly","limit":MAX_DETAIL_ROWS,"rrdId":cursor,"fields":list(FIELDS)},
        separators=(",",":")).encode()
    request=Request(BASE_URL+PATH,data=body,method="POST",
        headers={"Authorization":token,"Accept":"application/json","Content-Type":"application/json",**headers})
    try:
        reservation=wb_rate_gate.reserve("base",BASE_URL,"POST",PATH,scope,signed=True)
        if reservation is None:
            raise FinanceUnavailable("Лимит WB Finance не подтверждён.")
        raw=_finance_response(request,PATH,body,True,reservation=reservation)
        if raw is _NO_CONTENT:
            return [],False
        return normalize_period_page(raw,after_rrd_id=cursor),True
    except (wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable):
        raise FinanceUnavailable("Лимит WB Finance: повторите позже.") from None
    except (api_budget.BudgetDenied,api_usage.UsageUnavailable):
        raise FinanceUnavailable("Бюджет или учёт запроса WB не подтверждён.") from None
    except HTTPError as exc:
        raise FinanceUnavailable("WB не подтвердил финансовую страницу.") from None
    except (URLError,TimeoutError,OSError):
        raise FinanceUnavailable("WB Finance временно недоступен.") from None
