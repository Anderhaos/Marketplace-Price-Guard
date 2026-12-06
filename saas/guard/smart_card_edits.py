"""Single existing WB card title/description edit; preserve every supported field.

No bulk changes, no invented seller facts, no generic WB write, no automatic retry.
WB does not expose a conditional update version: even a last-moment reread
cannot remove the provider-side race with an external editor.
"""
import json,math
from datetime import timedelta
from uuid import UUID,uuid4
from urllib.request import Request
from urllib.error import HTTPError,URLError
from django.conf import settings
from django.db import transaction,IntegrityError
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing import api_usage,api_budget,wb_rate_gate,wb_service_secret
from . import agent_actions as agent,smart_content as c
from .smart_replies import digest,_snapshot,_owned
from .crypto import decrypt_token,encrypt_token
from .models import SmartActionProposal,SmartCardEditReceipt as Receipt,SmartContentSnapshot as Snapshot
from .store_identity import wb_identity
from .wb import WBClient,WBApiError,get_token_permissions,get_token_expiry,urlopen

ACTION="wb_card_text_edit"
HOST="https://content-api.wildberries.ru"
UPDATE="/content/v2/cards/update"
ERRORS="/content/v2/cards/error/list"
SCHEMA="/content/v2/object/charcs/"
FIELDS=("title","description")
WAIT=timedelta(seconds=10)
FRESH=timedelta(minutes=5)
PREVIEW=timedelta(minutes=10)
UNRESOLVED=("sending","submitted","unknown")
ACTIVE=("prepared","ready",*UNRESOLVED)
LABELS={"prepared":"Требуется проверка карточки","ready":"Проверено, требуется подтверждение",
    "sending":"Отправка начата","submitted":"Принято API, требуется проверка",
    "unknown":"Результат не подтверждён, повтор запрещён","confirmed":"Карточка сверена с WB",
    "rejected":"Запрос отклонён","stale":"Исходные данные изменились",
    "expired":"Истёк срок","cancelled":"Отменено","not_sent":"Не отправлено"}
# Explicit projection from documented list response to update request.
BASE_FIELDS={"nmID","vendorCode","kizMarked","brand","title","gtin","description",
             "dimensions","documents","characteristics","sizes"}
READ_FIELDS={"imtID","nmUUID","subjectID","subjectName","needKiz","photos","video","tags",
             "createdAt","updatedAt","wholesale"}
DOC_FIELDS={"id","type","number","productNumber","tradeName","applicant","startDate","endDate","isEndless"}
DOC_READ={"verdict","createdAt"}
SIZE_FIELDS={"chrtID","techSize","wbSize","skus"}
DIM_FIELDS={"length","width","height","weightBrutto"}

def require(ok,message="WB не подтвердил полный безопасный состав карточки."):
    if not ok: raise c.ContentError(message)

def _number(v):
    return type(v) in (int,float) and 0<=v<=10**12 and math.isfinite(v)

def _string(v,limit=5000,required=False):
    return c.text(v,limit,required=required)

def _policy(account):
    require(settings.NOSALE_SMART_CARD_EDIT_READY and c.entitled(account.user)
        and settings.SAAS_WB_NETWORK_ENABLED and not settings.SAAS_WB_READ_ONLY,
        "Изменение карточек отключено.")
    return agent._owner_policy(account.user_id),agent._consent(account)

def enabled(account):
    try: _policy(account);return True
    except (c.ContentError,agent.ActionUnavailable): return False

@sensitive_variables()
def check_writer(account,token):
    rights=get_token_permissions(token) if isinstance(token,str) and 32<=len(token)<=4096 and not any(x.isspace() for x in token) else None
    expiry=get_token_expiry(token) if rights else None
    require(rights and rights["token_type"]=="base" and set(rights["categories"])=={"Контент"}
            and rights["access"]=="Чтение и запись" and expiry and expiry>timezone.now(),
            "Нужен отдельный действующий базовый токен «Контент» с правом записи.")
    try:
        require(account.marketplace=="wb" and account.initial_sync_completed_at and account.external_store_identity
                and wb_identity(token)==account.external_store_identity and token!=decrypt_token(account.token_ciphertext),
                "Токен должен принадлежать этому магазину.")
    except (ValueError,TypeError):
        raise c.ContentError("Токен должен принадлежать этому магазину.") from None
    return token

