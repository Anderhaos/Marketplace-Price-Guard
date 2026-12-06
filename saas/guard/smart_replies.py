"""Explicit first reply only; shared Smart consent, immutable single-send receipt and readback."""
import json,re
from datetime import timedelta
from hashlib import sha256
from uuid import UUID,uuid4
from urllib.request import Request
from urllib.parse import urlencode
from urllib.error import HTTPError,URLError
from django.conf import settings
from django.db import transaction,IntegrityError
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing import api_usage,api_budget,wb_rate_gate,wb_service_secret
from . import agent_actions as agent,smart_content as c
from .crypto import decrypt_token,encrypt_token
from .models import Product,SmartActionProposal,SmartContentSnapshot as Snapshot,SmartReplyReceipt as Receipt
from .store_identity import wb_identity
from .wb import get_token_permissions,get_token_expiry,urlopen

ACTION="wb_customer_reply"
DETAIL={"questions":"/api/v1/question","feedbacks":"/api/v1/feedback"}
WRITE={"questions":("PATCH","/api/v1/questions"),"feedbacks":("POST","/api/v1/feedbacks/answer")}
WAIT=timedelta(seconds=5)
FRESH=timedelta(minutes=5)
PREVIEW=timedelta(minutes=10)
UNRESOLVED=("sending","submitted","unknown","moderation")
BLOCKING=("prepared","ready",*UNRESOLVED,"confirmed","rejected")
LABELS={"prepared":"Ожидает проверки WB","ready":"Проверено, требуется подтверждение",
    "sending":"Отправка начата","submitted":"Принято API, требуется проверка",
    "unknown":"Результат не подтверждён, повтор запрещён","moderation":"На модерации",
    "confirmed":"WB подтвердил ответ и статус","rejected":"Отклонено, повтор запрещён",
    "stale":"Обращение изменилось","expired":"Истёк срок","cancelled":"Отменено","not_sent":"Не отправлено"}

def digest(value):
    return sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()

def _policy(account):
    if (not settings.NOSALE_SMART_REPLY_READY or settings.SAAS_WB_READ_ONLY or not c.entitled(account.user)
            or not settings.SAAS_WB_NETWORK_ENABLED):
        raise c.ContentError("Отправка ответов отключена.")
    return agent._owner_policy(account.user_id),agent._consent(account)

def enabled(account):
    try:
        _policy(account)
        return True
    except (c.ContentError,agent.ActionUnavailable):
        return False

@sensitive_variables()
def check_writer(account,token):
    rights=get_token_permissions(token) if isinstance(token,str) and 32<=len(token)<=4096 and not any(x.isspace() for x in token) else None
    expiry=get_token_expiry(token) if rights else None
    if (not rights or rights["token_type"]!="base" or set(rights["categories"])!={"Вопросы и отзывы"}
            or rights["access"]!="Чтение и запись" or not expiry or expiry<=timezone.now()):
        raise c.ContentError("Нужен отдельный действующий базовый токен «Вопросы и отзывы» с правом записи.")
    try:
        if (account.marketplace!="wb" or not account.initial_sync_completed_at or not account.external_store_identity
                or wb_identity(token)!=account.external_store_identity or token==decrypt_token(account.token_ciphertext)):
            raise ValueError()
    except (ValueError,TypeError):
        raise c.ContentError("Токен должен принадлежать этому магазину.") from None
    return token

def _snapshot(account,kind):
    snap=Snapshot.objects.select_for_update().filter(account=account,kind=kind,identity=account.external_store_identity).first()
    if not snap or not snap.consented_at or not snap.encrypted_token:
        raise c.ContentError("Подключите соответствующий доступ WB.")
    return snap

