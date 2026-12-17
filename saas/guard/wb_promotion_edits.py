"""Ordinary active WB promotions: consent to exact provider terms.

Reuse WBManualPriceEdit, Upload, account lease, metering and write journal.
Only uploadNow=true on an active regular campaign. No API for general
withdrawal or deferred action cancellation is claimed. A changed price,
discount, or plan is a new transaction, never implicit consent.
"""
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from billing.access import guard_is_permitted,has_plan_capability
from billing.api_usage import scope_for
from billing.marketplace_limits import lock_customer
from billing import wb_rate_gate,wb_write_journal
from .models import Product,PromotionSnapshot,GuardAccount,WBManualPriceEdit,Upload,GuardEvent
from .wb import WBApiError,WBLocalRateDeferred,WBBudgetDeferred,WBWriteUncertain,get_token_type
from .crypto import decrypt_token
from .promotion_sync import _stamp,_strict_rows,policy_assessment
from .wb_price_floor import money,uniform_base,target_meets_floor
from .manual_price_edits import (EditError,can_edit,active_edit,credential_digest,
    _positive_integer,_signed_preview,_assert_current,_check_local,_set,payload_rows,
    publish_upload,_details,OBSERVATION_AGE)

PAGE=1000
MAX_OFFSET=10000


def profile_available(account,token=None):
    if not can_edit(account,token=token) or not has_plan_capability(account.user_id,"promotion_audit"):
        return False
    try:
        token=token if token is not None else decrypt_token(account.token_ciphertext)
    except (ValueError,TypeError):
        return False
    # Fresh terms must be re-read and submitted within the observation
    # lifetime. The unsigned base calendar permits only one call per hour.
    return get_token_type(token)=="service" or (
        wb_rate_gate.signed_profile_ready(token,scope_for(account)) and
        wb_rate_gate.signed_profile_ready(token,scope_for(account),group="calendar"))


def _campaign(account,promotion_id):
    snapshot=PromotionSnapshot.objects.filter(account=account).first()
    row=next((x for x in (snapshot.promotions if snapshot else []) if isinstance(x,dict)
              and x.get("id")==promotion_id and x.get("type")=="regular"),None)
    now=timezone.now()
    start=_stamp(row.get("starts_at")) if row else None
    end=_stamp(row.get("ends_at")) if row else None
    if not start or not end or not start<=now<end:
        raise EditError("Вступление доступно только в действующую обычную акцию WB.")
    return snapshot,row


def assert_promotion_access(account,rows,*,token=None):
    if not profile_available(account,token):
        raise EditError("Для вступления нужен доступный расширенный режим API WB.")
    snapshot,campaign=_campaign(account,rows[0]["promotionID"])
    if any(r["promotion_start"]!=campaign["starts_at"] or r["promotion_end"]!=campaign["ends_at"] for r in rows):
        raise EditError("Сроки акции изменились. Подтвердите заново.")
    return snapshot


def check_promotion_rule(product,row):
    plan=money(row.get("promotion_plan"))
    if (product.currency!="RUB" or plan is None or plan<=0 or
            uniform_base(product.wb_price_facts)!=product.price or
            _positive_integer(product.price)!=row["before_price"] or
            product.current_discount!=row["before_discount"] or
            row["target_discount"]>product.allowed_discount or
            (product.price_floor_rub is not None and plan<product.price_floor_rub) or
            not target_meets_floor(product.price,row["target_discount"],product.price_floor_rub)):
        raise EditError(f"WB {product.nm_id}: цена, скидка, размер или правило изменились. Проверьте условия заново.")


