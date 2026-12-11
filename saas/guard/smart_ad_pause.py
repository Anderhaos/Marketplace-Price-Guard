"""Confirmed pause only: shared Smart proposal, single-send receipt, readback."""
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4,UUID
from urllib.request import Request
from urllib.parse import urlencode
from urllib.error import HTTPError,URLError
from django.conf import settings
from django.db import transaction,IntegrityError
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing import api_usage,api_budget,wb_rate_gate,wb_service_secret
from . import agent_actions as agent,smart_ads as ads
from .models import SmartActionProposal,SmartAdPauseReceipt as Receipt,SmartAdvertisingSnapshot as Snapshot
from .crypto import decrypt_token
from .wb import get_token_permissions,urlopen

ACTION="wb_ad_pause"
PATH="/adv/v0/pause"
PREVIEW=timedelta(minutes=10)
FRESH=timedelta(minutes=5)
WAIT=timedelta(seconds=75)
VERIFY_WAIT=timedelta(minutes=2)
ACTIVE=("prepared","ready","sending","submitted","unknown")
UNRESOLVED=("sending","submitted","unknown")


def enabled(account):
    try:
        _policy(account)
        return True
    except (ads.AdsError,agent.ActionUnavailable):
        return False


def _policy(account):
    if (not settings.NOSALE_SMART_ADS_PAUSE_READY or settings.SAAS_WB_READ_ONLY
            or not ads.entitled(account.user)):
        raise ads.AdsError("Управление рекламой пока отключено.")
    return agent._owner_policy(account.user_id),agent._consent(account)


def _snapshot(account):
    snap=Snapshot.objects.select_for_update().filter(account=account,identity=account.external_store_identity).first()
    if not snap or not snap.consented_at or not snap.encrypted_token:
        raise ads.AdsError("Подключите рекламный токен магазина.")
    return snap


def _token(account,snap,*,write=False):
    token=ads.check_token(account,decrypt_token(snap.encrypted_token))
    if write and get_token_permissions(token)["access"]!="Чтение и запись":
        raise ads.AdsError("Для паузы нужен токен с правом записи.")
    return token


def _terms(row):
    # The pause journal needs campaign identity, state and SKU membership,
    # not campaign name, historical metrics or private bids.
    return {"id":row["id"],"status":row["status"],"payment":row["payment"],
            "currency":row["currency"],"nm_ids":sorted(x["nm_id"] for x in row["products"])}


def _same_terms(snap,terms):
    return any(_terms(row)==terms for row in snap.campaigns if row.get("id")==terms.get("id"))


def _digest(account):
    return sha256(account.token_ciphertext.encode()).hexdigest()


def _get(account,pid):
    receipt=Receipt.objects.select_for_update().filter(proposal_id=pid,
        proposal__account=account,proposal__action=ACTION,identity=account.external_store_identity).first()
    if not receipt: raise ads.AdsError("Предложение не найдено.")
    return receipt,SmartActionProposal.objects.select_for_update().get(pk=receipt.proposal_id)


def _eligible(account,snap,p,receipt,now):
    policy,consent=_policy(account)
    if (p.cancelled_at or p.approved_at or p.expires_at<=now
            or p.consent_revision!=consent.revision or p.policy_revision!=policy.updated_at
            or p.arguments!={"campaign":receipt.campaign,"snapshot_revision":str(snap.revision),
                              "credential_digest":_digest(account)}
            or not isinstance(p.rows,list) or len(p.rows)!=1 or not isinstance(p.rows[0],dict)
            or p.rows[0].get("id")!=receipt.campaign or p.rows[0].get("status")!=9
            or not _same_terms(snap,p.rows[0])):
        raise ads.AdsError("Предложение устарело; подготовьте новое.")
    return _token(account,snap,write=True)


