"""Read-only WB content and questions/feedback, seller-only local draft previews."""
import json,re
from datetime import timedelta
from urllib.parse import urlencode
from urllib.request import Request
from urllib.error import HTTPError,URLError
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables
from billing import api_usage,api_budget,wb_rate_gate,wb_service_secret
from billing.access import effective_plan,has_plan_capability
from .ai_safety import contains_credential
from .crypto import decrypt_token,encrypt_token
from .store_identity import wb_identity
from .models import Product
from .wb import WBClient,WBApiError,get_token_permissions,get_token_expiry,urlopen

HOST="https://feedbacks-api.wildberries.ru"
PATHS={"questions":"/api/v1/questions","feedbacks":"/api/v1/feedbacks"}
KINDS={"card":"content","questions":"feedback","feedbacks":"feedback"}
SCOPES={"content":"Контент","feedback":"Вопросы и отзывы"}
LABELS={"card":"Карточка товара","questions":"Вопросы","feedbacks":"Отзывы"}
AGE=timedelta(minutes=30)
TAKE=20
MAX_OFFSET=180
MAX_BYTES=2*1024*1024
MAX_PRODUCTS=250

class ContentError(Exception): pass

def entitled(user):
    return bool(settings.NOSALE_SMART_CONTENT_READY and user.is_active and not user.is_superuser
        and effective_plan(user.pk)=="smart" and has_plan_capability(user.pk,"store_advice"))

def id_ok(n): return type(n) is int and 0<n<2**63

@sensitive_variables()
def check_token(account,token,kind):
    rights=get_token_permissions(token) if isinstance(token,str) and 32<=len(token)<=4096 and not any(c.isspace() for c in token) else None
    expiry=get_token_expiry(token) if rights else None
    if not entitled(account.user) or not settings.SAAS_WB_NETWORK_ENABLED:
        raise ContentError("Доступ к API отключён.")
    if (kind not in SCOPES or not rights or rights["token_type"]!="base"
            or set(rights["categories"])!={SCOPES[kind]} or rights["access"]!="Только чтение"
            or (expiry and expiry<=timezone.now())):
        raise ContentError("Нужен отдельный базовый токен выбранной категории, только чтение.")
    try:
        if (account.marketplace!="wb" or not account.initial_sync_completed_at or not account.external_store_identity
                or wb_identity(token)!=account.external_store_identity or token==decrypt_token(account.token_ciphertext)):
            raise ValueError()
    except (ValueError,TypeError):
        raise ContentError("Токен должен принадлежать подключённому магазину WB.") from None
    return token

def stamp(value):
    try:
        d=parse_datetime(value) if isinstance(value,str) and len(value)<=64 else None
        return d if d and timezone.is_aware(d) else None
    except (TypeError,ValueError,OverflowError):
        return None

def text(value,limit,*,required=False):
    if (not isinstance(value,str) or len(value)>limit or contains_credential(value)
            or any(ord(c)<32 and c not in "\r\n\t" for c in value) or (required and not value.strip())):
        raise ContentError("Текст отсутствует, превышает предел или содержит недопустимые данные.")
    return value

def display_text(value,limit):
    if value is None: return ""
    if not isinstance(value,str): return ""
    try: return text(value[:limit],limit)
    except ContentError: return "[скрыто]"

def normalize_card(page,nm):
    matches=[x for x in page if x.get("nmID")==nm]
    if len(matches)!=1:
        raise ContentError("WB не подтвердил точную карточку.")
    card=matches[0]
    if not stamp(card.get("updatedAt")) or not id_ok(card.get("subjectID")):
        raise ContentError("Версия или категория карточки не подтверждена.")
    chars=card.get("characteristics")
    if not isinstance(chars,list) or len(chars)>200:
        raise ContentError("Характеристики карточки не подтверждены.")
    seen=set();rows=[]
    for item in chars:
        if not isinstance(item,dict) or not id_ok(item.get("id")) or item["id"] in seen:
            raise ContentError("Неоднозначные характеристики.")
        seen.add(item["id"]);value=item.get("value")
        if not isinstance(value,(str,int,float,list)) or isinstance(value,bool): continue
        if isinstance(value,list) and (len(value)>30 or any(type(v) not in (str,int,float) for v in value)): continue
        encoded=json.dumps(value,ensure_ascii=False,allow_nan=False)
        if len(encoded)>2000 or contains_credential(encoded): continue
        rows.append({"id":item["id"],"name":display_text(item.get("name"),120),"value":encoded})
    return {"nm_id":nm,"updated_at":card["updatedAt"],"subject":card["subjectID"],
            "title":text(card.get("title",""),500),"description":text(card.get("description",""),10000),
            "characteristics":rows}