def prepare_promotion_preview(account,promotion_id,ids):
    if not profile_available(account) or active_edit(account) or wb_write_journal.has_hold(scope_for(account)):
        raise EditError("Вступление в акцию WB сейчас недоступно.")
    if type(promotion_id) is not int or not 0<promotion_id<2**63 or not isinstance(ids,list) or not 1<=len(ids)<=1000 or any(
            type(nm) is not int or not 0<nm<2**63 for nm in ids) or len(set(ids))!=len(ids):
        raise EditError("Выберите от 1 до 1000 товаров одной акции.")
    snapshot,campaign=_campaign(account,promotion_id)
    checked=_stamp(campaign.get("candidates_checked_at"))
    if not checked or timezone.now()-checked>timedelta(days=1):
        raise EditError("Сначала обновите список доступных товаров акции.")
    cohort=campaign.get("candidates") or {}
    evidence={row["nm_id"]:row for row in cohort.get("matched",[]) if isinstance(row,dict) and type(row.get("nm_id")) is int}
    products={p.nm_id:p for p in Product.objects.filter(account=account,active=True,nm_id__in=ids).select_related("account")}
    if not set(ids)<=set(evidence) or set(ids)!=set(products):
        raise EditError("Некоторые выбранные товары недоступны для акции.")
    rows=[]
    for nm in ids:
        product,ev=products[nm],evidence[nm]
        old=money(ev.get("current"))
        planned=money(ev.get("planned"))
        if (old is None or old<=0 or planned is None or planned<=0 or
                ev.get("wb_discount")!=product.current_discount or old!=product.discounted_price or
                policy_assessment(product,ev)!="within"):
            raise EditError(f"WB {nm}: условия не подтверждены или нарушают ваши ограничения.")
        base=_positive_integer(product.price)
        row={"nmID":nm,"promotionID":promotion_id,"edit_kind":"promotion",
            "before_price":base,"target_price":base,"before_discount":product.current_discount,
            "target_discount":ev["plan_discount"],"limit":product.allowed_discount,"floor":product.price_floor_rub,
            "promotion_current":str(old),"promotion_plan":str(planned),"promotion_name":str(campaign.get("name") or "Акция WB")[:160],
            "promotion_start":campaign["starts_at"],"promotion_end":campaign["ends_at"]}
        check_promotion_rule(product,row)
        rows.append(row)
    return _signed_preview(account,rows,products)


def _page(client,job,*,participating):
    progress=job.verification or {}
    offset=progress.get("offset",0)
    if type(offset) is not int or not 0<=offset<MAX_OFFSET:
        raise EditError("Список акции слишком большой для подтверждения. Обновите товары.")
    started=_stamp(progress.get("started")) or timezone.now()
    found={int(nm):value for nm,value in progress.get("found",{}).items()}
    targets={row["nmID"]:row for row in job.rows}
    page=_strict_rows(client.get_promotion_participants(job.rows[0]["promotionID"],limit=PAGE,
        in_action=participating,offset=offset),"nomenclatures",PAGE)
    seen=set()
    for entry in page:
        nm=entry.get("id")
        if type(nm) is not int or not 0<nm<2**63 or nm in seen or entry.get("inAction") is not participating:
            raise EditError("WB вернул неоднозначный список товаров акции.")
        seen.add(nm)
        if nm not in targets:
            continue
        if nm in found:
            raise EditError("Состав акции изменился во время проверки.")
        row=targets[nm]
        old,plan=money(entry.get("price")),money(entry.get("planPrice"))
        discount,plan_discount=entry.get("discount"),entry.get("planDiscount")
        valid=entry.get("currencyCode")=="RUB" and old is not None and old>0 and type(discount) is int and 0<=discount<=99
        if not participating:
            if (not valid or old!=money(row["promotion_current"]) or discount!=row["before_discount"] or
                    plan!=money(row["promotion_plan"]) or type(plan_discount) is not int or plan_discount!=row["target_discount"]):
                raise EditError(f"WB {nm}: условия акции изменились. Проверьте и подтвердите новые условия.")
        found[nm]={"nm_id":nm,"matched":bool(valid and old==money(row["promotion_plan"]) and
            discount==row["target_discount"]),"price":str(old) if valid else None,
            "discount":discount if valid else None,"participating":participating}
    done=len(found)==len(targets) or len(page)<PAGE
    if not done and offset+PAGE>=MAX_OFFSET:
        raise EditError("Полный список акции не подтверждён. Повторной отправки не будет.")
    return done,{"offset":offset+PAGE,"started":started.isoformat(),"found":{str(nm):v for nm,v in found.items()}},started