@sensitive_variables()
def connect(*,user_id,store_id,token,consent):
    if consent is not True: raise c.ContentError("Подтвердите отдельное согласие на запись.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        _policy(account)
        _snapshot(account,"feedback")
        token=check_writer(account,token)
        from .receipt_lifecycle import discard_unsent
        discard_unsent(account,ACTION,Receipt)
        Snapshot.objects.filter(account=account,kind="feedback_write").delete()
        Snapshot.objects.create(account=account,kind="feedback_write",identity=account.external_store_identity,
            encrypted_token=encrypt_token(token),consented_at=timezone.now())

def _owned(account,nm):
    if not c.id_ok(nm) or not Product.objects.filter(account=account,active=True,nm_id=nm).exists():
        raise c.ContentError("Товар не относится к текущему магазину.")

def _target(row,kind,nm):
    # Only the single seller-facing message's stable normalized facts.
    return digest([kind,nm,row["id"],row["created"],row["text"],row["pros"],row["cons"],
                   row["rating"],row["state"],row["answer_state"],row["answer"],row["draftable"]])

def _replyable(row,kind):
    created=c.stamp(row.get("created"))
    if (not created or not timedelta(0)<=timezone.now()-created<=timedelta(days=30)
            or not row.get("draftable") or "[скрыто]" in (row["text"],row["pros"],row["cons"])
            or not any(row[x].strip() for x in ("text","pros","cons"))):
        return False
    return row["state"]==("suppliersPortalSynch" if kind=="questions" else "wbRu")

def _value(value,kind):
    value=c.text(value,1000 if kind=="questions" else 5000,required=True)
    if len(value)<2: raise c.ContentError("Ответ слишком короткий.")
    return value

@sensitive_variables()
def _draft(account,snap,kind):
    if kind not in DETAIL or snap.last_error or snap.locked_until:
        raise c.ContentError("Обновите список обращений.")
    report=c.unpack(snap).get(kind,{})
    if not c.fresh(report) or report.get("answered"):
        raise c.ContentError("Обновите список неотвеченных обращений.")
    draft=report.get("draft",{})
    index=draft.get("index")
    nm=report.get("nm_id");_owned(account,nm)
    rows=report.get("rows",[])
    if type(index) is not int or not 0<=index<len(rows):
        raise c.ContentError("Сохраните черновик ответа.")
    row=rows[index]
    if draft.get("id")!=row["id"] or not _replyable(row,kind):
        raise c.ContentError("Статус или срок обращения не позволяют отправить ответ.")
    return {"kind":kind,"nm":nm,"id":row["id"],"text":_value(draft.get("text"),kind),
            "before":_target(row,kind,nm)}

@sensitive_variables()
def _payload(p):
    try: data=json.loads(decrypt_token(p.preview_token))
    except (ValueError,TypeError): raise c.ContentError("Предложение недоступно.") from None
    if (not isinstance(data,dict) or set(data)!={"kind","nm","id","text","before"} or data["kind"] not in DETAIL
            or not c.id_ok(data["nm"]) or not isinstance(data["id"],str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",data["id"])
            or not isinstance(data["before"],str) or not re.fullmatch(r"[a-f0-9]{64}",data["before"])):
        raise c.ContentError("Некорректное предложение.")
    _value(data["text"],data["kind"])
    if p.rows!=[{"digest":digest(data)}]: raise c.ContentError("Предложение изменилось.")
    return data

def _get(account,pid):
    receipt=Receipt.objects.select_for_update().filter(proposal_id=pid,proposal__account=account,
        proposal__action=ACTION,identity=account.external_store_identity).first()
    if not receipt: raise c.ContentError("Предложение не найдено.")
    return receipt,SmartActionProposal.objects.select_for_update().get(pk=pid)

def _arguments(account,snap,writer):
    return {"snapshot_revision":str(snap.revision),"writer_revision":str(writer.revision),
            "credential_digest":digest(account.token_ciphertext)}

@sensitive_variables()
def _eligible(account,p,receipt,*,approved=False):
    policy,consent=_policy(account)
    snap=_snapshot(account,"feedback")
    writer=_snapshot(account,"feedback_write")
    now=timezone.now()
    data=_payload(p)
    if (p.cancelled_at or bool(p.approved_at)!=approved or p.expires_at<=now
            or p.consent_revision!=consent.revision or p.policy_revision!=policy.updated_at
            or p.arguments!=_arguments(account,snap,writer)
            or receipt.target_hash!=digest([data["kind"],data["id"]])
            or _draft(account,snap,data["kind"])!=data):
        raise c.ContentError("Предложение устарело; подготовьте новое.")
    read_token=c.check_token(account,decrypt_token(snap.encrypted_token),"feedback")
    write_token=check_writer(account,decrypt_token(writer.encrypted_token))
    return data,read_token,write_token

@sensitive_variables()
def prepare(*,user_id,store_id,kind,revision,request_id):
    if kind not in DETAIL or not isinstance(request_id,UUID) or request_id.version!=4:
        raise c.ContentError("Некорректное предложение.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        policy,consent=_policy(account)
        snap=_snapshot(account,"feedback");writer=_snapshot(account,"feedback_write")
        c.check_token(account,decrypt_token(snap.encrypted_token),"feedback")
        check_writer(account,decrypt_token(writer.encrypted_token))
        if str(snap.revision)!=revision: raise c.ContentError("Черновик изменился.")
        data=_draft(account,snap,kind);target=digest([kind,data["id"]]);now=timezone.now()
        args=_arguments(account,snap,writer)
        old=SmartActionProposal.objects.filter(account=account,request_id=request_id).first()
        if old:
            if old.action!=ACTION or old.arguments!=args or old.rows!=[{"digest":digest(data)}]:
                raise c.ContentError("Запрос уже использован.")
            return old.pk
        Receipt.objects.filter(identity=snap.identity,state__in=("prepared","ready"),proposal__expires_at__lte=now).update(state="expired")
        Receipt.objects.filter(identity=snap.identity,state__in=("prepared","ready"),proposal__isnull=True).update(state="expired")
        if Receipt.objects.filter(identity=snap.identity,target_hash=target,state__in=BLOCKING).exists():
            raise c.ContentError("Для обращения уже есть операция; повтор запрещён.")
        if Receipt.objects.filter(identity=snap.identity,state__in=("prepared","ready",*UNRESOLVED)).count()>=10:
            raise c.ContentError("Завершите незакрытые операции (не более 10 одновременно).")
        p=SmartActionProposal.objects.create(pk=uuid4(),account=account,request_id=request_id,action=ACTION,
            arguments=args,rows=[{"digest":digest(data)}],preview_token=encrypt_token(json.dumps(data,ensure_ascii=False)),
            consent_revision=consent.revision,policy_revision=policy.updated_at,
            observed_at=c.stamp(c.unpack(snap)[kind]["fetched_at"]),expires_at=now+PREVIEW)
        try:
            with transaction.atomic(): Receipt.objects.create(proposal=p,identity=snap.identity,target_hash=target)
        except IntegrityError: raise c.ContentError("Обращение уже имеет операцию.") from None
        return p.pk

@sensitive_variables()
def _http(account,token,data,*,operation=None):
    """Closed protocol. Operation is present only after committed single-send admission."""
    kind=data["kind"];scope=api_usage.scope_for(account);write=operation is not None
    if api_usage.current_scope()!=scope: raise c.ContentError("Нет контекста магазина.")
    if write and (not settings.NOSALE_SMART_REPLY_READY or settings.SAAS_WB_READ_ONLY
            or not Receipt.objects.filter(proposal_id=operation,proposal__account=account,
                proposal__action=ACTION,proposal__approved_at__isnull=False,
                identity=account.external_store_identity,target_hash=digest([kind,data["id"]]),state="sending",
                proposal__rows=[{"digest":digest(data)}]).exists()):
        return "not_sent"
    method,path=WRITE[kind] if write else ("GET",DETAIL[kind])
    params=None if write else {"id":data["id"]}
    body=({"id":data["id"],"answer":{"text":data["text"]},"state":"wbRu"} if kind=="questions"
          else {"id":data["id"],"text":data["text"]}) if write else None
    reservation=None;attempted=False;status=None;headers=None
    try:
        secret=wb_service_secret.header_for(c.HOST,token,scope=scope)
        if not secret.get("X-Client-Secret"): raise c.ContentError("Подписанный доступ WB не подтверждён.")
        reservation=wb_rate_gate.reserve("base",c.HOST,method,path,scope,signed=True)
        if reservation is None: raise c.ContentError("Лимит не подтверждён.")
        req=Request(c.HOST+path+("?"+urlencode(params) if params else ""),method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization":token,"Content-Type":"application/json",**secret})
        with api_usage.attempt("wb",method,c.HOST,path,body,scope=scope,signed=True,params=params,request_id=operation) as cap:
            attempted=True
            try:
                with urlopen(req,timeout=20) as response:
                    status=response.status;headers=response.headers
                    cap.response(status,headers=headers)
                    payload=response.read(c.MAX_BYTES+1)
            except HTTPError as exc:
                status,headers=exc.code,exc.headers
                raise
            if len(payload)>c.MAX_BYTES: raise c.ContentError("Ответ WB превышает предел.")
            if write and kind=="feedbacks" and status==204 and not payload.strip():
                cap.decoded({})
                return "submitted"
            if status!=200: raise c.ContentError("Ответ WB не подтверждён.")
            raw=json.loads(payload)
            ok=isinstance(raw,dict) and raw.get("error") is False
            cap.decoded(raw,business_error=not ok)
            if not ok: raise c.ContentError("WB не подтвердил операцию.")
            if write:
                return "submitted" if kind=="questions" and raw.get("data") is None else "unknown"
            row=raw.get("data")
            if not isinstance(row,dict) or row.get("id")!=data["id"] or "answer" not in row:
                raise c.ContentError("WB вернул другое обращение.")
            normalized=c.normalize_messages({"error":False,"data":{kind:[row]}},kind,data["nm"],False)[0]
            if kind=="questions" and row.get("isWarned") is not False:
                normalized["draftable"]=False
            return normalized
    except HTTPError as exc:
        if write: return "rejected" if exc.code in (400,401,402,403,404,422,429) else "unknown"
        raise c.ContentError("WB не подтвердил обращение или доступ.") from None
    except (c.ContentError,wb_service_secret.SecretUnavailable,wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,
            api_budget.BudgetDenied,api_usage.UsageUnavailable,URLError,OSError,ValueError,TypeError):
        if write: return "unknown" if attempted else "not_sent"
        raise c.ContentError("Не удалось подтвердить обращение, подпись, бюджет или лимит WB.") from None
    finally:
        if reservation is not None:
            try:
                if attempted: wb_rate_gate.observe(reservation,status,headers)
                else: wb_rate_gate.cancel_unsent(reservation)
            except wb_rate_gate.RateGateUnavailable:
                # The durable rate fence remains closed. Read callers receive
                # a safe error, write caller retains an uncertain send state.
                if write: raise
                raise c.ContentError("Не удалось сохранить лимит WB.") from None

@sensitive_variables()
def preflight(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if receipt.state!="prepared": raise c.ContentError("Проверка уже выполнена или недоступна.")
        data,read_token,_=_eligible(account,p,receipt)
    with api_usage.use_scope(api_usage.scope_for(account)):
        row=_http(account,read_token,data)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        current,_,_=_eligible(account,p,receipt)
        if receipt.state!="prepared" or current!=data: raise c.ContentError("Предложение изменилось.")
        receipt.state="ready" if _replyable(row,data["kind"]) and _target(row,data["kind"],data["nm"])==data["before"] else "stale"
        receipt.checked_at=timezone.now()
        receipt.save(update_fields=["state","checked_at"])
        return receipt.state

@sensitive_variables()
def _send(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if receipt.state!="sending" or not receipt.checked_at or not WAIT<=timezone.now()-receipt.checked_at<=FRESH:
            return "not_sent"
        data,_,token=_eligible(account,p,receipt,approved=True)
    with api_usage.use_scope(api_usage.scope_for(account)):
        return _http(account,token,data,operation=pid)

@sensitive_variables()
def confirm(*,user_id,store_id,pid,confirmed):
    if confirmed is not True: raise c.ContentError("Подтвердите отправку отдельно.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if receipt.state in (*UNRESOLVED,"confirmed","rejected","not_sent"): return receipt.state
        _eligible(account,p,receipt)
        now=timezone.now()
        if receipt.state!="ready" or not receipt.checked_at or not WAIT<=now-receipt.checked_at<=FRESH:
            raise c.ContentError("Нужна свежая проверка и разрешённый интервал WB.")
        p.approved_at=now;p.save(update_fields=["approved_at"])
        receipt.state="sending";receipt.sent_at=now;receipt.save(update_fields=["state","sent_at"])
    try: result=_send(user_id=user_id,store_id=store_id,pid=pid)
    except (c.ContentError,agent.ActionUnavailable): result="not_sent"
    except wb_rate_gate.RateGateUnavailable: result="unknown"
    Receipt.objects.filter(pk=receipt.pk,state="sending").update(state=result)
    return result

@sensitive_variables()
def verify(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if not c.entitled(account.user) or receipt.state not in UNRESOLVED or not receipt.sent_at or timezone.now()-receipt.sent_at<WAIT:
            raise c.ContentError("Проверка пока недоступна.")
        snap=_snapshot(account,"feedback");data=_payload(p);_owned(account,data["nm"])
        token=c.check_token(account,decrypt_token(snap.encrypted_token),"feedback")
        revision=snap.revision
    scope=api_usage.scope_for(account)
    with api_usage.use_scope(scope),api_usage.reconciliation_work(scope,(c.HOST,"GET",DETAIL[data["kind"]])):
        row=_http(account,token,data)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        snap=_snapshot(account,"feedback")
        if not c.entitled(account.user) or snap.revision!=revision or _payload(p)!=data:
            raise c.ContentError("Доступ изменился; ответ не сохранён.")
        _owned(account,data["nm"])
        if receipt.state not in UNRESOLVED: return receipt.state
        status=row["state"] if data["kind"]=="questions" else row["answer_state"]
        result="unknown"
        if row["answer"]==data["text"]:
            if status=="wbRu": result="confirmed"
            elif status=="reviewRequired": result="moderation"
            elif status=="rejected": result="rejected"
        receipt.state=result;receipt.verified_at=timezone.now()
        receipt.save(update_fields=["state","verified_at"])
        # Invalidate the old page/draft, never display it as still unanswered.
        reports=c.unpack(snap)
        reports.pop(data["kind"],None)
        snap.encrypted_reports=c.pack(reports);snap.revision=uuid4()
        snap.save(update_fields=["encrypted_reports","revision"])
        return result

def cancel(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True);receipt,p=_get(account,pid)
        if p.approved_at or receipt.state not in ("prepared","ready","stale","expired"):
            raise c.ContentError("Отправленную операцию нельзя отменить.")
        p.cancelled_at=timezone.now();p.save(update_fields=["cancelled_at"])
        receipt.state="cancelled";receipt.save(update_fields=["state"])

@sensitive_variables()
def operations(account):
    if not c.entitled(account.user) or not account.external_store_identity: return []
    out=[]
    from .receipt_lifecycle import prioritized_receipts
    receipts=Receipt.objects.filter(proposal__account=account,proposal__action=ACTION,identity=account.external_store_identity).select_related("proposal")
    for receipt in prioritized_receipts(receipts,("prepared","ready",*UNRESOLVED)):
        try:
            data=_payload(receipt.proposal)
            _owned(account,data["nm"])
        except c.ContentError: continue
        state=receipt.state
        if state in ("prepared","ready") and receipt.proposal.expires_at<=timezone.now(): state="expired"
        out.append({"id":receipt.proposal_id,"nm":data["nm"],"kind":c.LABELS[data["kind"]],"text":data["text"],
            "state":state,"label":LABELS.get(state,"Неизвестно"),"preflight":state=="prepared",
            "confirm":state=="ready","cancel":state in ("prepared","ready","stale","expired"),
            "verify":state in UNRESOLVED})
    return out