def prepare(*,user_id,store_id,campaign,request_id):
    if not ads.id_ok(campaign) or not isinstance(request_id,UUID) or request_id.version!=4:
        raise ads.AdsError("Некорректная кампания или запрос.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        policy,consent=_policy(account)
        snap=_snapshot(account)
        _token(account,snap,write=True)
        now=timezone.now()
        old=SmartActionProposal.objects.filter(account=account,request_id=request_id).first()
        if old:
            if old.action!=ACTION or old.arguments.get("campaign")!=campaign:
                raise ads.AdsError("Запрос уже использован.")
            return old.pk
        Receipt.objects.filter(identity=snap.identity,state__in=("prepared","ready"),
            proposal__expires_at__lte=now).update(state="expired")
        Receipt.objects.filter(identity=snap.identity,campaign=campaign,state__in=("prepared","ready"),
            proposal__isnull=True).update(state="expired")
        if Receipt.objects.filter(identity=snap.identity,campaign=campaign,state__in=ACTIVE).exists():
            raise ads.AdsError("Сначала завершите существующее предложение или проверку.")
        if Receipt.objects.filter(proposal__account=account,identity=snap.identity,state__in=ACTIVE).count()>=10:
            raise ads.AdsError("Завершите незакрытые операции (не более 10 одновременно).")
        row=next((x for x in snap.campaigns if x["id"]==campaign),None)
        if (not row or row.get("status")!=9 or not snap.fetched_at
                or not timedelta(0)<=now-snap.fetched_at<=timedelta(days=1)):
            raise ads.AdsError("Нужна актуальная активная кампания.")
        p=SmartActionProposal.objects.create(pk=uuid4(),account=account,request_id=request_id,action=ACTION,
            arguments={"campaign":campaign,"snapshot_revision":str(snap.revision),"credential_digest":_digest(account)},
            rows=[_terms(row)],consent_revision=consent.revision,policy_revision=policy.updated_at,
            observed_at=snap.fetched_at,expires_at=now+PREVIEW)
        try:
            with transaction.atomic():
                Receipt.objects.create(proposal=p,identity=snap.identity,campaign=campaign)
        except IntegrityError:
            raise ads.AdsError("Кампания уже имеет незавершённую операцию.") from None
        return p.pk


def preflight(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        receipt,p=_get(account,pid)
        if receipt.state!="prepared": raise ads.AdsError("Проверка уже выполнена или недоступна.")
        snap=_snapshot(account)
        token=_eligible(account,snap,p,receipt,timezone.now())
        campaign=receipt.campaign
    with api_usage.use_scope(api_usage.scope_for(account)):
        row=ads.fetch(account,token,"detail",campaign=campaign)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        receipt,p=_get(account,pid)
        snap=_snapshot(account)
        now=timezone.now()
        _eligible(account,snap,p,receipt,now)
        if receipt.state!="prepared": raise ads.AdsError("Предложение изменилось.")
        if _terms(row)!=p.rows[0]:
            receipt.state="stale";receipt.message="Состав или статус изменились. Обновите список."
        else:
            receipt.state="ready";receipt.checked_at=now
        receipt.save(update_fields=["state","message","checked_at"])
    return receipt.state


@sensitive_variables()
def _send(account,token,campaign,*,operation):
    """Only after durable single-send admission; never retries."""
    scope=api_usage.scope_for(account)
    if api_usage.current_scope()!=scope or not ads.id_ok(campaign): return "not_sent"
    reservation=None; attempted=False; status=None; headers=None
    try:
        # Re-read the committed receipt and current consent immediately before
        # rate admission. Revoke/rotation after this admission cannot undo an
        # already-started network request.
        with transaction.atomic():
            account=agent._account(account.user_id,account.pk,locked=True)
            receipt,p=_get(account,operation)
            policy,consent=_policy(account)
            snap=_snapshot(account)
            now=timezone.now()
            if (receipt.state!="sending" or receipt.campaign!=campaign or not p.approved_at
                    or p.cancelled_at or p.expires_at<=now or not receipt.checked_at
                    or not WAIT<=now-receipt.checked_at<=FRESH
                    or p.consent_revision!=consent.revision or p.policy_revision!=policy.updated_at
                    or p.arguments!={"campaign":campaign,"snapshot_revision":str(snap.revision),
                                      "credential_digest":_digest(account)}
                    or not isinstance(p.rows,list) or len(p.rows)!=1 or not isinstance(p.rows[0],dict)
                    or not _same_terms(snap,p.rows[0])
                    or _token(account,snap,write=True)!=token):
                return "not_sent"
        secret=wb_service_secret.header_for(ads.HOST,token,scope=scope)
        if not secret.get("X-Client-Secret"): return "not_sent"
        reservation=wb_rate_gate.reserve("base",ads.HOST,"GET",PATH,scope,signed=True)
        if reservation is None: return "not_sent"
        params={"id":campaign}
        req=Request(ads.HOST+PATH+"?"+urlencode(params),method="GET",
            headers={"Authorization":token,**secret})
        with api_usage.attempt("wb","GET",ads.HOST,PATH,scope=scope,
                               request_id=operation,signed=True,params=params) as capture:
            attempted=True
            try:
                with urlopen(req,timeout=20) as response:
                    status=response.status;headers=response.headers
                    capture.response(status,headers=headers)
                    body=response.read(4097)
                    if status==200 and not body.strip():
                        capture.decoded({})
                        return "submitted"
                    capture.decoded({},business_error=True)
                    return "unknown"
            except HTTPError as exc:
                status,headers=exc.code,exc.headers
                capture.response(status,headers=headers)
                capture.outcome="http_error"
                return "rejected" if status in (400,401,403,429) else "unknown"
    except (ads.AdsError,agent.ActionUnavailable,wb_service_secret.SecretUnavailable,
            wb_rate_gate.RateDeferred,wb_rate_gate.RateGateUnavailable,api_budget.BudgetDenied,
            api_usage.UsageUnavailable,URLError,OSError,ValueError,TypeError):
        return "unknown" if attempted else "not_sent"
    finally:
        if reservation is not None:
            if attempted: wb_rate_gate.observe(reservation,status,headers)
            else: wb_rate_gate.cancel_unsent(reservation)


def confirm(*,user_id,store_id,pid,confirmed):
    if confirmed is not True: raise ads.AdsError("Подтвердите паузу отдельно.")
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        receipt,p=_get(account,pid)
        if receipt.state in UNRESOLVED or receipt.state=="confirmed": return receipt.state
        snap=_snapshot(account)
        now=timezone.now()
        token=_eligible(account,snap,p,receipt,now)
        if receipt.state!="ready" or not receipt.checked_at or not WAIT<=now-receipt.checked_at<=FRESH:
            raise ads.AdsError("Нужна свежая проверка и разрешённый интервал WB.")
        # Commit before the provider call. Crash/ambiguity never permits resend.
        p.approved_at=now;p.save(update_fields=["approved_at"])
        receipt.state="sending";receipt.sent_at=now
        receipt.save(update_fields=["state","sent_at"])
        campaign=receipt.campaign
    try:
        with api_usage.use_scope(api_usage.scope_for(account)):
            state=_send(account,token,campaign,operation=p.pk)
    except wb_rate_gate.RateGateUnavailable:
        state="unknown"
    Receipt.objects.filter(pk=receipt.pk,state="sending").update(state=state)
    return state


def verify(*,user_id,store_id,pid):
    # Reconciliation independent of action permission/AI consent.
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        if not ads.entitled(account.user): raise ads.AdsError("Необходим Smart.")
        receipt,p=_get(account,pid)
        now=timezone.now()
        if receipt.state not in UNRESOLVED or not receipt.sent_at or now-receipt.sent_at<VERIFY_WAIT:
            raise ads.AdsError("Проверка пока недоступна.")
        snap=_snapshot(account)
        token=_token(account,snap)
        campaign=receipt.campaign
    scope=api_usage.scope_for(account)
    with api_usage.use_scope(scope),api_usage.reconciliation_work(scope,(ads.HOST,"GET",ads.CAT)):
        row=ads.fetch(account,token,"detail",campaign=campaign)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        receipt,p=_get(account,pid)
        current=_snapshot(account)
        if current.revision!=snap.revision or not ads.entitled(account.user):
            raise ads.AdsError("Доступ изменился; ответ не сохранён.")
        if receipt.state not in UNRESOLVED: return receipt.state
        receipt.verified_at=timezone.now()
        receipt.state="confirmed" if row.get("status")==11 else "unknown"
        receipt.message="" if receipt.state=="confirmed" else "Пауза не подтверждена; повторной отправки не будет."
        receipt.save(update_fields=["state","verified_at","message"])
        current.campaigns=[row if x["id"]==campaign else x for x in current.campaigns]
        current.save(update_fields=["campaigns"])
        return receipt.state


def cancel(*,user_id,store_id,pid):
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        receipt,p=_get(account,pid)
        if p.approved_at or receipt.state not in ("prepared","ready","stale","expired"):
            raise ads.AdsError("Отправленную операцию нельзя отменить.")
        p.cancelled_at=timezone.now();p.save(update_fields=["cancelled_at"])
        receipt.state="cancelled";receipt.save(update_fields=["state"])