def _calendar_wait(account):
    snap=PromotionSnapshot.objects.filter(account=account).first()
    now=timezone.now()
    if snap and snap.locked_until and snap.locked_until>now:
        raise WBLocalRateDeferred(max(1,min(60,int((snap.locked_until-now).total_seconds()))))
    # Preserve old read scheduler's admission window during cutover.
    if snap and snap.next_refresh_at and snap.next_refresh_at>now:
        raise WBLocalRateDeferred(max(1,int((snap.next_refresh_at-now).total_seconds())+1))


def _finish(current,locked,upload,progress):
    found=progress.get("found",{})
    results=[found.get(str(row["nmID"]),{"nm_id":row["nmID"],"matched":False,"price":None,
        "discount":None,"participating":None}) for row in locked.rows]
    count=sum(result["matched"] for result in results)
    members=sum(result["participating"] is True for result in results)
    if upload.status=="success" and count==len(results):
        state="confirmed"
        message=f"WB подтвердил участие и условия: {count} товаров."
    else:
        state="partial" if members else "unknown"
        message=f"Участие подтверждено у {members} из {len(results)}; цена и скидка совпали у {count}. Остальные не подтверждены."
    _set(locked,state,message,verification=None,results=results)
    GuardEvent.objects.create(account=current,kind="confirmed" if state=="confirmed" else "upload_error",message=message,
        details={"manual":True,"upload_id":locked.upload_id,"changes":_details(locked)})
    PromotionSnapshot.objects.filter(account=current).update(refresh_requested=True)
    # Product price records are refreshed by the ordinary price monitor,
    # never from promotion terms or an optimistic enrollment result.


def _lock_phase(account,job):
    """Fence a phase against replacement of its lease or persisted operation.

    Caller holds an atomic transaction. Do not retain row locks over WB I/O.
    A late response cannot publish a newer worker's page, terminal result,
    or send intent, even when both workers originally saw the same state.
    """
    current=GuardAccount.objects.select_for_update().filter(
        pk=account.pk,user_id=account.user_id,marketplace="wb").first()
    if (current is None or current.lock_until!=account.lock_until or
            (current.lock_until is not None and current.lock_until<=timezone.now())):
        return None,None
    locked=WBManualPriceEdit.objects.select_for_update().filter(pk=job.pk,account=current).first()
    if (locked is None or locked.state!=job.state or locked.updated_at!=job.updated_at
            or locked.verification!=job.verification or locked.send_id!=job.send_id
            or locked.upload_id!=job.upload_id):
        return None,None
    return current,locked


@transaction.atomic
def _end_phase(account,job,state,message,*,refresh=False):
    current,locked=_lock_phase(account,job)
    if locked is None:
        return "manual_edit_pending"
    _set(locked,state,message,verification=None)
    if refresh:
        PromotionSnapshot.objects.filter(account=current).update(refresh_requested=True)
    return "manual_edit_done"