def normalize_messages(raw,action,nm,answered):
    data=raw.get("data") if isinstance(raw,dict) and raw.get("error") is False else None
    rows=data.get(action) if isinstance(data,dict) else None
    if not isinstance(rows,list) or len(rows)>TAKE:
        raise ContentError("WB не подтвердил список обращений.")
    out=[];seen=set()
    for row in rows:
        product=row.get("productDetails") if isinstance(row,dict) else None
        if not isinstance(product,dict) or type(product.get("nmId")) is not int or product["nmId"]!=nm:
            raise ContentError("Обращение относится к другому товару.")
        key=row.get("id")
        if not isinstance(key,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",key) or key in seen or not stamp(row.get("createdDate")):
            raise ContentError("Неоднозначное обращение.")
        seen.add(key)
        answer=row.get("answer")
        if answer is not None and not isinstance(answer,dict):
            raise ContentError("Статус ответа не подтверждён.")
        # An answered/moderating row in the unanswered filter is never draftable.
        state=row.get("state")
        answer_state=answer.get("state") if answer else None
        rating=row.get("productValuation")
        out.append({"id":key,"created":row["createdDate"],"text":display_text(row.get("text"),5000),
                    "pros":display_text(row.get("pros"),1500) if action=="feedbacks" else "",
                    "cons":display_text(row.get("cons"),1500) if action=="feedbacks" else "",
                    "rating":rating if type(rating) is int and 1<=rating<=5 and action=="feedbacks" else None,
                    "state":state if isinstance(state,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}",state) else "",
                    "answer_state":answer_state if isinstance(answer_state,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}",answer_state) else "",
                    "answer":display_text(answer.get("text"),5000) if answer else "",
                    "draftable":not answered and answer is None and (state=="suppliersPortalSynch" or (action=="feedbacks" and state=="wbRu")) and row.get("isWarned") is not True})
    return out

@sensitive_variables()
def unpack(snapshot):
    try:
        raw=json.loads(decrypt_token(snapshot.encrypted_reports)) if snapshot.encrypted_reports else {}
        if not isinstance(raw,dict): raise ValueError()
        return raw
    except (ValueError,TypeError):
        raise ContentError("Сохранённые данные недоступны; переподключите категорию.") from None

@sensitive_variables()
def pack(reports):
    raw=json.dumps(reports,ensure_ascii=False,allow_nan=False)
    if len(raw.encode())>MAX_BYTES: raise ContentError("Снимок превышает предел.")
    return encrypt_token(raw)

def fresh(report,now=None):
    observed=stamp(report.get("fetched_at")) if isinstance(report,dict) else None
    return bool(observed and timedelta(0)<=(now or timezone.now())-observed<=AGE)

def card_preview(report,field,value,facts):
    if not fresh(report) or not report.get("card"):
        raise ContentError("Обновите карточку.")
    card=report["card"]
    facts=text(facts.strip(),2000,required=True)
    value=text(value.strip(),10000,required=True)
    if field in ("title","description"):
        limit=60 if field=="title" else 10000
        before=card[field]; after=text(value,limit,required=True); label=field
    elif isinstance(field,str) and field.startswith("char:"):
        key=field.removeprefix("char:")
        row=next((x for x in card["characteristics"] if str(x["id"])==key),None)
        if not row: raise ContentError("Характеристика не подтверждена.")
        before=row["value"]; after=text(value,2000,required=True); label=row["name"] or key
    else: raise ContentError("Недопустимое поле.")
    if before==after: raise ContentError("Нет изменений.")
    return {"field":field,"label":label,"before":before,"after":after,"facts":facts,
            "source_version":card["updated_at"],"state":"local_preview"}

def reply_preview(report,index,value):
    if not fresh(report) or report.get("answered"):
        raise ContentError("Обновите список неотвеченных обращений.")
    rows=report.get("rows",[])
    if type(index) is not int or not 0<=index<len(rows) or not rows[index]["draftable"]:
        raise ContentError("Ответ недоступен для этого статуса.")
    value=text(value.strip(),5000,required=True)
    if len(value)<2: raise ContentError("Ответ слишком короткий.")
    return {"index":index,"id":rows[index]["id"],"text":value,"state":"local_draft"}

@sensitive_variables()
def fetch(account,token,action,nm,*,answered=False,offset=0):
    kind=KINDS.get(action)
    check_token(account,token,kind)
    if not id_ok(nm) or not Product.objects.filter(account=account,active=True,nm_id=nm).exists():
        raise ContentError("Товар не относится к выбранному магазину.")
    scope=api_usage.scope_for(account)
    if api_usage.current_scope()!=scope:
        raise ContentError("Нет контекста магазина.")
    if type(offset) is not int or not 0<=offset<=MAX_OFFSET or offset%TAKE or type(answered) is not bool:
        raise ContentError("Недопустимая страница.")
    if action=="card":
        if offset or answered: raise ContentError("Недопустимый фильтр карточки.")
        try:
            client=WBClient(token)
            client._api_scope=scope
            page,following=client.get_product_card_page(nm_id=nm)
            return {"nm_id":nm,"fetched_at":timezone.now().isoformat(),"card":normalize_card(page,nm)}
        except (WBApiError,ValueError,TypeError):
            raise ContentError("WB не подтвердил карточку, лимит или бюджет.") from None
    path=PATHS[action]
    params={"isAnswered":"true" if answered else "false","nmId":nm,"take":TAKE,"skip":offset,"order":"dateDesc"}
    reservation=None;attempted=False;status=None;headers=None
    try:
        secret=wb_service_secret.header_for(HOST,token,scope=scope)
        if not secret.get("X-Client-Secret"): raise ContentError("Подписанный доступ WB не подтверждён.")
        reservation=wb_rate_gate.reserve("base",HOST,"GET",path,scope,signed=True)
        if reservation is None: raise ContentError("Лимит не подтверждён.")
        req=Request(HOST+path+"?"+urlencode(params),method="GET",headers={"Authorization":token,**secret})
        with api_usage.attempt("wb","GET",HOST,path,scope=scope,signed=True,params=params) as receipt:
            attempted=True
            try:
                with urlopen(req,timeout=20) as response:
                    status=response.status;headers=response.headers
                    receipt.response(status,headers=headers)
                    payload=response.read(MAX_BYTES+1)
            except HTTPError as exc:
                status,headers=exc.code,exc.headers
                raise
            if status!=200 or len(payload)>MAX_BYTES: raise ContentError("Ответ WB неполный.")
            raw=json.loads(payload)
            receipt.decoded(raw,business_error=not isinstance(raw,dict) or raw.get("error") is not False)
            rows=normalize_messages(raw,action,nm,answered)
            return {"nm_id":nm,"fetched_at":timezone.now().isoformat(),"rows":rows,"answered":answered,
                    "offset":offset,"has_next":len(rows)==TAKE and offset<MAX_OFFSET}
    except (wb_service_secret.SecretUnavailable,wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,
            api_budget.BudgetDenied,api_usage.UsageUnavailable,URLError,OSError,ValueError,TypeError):
        raise ContentError("WB не подтвердил доступ, бюджет, лимит или ответ.") from None
    finally:
        if reservation is not None:
            if attempted: wb_rate_gate.observe(reservation,status,headers)
            else: wb_rate_gate.cancel_unsent(reservation)