@sensitive_variables()
def connect(*,user_id,store_id,token,consent):
    require(consent is True,"Подтвердите отдельное согласие на изменение карточек.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);_policy(account)
        _snapshot(account,"content")
        token=check_writer(account,token)
        from .receipt_lifecycle import discard_unsent
        discard_unsent(account,ACTION,Receipt)
        Snapshot.objects.filter(account=account,kind="content_write").delete()
        Snapshot.objects.create(account=account,kind="content_write",identity=account.external_store_identity,
            encrypted_token=encrypt_token(token),consented_at=timezone.now())

def normalize_schema(raw,subject):
    rows=raw.get("data") if isinstance(raw,dict) and raw.get("error") is False else None
    require(isinstance(rows,list) and 0<len(rows)<=1000,"Схема предмета не подтверждена.")
    result={}
    for row in rows:
        require(isinstance(row,dict) and c.id_ok(row.get("charcID")) and row["charcID"] not in result
                and row.get("subjectID")==subject and type(row.get("required")) is bool
                and type(row.get("existNamedField")) is bool and type(row.get("charcType")) is int
                and type(row.get("maxCount")) is int and row["maxCount"]>=0,
                "Схема характеристик неоднозначна.")
        require(isinstance(row.get("unitName"),str) and len(row["unitName"])<=100
                and type(row.get("isVariable")) is bool,"Единицы или вариативность не подтверждены.")
        result[row["charcID"]]={k:row[k] for k in ("required","existNamedField","charcType","maxCount","unitName","isVariable")}
    return result

def project(card,schema=None):
    """Reject ambiguous/missing data; never silently drop an unsupported write field."""
    require(isinstance(card,dict) and set(card)<=BASE_FIELDS|READ_FIELDS and
            {"nmID","vendorCode","kizMarked","brand","title","description","dimensions","characteristics","sizes",
             "subjectID","updatedAt","needKiz"}<=set(card))
    require(c.id_ok(card["nmID"]) and c.id_ok(card["subjectID"]) and c.stamp(card["updatedAt"])
            and type(card["kizMarked"]) is bool and type(card["needKiz"]) is bool)
    require(not card["needKiz"] or card["kizMarked"],"Маркировка не подтверждена; NoSale не будет её менять.")
    wholesale=card.get("wholesale")
    require(wholesale is None or (isinstance(wholesale,dict) and wholesale.get("enabled") is False),
            "Оптовая карточка требует отдельной проверки.")
    result={"nmID":card["nmID"],"vendorCode":_string(card["vendorCode"],255,True),
        "kizMarked":card["kizMarked"],"brand":_string(card["brand"],500),
        "title":_string(card["title"],60,True),"description":_string(card["description"],5000)}
    if "gtin" in card:
        result["gtin"]=_string(card["gtin"],64)
    dim=card["dimensions"]
    require(isinstance(dim,dict) and DIM_FIELDS<=set(dim)<=DIM_FIELDS|{"isValid"} and
            all(_number(dim[k]) for k in DIM_FIELDS))
    result["dimensions"]={k:dim[k] for k in DIM_FIELDS}
    sizes=card["sizes"];require(isinstance(sizes,list) and 0<len(sizes)<=300)
    out=[];seen=set();barcodes=set()
    for size in sizes:
        require(isinstance(size,dict) and {"chrtID","skus"}<=set(size)<=SIZE_FIELDS and
                c.id_ok(size["chrtID"]) and size["chrtID"] not in seen)
        seen.add(size["chrtID"])
        skus=size["skus"]
        require(isinstance(skus,list) and 0<len(skus)<=100 and all(isinstance(s,str) and 0<len(s)<=128 for s in skus)
                and len(set(skus))==len(skus) and not barcodes.intersection(skus))
        barcodes.update(skus)
        row={"chrtID":size["chrtID"],"skus":sorted(_string(s,128,True) for s in skus)}
        for name in ("techSize","wbSize"):
            if name in size: row[name]=_string(size[name],100)
        out.append(row)
    result["sizes"]=sorted(out,key=lambda x:x["chrtID"])
    chars=card["characteristics"];require(isinstance(chars,list) and len(chars)<=300)
    out=[];seen=set()
    for row in chars:
        require(isinstance(row,dict) and {"id","value"}<=set(row)<={"id","name","value"} and
                c.id_ok(row["id"]) and row["id"] not in seen)
        key=row["id"];seen.add(key);value=row["value"]
        is_strings=isinstance(value,list) and 0<len(value)<=100 and all(isinstance(v,str) and 0<len(v)<=2000 for v in value)
        is_numeric=type(value) in (int,float) and -10**12<=value<=10**12 and math.isfinite(value)
        require(is_strings or is_numeric,"Тип характеристики не поддержан.")
        if is_strings:
            for val in value: _string(val,2000,True)
        if schema is not None:
            rule=schema.get(key)
            require(rule and not rule["existNamedField"] and
                ((rule["charcType"]==1 and is_strings and (rule["maxCount"]==0 or len(value)<=rule["maxCount"]))
                 or (rule["charcType"]==4 and is_numeric)),
                "Старая или неподдерживаемая характеристика; обновление заблокировано.")
        out.append({"id":key,"value":value})
    if schema is not None:
        # Named required characteristics cannot be inferred by a similar name.
        require(all(not rule["required"] or (not rule["existNamedField"] and key in seen)
                    for key,rule in schema.items()),"Не подтверждены обязательные характеристики.")
    result["characteristics"]=sorted(out,key=lambda x:x["id"])
    if "documents" in card:
        docs=card["documents"]
        require(isinstance(docs,dict) and {"items","excludeDocuments"}<=set(docs)<={"items","excludeDocuments","overallVerdict"}
                and type(docs["excludeDocuments"]) is bool and isinstance(docs["items"],list) and len(docs["items"])<=100)
        out=[];seen=set()
        for row in docs["items"]:
            require(isinstance(row,dict) and {"id","type","number"}<=set(row)<=DOC_FIELDS|DOC_READ)
            key=_string(row["id"],64,True)
            require(key not in seen and c.id_ok(row["type"]))
            seen.add(key);doc={"id":key,"type":row["type"],"number":_string(row["number"],500,True)}
            for name in DOC_FIELDS-{"id","type","number","isEndless"}:
                if name in row: doc[name]=_string(row[name],1000)
            if "isEndless" in row:
                require(type(row["isEndless"]) is bool)
                doc["isEndless"]=row["isEndless"]
            out.append(doc)
        result["documents"]={"items":sorted(out,key=lambda x:x["id"]),"excludeDocuments":docs["excludeDocuments"]}
    require(len(json.dumps(result,ensure_ascii=False,allow_nan=False).encode())<=256*1024)
    return result

def protected(card):
    return digest({k:card[k] for k in ("photos","video","tags","wholesale","nmUUID") if k in card})

def build_plan(card,schema,draft):
    before=project(card,schema)
    field=draft["field"]
    require(field in FIELDS and card["nmID"]==draft["nm"] and card["subjectID"]==draft["subject"]
        and card["updatedAt"]==draft["version"] and before[field]==draft["before"],"Карточка изменилась.")
    after=_string(draft["after"],60 if field=="title" else 1000,True)
    require(after!=before[field],"Нет изменений.")
    return {"before":before,"after":{**before,field:after},"schema":digest(schema),
            "version":card["updatedAt"],"subject":card["subjectID"],
            "group":card.get("imtID"),"need_kiz":card["needKiz"],"protected":protected(card)}

@sensitive_variables()
def _draft(account,snap):
    report=c.unpack(snap).get("card",{})
    require(not snap.last_error and not snap.locked_until and c.fresh(report),"Обновите карточку.")
    card=report.get("card",{});draft=report.get("draft",{});field=draft.get("field")
    require(field in FIELDS,"Запись доступна только для названия и описания.")
    nm=report.get("nm_id");_owned(account,nm)
    require(card.get("nm_id")==nm and c.id_ok(card.get("subject")) and c.stamp(card.get("updated_at"))
        and card.get(field)==draft.get("before") and draft.get("source_version")==card.get("updated_at"),"Черновик устарел.")
    return {"nm":nm,"subject":card["subject"],"version":card["updated_at"],"field":field,
        "before":_string(draft["before"],5000),"after":_string(draft.get("after"),60 if field=="title" else 1000,True),
        "facts":_string(draft.get("facts"),2000,True)}

def _args(account,snap,writer):
    return {"snapshot_revision":str(snap.revision),"writer_revision":str(writer.revision),
            "credential_digest":digest(account.token_ciphertext)}

@sensitive_variables()
def _payload(p):
    try: data=json.loads(decrypt_token(p.preview_token))
    except (ValueError,TypeError): raise c.ContentError("Предложение недоступно.") from None
    require(isinstance(data,dict) and set(data)=={"nm","subject","version","field","before","after","facts"}
        and c.id_ok(data["nm"]) and c.id_ok(data["subject"]) and c.stamp(data["version"]) and data["field"] in FIELDS
        and p.rows==[{"digest":digest(data)}],"Предложение изменилось.")
    _string(data["after"],60 if data["field"]=="title" else 1000,True)
    return data

def _get(account,pid):
    receipt=Receipt.objects.select_for_update().filter(proposal_id=pid,proposal__account=account,
        proposal__action=ACTION,identity=account.external_store_identity).first()
    require(receipt,"Предложение не найдено.")
    return receipt,SmartActionProposal.objects.select_for_update().get(pk=pid)

@sensitive_variables()
def _eligible(account,p,receipt,approved=False):
    policy,consent=_policy(account);snap=_snapshot(account,"content");writer=_snapshot(account,"content_write")
    data=_payload(p)
    require(not p.cancelled_at and bool(p.approved_at)==approved and p.expires_at>timezone.now()
        and p.consent_revision==consent.revision and p.policy_revision==policy.updated_at
        and p.arguments==_args(account,snap,writer) and receipt.nm_id==data["nm"] and _draft(account,snap)==data,
        "Предложение устарело; подготовьте новое.")
    return data,c.check_token(account,decrypt_token(snap.encrypted_token),"content"),check_writer(account,decrypt_token(writer.encrypted_token))

@sensitive_variables()
def prepare(*,user_id,store_id,revision,request_id):
    require(isinstance(request_id,UUID) and request_id.version==4,"Некорректный запрос.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);policy,consent=_policy(account)
        snap=_snapshot(account,"content");writer=_snapshot(account,"content_write")
        c.check_token(account,decrypt_token(snap.encrypted_token),"content")
        check_writer(account,decrypt_token(writer.encrypted_token))
        require(str(snap.revision)==revision,"Черновик изменился.")
        data=_draft(account,snap);args=_args(account,snap,writer);now=timezone.now()
        old=SmartActionProposal.objects.filter(account=account,request_id=request_id).first()
        if old:
            require(old.action==ACTION and old.arguments==args and old.rows==[{"digest":digest(data)}],"Запрос уже использован.")
            return old.pk
        Receipt.objects.filter(identity=snap.identity,state__in=("prepared","ready"),proposal__expires_at__lte=now).update(state="expired",encrypted_plan="")
        Receipt.objects.filter(identity=snap.identity,state__in=("prepared","ready"),proposal__isnull=True).update(state="expired",encrypted_plan="")
        require(not Receipt.objects.filter(identity=snap.identity,nm_id=data["nm"],state__in=ACTIVE).exists(),
                "Для карточки уже есть незавершённая операция.")
        require(Receipt.objects.filter(identity=snap.identity,state__in=ACTIVE).count()<10,"Не более 10 незавершённых операций.")
        p=SmartActionProposal.objects.create(pk=uuid4(),account=account,request_id=request_id,action=ACTION,
            arguments=args,rows=[{"digest":digest(data)}],preview_token=encrypt_token(json.dumps(data,ensure_ascii=False)),
            consent_revision=consent.revision,policy_revision=policy.updated_at,
            observed_at=c.stamp(c.unpack(snap)["card"]["fetched_at"]),expires_at=now+PREVIEW)
        try:
            with transaction.atomic(): Receipt.objects.create(proposal=p,identity=snap.identity,nm_id=data["nm"])
        except IntegrityError: raise c.ContentError("Карточка уже имеет операцию.") from None
        return p.pk

@sensitive_variables()
def _read_card(account,token,nm):
    _owned(account,nm)
    require(api_usage.current_scope()==api_usage.scope_for(account),"Нет контекста магазина.")
    c.check_token(account,token,"content")
    try:
        client=WBClient(token);client._api_scope=api_usage.scope_for(account)
        page,_=client.get_product_card_page(nm_id=nm)
        matches=[row for row in page if row.get("nmID")==nm]
        require(len(matches)==1,"Точная карточка не найдена.")
        return matches[0]
    except (WBApiError,ValueError,TypeError): raise c.ContentError("WB не подтвердил карточку.") from None

@sensitive_variables()
def _http(account,token,kind,*,subject=None,plan=None,operation=None):
    scope=api_usage.scope_for(account);require(api_usage.current_scope()==scope,"Нет контекста магазина.")
    write=kind=="update"
    if kind=="schema":
        require(c.id_ok(subject));method,path,body="GET",SCHEMA+str(subject),None
    elif kind=="errors":
        method,path,body="POST",ERRORS,{"cursor":{"limit":100},"order":{"ascending":False}}
    elif write:
        if not (settings.NOSALE_SMART_CARD_EDIT_READY and not settings.SAAS_WB_READ_ONLY
                and operation and isinstance(plan,dict)
                and Receipt.objects.filter(proposal_id=operation,proposal__account=account,
                    proposal__action=ACTION,proposal__approved_at__isnull=False,
                    identity=account.external_store_identity,nm_id=plan["after"]["nmID"],
                    plan_digest=digest(plan),state="sending").exists()): return "not_sent"
        method,path,body="POST",UPDATE,[plan["after"]]
    else: raise c.ContentError("Недопустимый метод.")
    reservation=None;attempted=False;status=None;headers=None
    try:
        secret=wb_service_secret.header_for(HOST,token,scope=scope)
        require(secret.get("X-Client-Secret"),"Подписанный доступ WB не подтверждён.")
        reservation=wb_rate_gate.reserve("base",HOST,method,path,scope,signed=True)
        require(reservation is not None,"Лимит не подтверждён.")
        req=Request(HOST+path,method=method,data=json.dumps(body).encode() if body is not None else None,
                    headers={"Authorization":token,"Content-Type":"application/json",**secret})
        with api_usage.attempt("wb",method,HOST,path,body,scope=scope,signed=True,request_id=operation) as cap:
            attempted=True
            try:
                with urlopen(req,timeout=20) as response:
                    status=response.status;headers=response.headers
                    cap.response(status,headers=headers)
                    payload=response.read(c.MAX_BYTES+1)
            except HTTPError as exc:
                status,headers=exc.code,exc.headers
                raise
            require(status==200 and len(payload)<=c.MAX_BYTES,"Ответ WB не подтверждён.")
            raw=json.loads(payload)
            ok=isinstance(raw,dict) and raw.get("error") is False
            cap.decoded(raw,business_error=not ok)
            if write:
                return "submitted" if ok and raw.get("data") is None and raw.get("errorText")=="" and not raw.get("additionalErrors") else "unknown"
            require(ok,"WB не подтвердил ответ.")
            return raw
    except HTTPError as exc:
        if write: return "rejected" if exc.code in (400,401,402,403,413,429) else "unknown"
        raise c.ContentError("WB не подтвердил чтение.") from None
    except (c.ContentError,wb_service_secret.SecretUnavailable,wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,
            api_budget.BudgetDenied,api_usage.UsageUnavailable,URLError,OSError,ValueError,TypeError):
        if write: return "unknown" if attempted else "not_sent"
        raise c.ContentError("Не удалось подтвердить схему, подпись, бюджет или лимит WB.") from None
    finally:
        if reservation is not None:
            try:
                if attempted: wb_rate_gate.observe(reservation,status,headers)
                else: wb_rate_gate.cancel_unsent(reservation)
            except wb_rate_gate.RateGateUnavailable:
                if write: raise
                raise c.ContentError("Не удалось сохранить лимит WB.") from None

@sensitive_variables()
def _observe(account,token,data):
    with api_usage.use_scope(api_usage.scope_for(account)):
        card=_read_card(account,token,data["nm"])
        require(card.get("subjectID")==data["subject"],"Предмет карточки изменился.")
        schema=normalize_schema(_http(account,token,"schema",subject=data["subject"]),data["subject"])
        return build_plan(card,schema,data)

@sensitive_variables()
def _plan(receipt):
    try: result=json.loads(decrypt_token(receipt.encrypted_plan))
    except (ValueError,TypeError): raise c.ContentError("Проверка недоступна.") from None
    require(isinstance(result,dict) and digest(result)==receipt.plan_digest,"План изменился.")
    return result

@sensitive_variables()
def preflight(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        require(receipt.state=="prepared","Проверка недоступна.")
        data,reader,_=_eligible(account,p,receipt)
    plan=_observe(account,reader,data)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        current,_,_=_eligible(account,p,receipt)
        require(receipt.state=="prepared" and current==data,"Предложение изменилось.")
        receipt.state="ready";receipt.checked_at=timezone.now()
        receipt.encrypted_plan=encrypt_token(json.dumps(plan,ensure_ascii=False));receipt.plan_digest=digest(plan)
        receipt.save(update_fields=["state","checked_at","encrypted_plan","plan_digest"])
    return "ready"

@sensitive_variables()
def confirm(*,user_id,store_id,pid,confirmed):
    require(confirmed is True,"Подтвердите изменение отдельно.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if receipt.state in (*UNRESOLVED,"confirmed","rejected","not_sent"): return receipt.state
        data,reader,_=_eligible(account,p,receipt)
        require(receipt.state=="ready" and receipt.checked_at and WAIT<=timezone.now()-receipt.checked_at<=FRESH,
                "Нужна свежая проверка и разрешённый интервал WB.")
        plan=_plan(receipt)
    # A second full read and schema check immediately before committing admission.
    current=_observe(account,reader,data)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if receipt.state in (*UNRESOLVED,"confirmed","rejected","not_sent"): return receipt.state
        current_data,_,token=_eligible(account,p,receipt)
        require(receipt.state=="ready" and receipt.checked_at and WAIT<=timezone.now()-receipt.checked_at<=FRESH
                and current_data==data and _plan(receipt)==plan,"Предложение изменилось.")
        if current!=plan:
            receipt.state="stale";receipt.encrypted_plan=""
            receipt.save(update_fields=["state","encrypted_plan"]);return "stale"
        p.approved_at=timezone.now();p.save(update_fields=["approved_at"])
        receipt.state="sending";receipt.sent_at=p.approved_at
        receipt.save(update_fields=["state","sent_at"])
    try:
        # Recheck committed authorization after admission, before HTTP.
        with transaction.atomic():
            account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
            _,_,checked_token=_eligible(account,p,receipt,approved=True)
            require(receipt.state=="sending" and checked_token==token and _plan(receipt)==plan)
        with api_usage.use_scope(api_usage.scope_for(account)):
            state=_http(account,token,"update",plan=plan,operation=pid)
    except (c.ContentError,agent.ActionUnavailable): state="not_sent"
    except wb_rate_gate.RateGateUnavailable: state="unknown"
    Receipt.objects.filter(pk=receipt.pk,state="sending").update(state=state)
    return state

def related_error_count(raw,vendor,sent_at):
    """Positive evidence only; never infer complete error history from one page."""
    data=raw.get("data") if isinstance(raw,dict) and raw.get("error") is False else None
    rows=data.get("items") if isinstance(data,dict) else None
    require(isinstance(rows,list) and len(rows)<=100,"Список ошибок не подтверждён.")
    found=0
    for row in rows:
        require(isinstance(row,dict) and c.stamp(row.get("updatedAt")) and isinstance(row.get("vendorCodes"),list)
                and isinstance(row.get("errors"),dict),"Список ошибок неоднозначен.")
        if c.stamp(row["updatedAt"])>=sent_at and vendor in row["vendorCodes"]:
            errors=row["errors"].get(vendor)
            require(isinstance(errors,list) and all(isinstance(e,str) for e in errors),"Список ошибок неоднозначен.")
            found+=len(errors)
    return min(found,10000)

@sensitive_variables()
def verify(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        require(c.entitled(account.user) and receipt.state in UNRESOLVED and receipt.sent_at
                and timezone.now()-receipt.sent_at>=WAIT,"Проверка пока недоступна.")
        snap=_snapshot(account,"content");revision=snap.revision;data=_payload(p);plan=_plan(receipt)
        reader=c.check_token(account,decrypt_token(snap.encrypted_token),"content")
        sent=receipt.sent_at
    scope=api_usage.scope_for(account)
    with api_usage.use_scope(scope),api_usage.reconciliation_work(scope,
            (HOST,"POST","/content/v2/get/cards/list"),(HOST,"POST",ERRORS)):
        card=_read_card(account,reader,data["nm"])
        try:
            same=(card.get("subjectID")==plan["subject"] and card.get("imtID")==plan["group"]
                  and card.get("needKiz")==plan["need_kiz"] and protected(card)==plan["protected"]
                  and project(card)==plan["after"] and c.stamp(card["updatedAt"])>c.stamp(plan["version"]))
        except (c.ContentError,ValueError,TypeError):
            same=False
        errors=0
        if not same:
            errors=related_error_count(_http(account,reader,"errors"),plan["before"]["vendorCode"],sent)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        snap=_snapshot(account,"content")
        require(c.entitled(account.user) and snap.revision==revision and _payload(p)==data and _plan(receipt)==plan,
                "Доступ изменился.")
        _owned(account,data["nm"])
        if receipt.state not in UNRESOLVED: return receipt.state
        receipt.state="confirmed" if same else "unknown";receipt.verified_at=timezone.now();receipt.error_count=errors
        receipt.save(update_fields=["state","verified_at","error_count"])
        reports=c.unpack(snap);reports.pop("card",None)
        snap.encrypted_reports=c.pack(reports);snap.revision=uuid4()
        snap.save(update_fields=["encrypted_reports","revision"])
        return receipt.state

def cancel(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        require(not p.approved_at and receipt.state in ("prepared","ready","stale","expired"),"Отправленную операцию нельзя отменить.")
        p.cancelled_at=timezone.now();p.save(update_fields=["cancelled_at"])
        receipt.state="cancelled";receipt.encrypted_plan=""
        receipt.save(update_fields=["state","encrypted_plan"])

@sensitive_variables()
def operations(account):
    if not c.entitled(account.user) or not account.external_store_identity: return []
    out=[]
    from .receipt_lifecycle import prioritized_receipts
    receipts=Receipt.objects.filter(proposal__account=account,proposal__action=ACTION,identity=account.external_store_identity).select_related("proposal")
    for receipt in prioritized_receipts(receipts,ACTIVE):
        try:
            data=_payload(receipt.proposal);_owned(account,data["nm"])
        except c.ContentError: continue
        state=receipt.state
        if state in ("prepared","ready") and receipt.proposal.expires_at<=timezone.now(): state="expired"
        out.append({"id":receipt.proposal_id,"nm":data["nm"],"field":"Название" if data["field"]=="title" else "Описание",
            "before":data["before"],"after":data["after"],"state":state,"label":LABELS.get(state,"Неизвестно"),
            "errors":receipt.error_count,"preflight":state=="prepared","confirm":state=="ready",
            "cancel":state in ("prepared","ready","stale","expired"),"verify":state in UNRESOLVED})
    return out