def process_promotion(account,client,job,token):
    if job.state=="submitted":
        if timezone.now()>job.expires_at+timedelta(days=1):
            return _end_phase(account,job,"unknown",
                "Сверка участия WB не завершена. Проверьте акцию в WB.",refresh=True)
        if credential_digest(account)!=job.credential_digest:
            return _end_phase(account,job,"unknown","Ключ изменён; участие необходимо проверить в WB.")
        upload=Upload.objects.filter(account=account,upload_id=job.upload_id).first()
        if not upload or upload.status=="unknown":
            return _end_phase(account,job,"unknown",
                "Результат загрузки акции неизвестен. Повторной отправки не будет.")
        if upload.status=="pending":
            return "manual_edit_pending"
        _calendar_wait(account)
        try:
            done,progress,_=_page(client,job,participating=True)
        except EditError as error:
            return _end_phase(account,job,"unknown",str(error),refresh=True)
        with transaction.atomic():
            current,locked=_lock_phase(account,job)
            if locked is None:
                return "manual_edit_pending"
            if credential_digest(current)!=job.credential_digest or not guard_is_permitted(current):
                _set(locked,"unknown","Доступ изменился во время проверки.",verification=None)
                return "manual_edit_done"
            # The upload may have changed while we read membership. Never
            # publish success from an obsolete provider upload observation.
            upload=Upload.objects.select_for_update().filter(account=current,upload_id=locked.upload_id).first()
            if not upload or upload.status=="unknown":
                _set(locked,"unknown","Результат загрузки акции неизвестен. Повторной отправки не будет.",verification=None)
                return "manual_edit_done"
            if upload.status=="pending":
                return "manual_edit_pending"
            if done:
                _finish(current,locked,upload,progress)
            else:
                _set(locked,"submitted","Проверяем фактическое участие по страницам.",verification=progress)
        return "manual_edit_done" if done else "manual_edit_pending"
    try:
        _assert_current(account,job,token=token)
        assert_promotion_access(account,job.rows,token=token)
    except EditError as error:
        return _end_phase(account,job,"failed",str(error))
    if job.state=="queued":
        _calendar_wait(account)
        try:
            done,progress,started=_page(client,job,participating=False)
        except EditError as error:
            return _end_phase(account,job,"failed",str(error),refresh=True)
        with transaction.atomic():
            current,locked=_lock_phase(account,job)
            if locked is None:
                return "manual_edit_pending"
            try:
                _assert_current(current,locked,token=token)
                assert_promotion_access(current,locked.rows,token=token)
                if done and len(progress["found"])!=len(locked.rows):
                    raise EditError("Некоторые товары больше не доступны для акции. Обновите список.")
                if timezone.now()-started>=OBSERVATION_AGE:
                    raise EditError("Проверка условий устарела. Подтвердите заново.")
            except EditError as error:
                _set(locked,"failed",str(error),verification=None)
                return "manual_edit_done"
            if done:
                _set(locked,"ready","Условия акции подтверждены. Ожидается отправка.",observed_at=started,verification=None)
            else:
                _set(locked,"queued","Проверяем условия акции по страницам.",verification=progress)
        return "manual_edit_pending"
    _calendar_wait(account)
    with transaction.atomic():
        lock_customer(account.user_id)
        current,locked=_lock_phase(account,job)
        if locked is None:
            return "manual_edit_pending"
        try:
            _assert_current(current,locked,token=token)
            assert_promotion_access(current,locked.rows,token=token)
            if locked.observed_at is None or timezone.now()-locked.observed_at>=OBSERVATION_AGE:
                raise EditError("Условия акции устарели. Подтвердите заново.")
        except EditError as error:
            _set(locked,"failed",str(error),verification=None)
            return "manual_edit_done"
        send_id=uuid4()
        _set(locked,"sending","Отправляем товары в акцию WB.",send_id=send_id)
    try:
        upload_id=client.submit_price_changes(payload_rows(locked.rows),request_id=send_id)
        publish_upload(account,locked,upload_id)
    except WBWriteUncertain:
        raise
    except (WBLocalRateDeferred,WBBudgetDeferred) as error:
        WBManualPriceEdit.objects.filter(pk=job.pk,state="sending",send_id=send_id).update(
            state="queued",send_id=None,observed_at=None,verification=None,
            message="Ожидается разрешённое окно API. Условия проверим заново.",updated_at=timezone.now())
        raise
    except WBApiError as error:
        if error.status==429:
            WBManualPriceEdit.objects.filter(pk=job.pk,state="sending",send_id=send_id).update(
                state="queued",send_id=None,observed_at=None,verification=None,message="WB ограничил частоту запросов.",updated_at=timezone.now())
            raise
        if error.status in wb_write_journal.DEFINITE_REJECTIONS:
            WBManualPriceEdit.objects.filter(pk=job.pk,state="sending",send_id=send_id).update(
                state="failed",message=f"WB отклонил вступление (HTTP {error.status}).",updated_at=timezone.now())
            return "manual_edit_done"
        raise
    return "manual_edit_pending"
