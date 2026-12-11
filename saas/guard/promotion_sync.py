"""Progressive seller calendar in the existing guard worker.

One provider read per claim, one persisted seller calendar lease/cooldown,
no requests on GET or from the seller POST. The old bounded audit helpers
remain available to diagnostic callers, but are not the scheduler.
"""
from copy import deepcopy
from datetime import timedelta, timezone as dt_timezone
from django.conf import settings
from django.db import transaction
from django.db.models import Q,F
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from billing.access import guard_is_permitted, has_plan_capability
from billing.api_usage import scope_for, optional_work
from billing.marketplace_limits import min_interval
from billing.models import OwnerOperationsSettings
from billing.wb_rate_gate import signed_profile_ready
from .crypto import decrypt_token
from .models import GuardAccount, Product, PromotionSnapshot, WBManualPriceEdit, WB_MANUAL_EDIT_RUNNABLE
from .promotions import _promotion_details, _bounded_text, summarize_participation
from .wb import WBApiError, WBClient, WBLocalRateDeferred, WBBudgetDeferred, get_token_permissions,get_token_type,get_token_expiry
from .wb_price_floor import money

CALENDAR_PAGE=100
GOODS_PAGE=1000
MAX_CAMPAIGNS=1000
MAX_COHORT_ROWS=10000
MAX_MATCHED_ROWS=20000
MAX_SCAN_AGE=timedelta(days=7)
AUTO_INTERVAL=timedelta(hours=24)


def permitted(account):
    return bool(account.marketplace=="wb" and account.token_ciphertext and
        account.initial_sync_completed_at and guard_is_permitted(account) and
        has_plan_capability(account.user_id,"promotion_audit"))


def read_token(account):
    try:
        token=decrypt_token(account.token_ciphertext)
        permissions=get_token_permissions(token)
        expiry=get_token_expiry(token)
    except (ValueError,TypeError):
        raise ValueError("Проверьте подключение WB.") from None
    if not permissions or "Цены и скидки" not in permissions["categories"] or (
            expiry is not None and expiry<=timezone.now()):
        raise ValueError("Требуется действующий токен WB с категорией «Цены и скидки».")
    return token


def queue_promotion_refresh(account):
    """Coalesce requests; preserve the current traversal and provider cooldown."""
    if not permitted(account):
        raise ValueError("Подключите WB и активируйте доступ к акциям.")
    policy=OwnerOperationsSettings.runtime()
    if not policy or not policy.guard_checks_enabled:
        raise ValueError("Синхронизация WB приостановлена.")
    read_token(account)
    with transaction.atomic():
        current=GuardAccount.objects.select_for_update().get(pk=account.pk)
        if current.token_ciphertext!=account.token_ciphertext or not permitted(current):
            raise ValueError("Подключение WB изменилось.")
        row,_=PromotionSnapshot.objects.select_for_update().get_or_create(account=current)
        if not row.refresh_requested:
            row.refresh_requested=True
            row.save(update_fields=["refresh_requested"])
    return row


def _strict_rows(payload,key,limit):
    data=payload.get("data") if isinstance(payload,dict) and not payload.get("error") else None
    rows=data.get(key) if isinstance(data,dict) else None
    if not isinstance(rows,list) or len(rows)>limit or any(not isinstance(row,dict) for row in rows):
        raise WBApiError("Неполная или некорректная выборка акций WB.")
    return rows


def _calendar_row(row):
    promo_id=row.get("id")
    if type(promo_id) is not int or not 0<promo_id<2**63:
        raise WBApiError("WB вернул некорректный ID акции.")
    kind=row.get("type")
    return {"id":promo_id,"name":_bounded_text(row.get("name"),160) or "Акция WB",
        "type":kind if kind in ("auto","regular") else "unknown",
        "starts_at":_bounded_text(row.get("startDateTime"),32),
        "ends_at":_bounded_text(row.get("endDateTime"),32),
        "funding":"unknown","risk":"unknown",
        "explanation":"Финансирование и прибыль неизвестны.",
        "participation":None,"candidates":None,"seller_counts":None}


def _stamp(value):
    dt=parse_datetime(value) if isinstance(value,str) else None
    return dt if dt and timezone.is_aware(dt) else None


def _state(now):
    return {"phase":"calendar","started_at":now.isoformat(),"offset":0,"incomplete":False}


def _next_cohort(state,rows):
    """Persist the next ordinary campaign and mode; no extra provider calls."""
    index=state.get("index",0)
    while index<len(rows) and rows[index]["type"]!="regular":
        index+=1
    state.update(phase="goods",index=index,offset=0,in_action=True,seen=[])
    if index>=len(rows):
        state["phase"]="done"


def _risk(row):
    p=row.get("participation") or {}
    if p.get("matched_decreases"):
        row["risk"]="price_drop"
        row["explanation"]="У товаров продавца плановая цена ниже текущей."
    elif p.get("matched_count") and not p.get("possibly_incomplete") and not p.get("missing_prices"):
        row["risk"]="no_drop_observed"
        row["explanation"]="Снижения в проверенной выборке нет. Прибыль неизвестна."
    else:
        row["risk"]="unknown"


def advance_calendar(client,rows,state,products,*,now):
    """Exactly one provider read. Returns curated rows and persisted continuation."""
    rows=deepcopy(rows)
    state=deepcopy(state)
    phase=state["phase"]
    offset=state.get("offset",0)
    if phase=="calendar":
        started=_stamp(state["started_at"])
        start=(started-timedelta(days=1)).astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end=(started+timedelta(days=30)).astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        page=_strict_rows(client.get_promotions_calendar(start,end,limit=CALENDAR_PAGE,offset=offset),"promotions",CALENDAR_PAGE)
        incoming=[_calendar_row(item) for item in page]
        if offset==0:
            rows=[]
        ids=[item["id"] for item in incoming]
        if len(set(ids))!=len(ids) or set(ids).intersection(item["id"] for item in rows):
            raise WBApiError("Календарь WB изменился во время обхода.")
        rows+=incoming
        if len(page)==CALENDAR_PAGE and len(rows)<MAX_CAMPAIGNS:
            state["offset"]=offset+CALENDAR_PAGE
        elif rows:
            state["incomplete"]|=len(page)==CALENDAR_PAGE
            state.update(phase="details",offset=0)
        else:
            state["phase"]="done"
    elif phase=="details":
        batch=rows[offset:offset+100]
        details=_promotion_details(client,[item["id"] for item in batch])
        for item in batch:
            item["seller_counts"]=details.get(item["id"])
            item["details_checked_at"]=now.isoformat()
            if item["seller_counts"] is None or item["type"]=="unknown":
                state["incomplete"]=True
        if offset+len(batch)<len(rows):
            state["offset"]=offset+len(batch)
        else:
            state["index"]=0
            _next_cohort(state,rows)
    elif phase=="goods":
        item=rows[state["index"]]
        in_action=state["in_action"]
        key="participation" if in_action else "candidates"
        marker="participants_checked_at" if in_action else "candidates_checked_at"
        page=_strict_rows(client.get_promotion_participants(item["id"],limit=GOODS_PAGE,
            in_action=in_action,offset=offset),"nomenclatures",GOODS_PAGE)
        ids=[]
        for entry in page:
            nm=entry.get("id")
            if type(nm) is not int or not 0<nm<2**63 or entry.get("inAction") is not in_action:
                raise WBApiError("WB не подтвердил состав выбранной акции.")
            ids.append(nm)
            # Bound and sanitize currency/money before decimal formatting.
            for field in ("price","planPrice"):
                value=money(entry.get(field))
                entry[field]=str(value) if value is not None and value>0 else None
        if len(set(ids))!=len(ids) or set(ids).intersection(state.get("seen",[])):
            raise WBApiError("Состав акции WB изменился во время обхода.")
        page_summary=summarize_participation(page,products,in_action=in_action,limit=GOODS_PAGE)
        prior=item.get(key) if offset else None
        prior=prior or {}
        matched=prior.get("matched",[])+page_summary["matched"]
        previous_total=sum(len((row.get(mode) or {}).get("matched",[])) for row in rows for mode in ("participation","candidates"))-len(prior.get("matched",[]))
        truncated=previous_total+len(matched)>MAX_MATCHED_ROWS
        if truncated:
            matched=matched[:max(0,MAX_MATCHED_ROWS-previous_total)]
        partial=(prior.get("unmatched",False) or len(page_summary["matched"])!=len(page) or truncated)
        summary={k:prior.get(k,0)+page_summary[k] for k in ("inspected","price_decreases","no_price_decrease","missing_prices")}
        summary.update(matched=matched,matched_count=len(matched),
            matched_decreases=sum(bool(g["decrease"]) for g in matched),
            mode="participating" if in_action else "eligible",
            examples=(prior.get("examples",[])+page_summary["examples"])[:5],
            unmatched=partial,possibly_incomplete=partial or len(page)==GOODS_PAGE)
        item[key]=summary
        item[marker]=now.isoformat()
        if len(page)==GOODS_PAGE and summary["inspected"]<MAX_COHORT_ROWS and not truncated:
            state["seen"]=state.get("seen",[])+ids
            state["offset"]=offset+GOODS_PAGE
        else:
            state["incomplete"]|=summary["possibly_incomplete"]
            if in_action:
                _risk(item)
                state.update(in_action=False,offset=0,seen=[])
            else:
                state["index"]+=1
                _next_cohort(state,rows)
    else:
        raise WBApiError("Неизвестный этап синхронизации акций.")
    return rows,state


def refresh_one(account,*,at=None):
    """Lease + cooldown are durable before the HTTP call, including failures."""
    if not permitted(account):
        return False
    policy=OwnerOperationsSettings.runtime()
    if not policy or not policy.guard_checks_enabled:
        return False
    now=at or timezone.now()
    try:
        token=read_token(account)
    except ValueError:
        # Keep last observations, don't repeatedly select an invalid token.
        with transaction.atomic():
            current=GuardAccount.objects.select_for_update().get(pk=account.pk)
            if current.token_ciphertext!=account.token_ciphertext:
                return False
            row,_=PromotionSnapshot.objects.get_or_create(account=current)
            if not row.locked_until or row.locked_until<=now:
                row.last_error="Требуется действующий токен WB с правом «Цены и скидки»."
                row.next_refresh_at=now+AUTO_INTERVAL
                row.save(update_fields=["last_error","next_refresh_at"])
        return False
    fast=signed_profile_ready(token,scope_for(account),group="calendar")
    slow=get_token_type(token)=="base" and not fast
    # Tariff cadence limits full traversals, not their individual pages.
    # Otherwise a 24h minimum would take a week to load 7 campaign pages.
    cooldown=timedelta(minutes=65) if slow else timedelta(seconds=15)
    full_min=timedelta(minutes=min_interval(account,"min_promotion_minutes",0))
    lease=now+timedelta(minutes=15)
    with transaction.atomic():
        current=GuardAccount.objects.select_for_update().get(pk=account.pk)
        if current.token_ciphertext!=account.token_ciphertext or not permitted(current):
            return False
        # A confirmed trading task takes precedence over calendar reads.
        # The account lease and this row lock fence competing claims.
        if (current.lock_until and current.lock_until>now) or any(
                job.rows and job.rows[0].get("edit_kind")=="promotion"
                for job in WBManualPriceEdit.objects.filter(account=current,state__in=WB_MANUAL_EDIT_RUNNABLE).only("rows")):
            return False
        row,_=PromotionSnapshot.objects.select_for_update().get_or_create(account=current)
        if ((row.locked_until and row.locked_until>now) or
                (row.next_refresh_at and row.next_refresh_at>now) or
                (not row.refresh_requested and not row.scan_state and row.completed_at and now-row.completed_at<AUTO_INTERVAL)):
            return False
        state=row.scan_state
        if not state and row.completed_at and now-row.completed_at<full_min:
            return False
        started=_stamp(state.get("started_at")) if isinstance(state,dict) else None
        if not started or now-started>MAX_SCAN_AGE or state.get("phase") not in ("calendar","details","goods"):
            state=_state(now)
        row.scan_state=state
        row.refresh_requested=True
        row.locked_until=lease
        row.next_refresh_at=now+cooldown
        row.save(update_fields=["scan_state","refresh_requested","locked_until","next_refresh_at"])
    try:
        client=WBClient(token)
        client._api_scope=scope_for(account)
        products={p.nm_id:p for p in Product.objects.filter(account=account,active=True)}
        # Calendar auditing is a scheduled read, not a pending write receipt.
        # It may wait for optional headroom without reducing price protection.
        with optional_work():
            rows,new_state=advance_calendar(client,row.promotions,state,products,now=now)
    except WBLocalRateDeferred as exc:
        # No upstream call occurred. Release the calendar lease and retry
        # only when the local gate allows; it remains the authoritative fence.
        finished=timezone.now()
        PromotionSnapshot.objects.filter(pk=row.pk,locked_until=lease,account__token_ciphertext=account.token_ciphertext).update(
            locked_until=None,next_refresh_at=finished+timedelta(seconds=max(1,exc.retry_after or 1)+5),
            last_error="Ожидаем разрешённого локального интервала запросов WB.")
        return True
    except WBBudgetDeferred:
        PromotionSnapshot.objects.filter(pk=row.pk,locked_until=lease,account__token_ciphertext=account.token_ciphertext).update(
            locked_until=None,next_refresh_at=timezone.now()+timedelta(hours=1),
            last_error="Обновление акций отложено по бюджету API. Сохранена предыдущая выборка.")
        return True
    except WBApiError as exc:
        finished=timezone.now()
        retry=finished+timedelta(seconds=max(0,exc.retry_after or 0)+5)
        # No raw response text, no loss of prior evidence. One attempt per claim.
        PromotionSnapshot.objects.filter(pk=row.pk,locked_until=lease,account__token_ciphertext=account.token_ciphertext).update(
            locked_until=None,next_refresh_at=max(row.next_refresh_at,retry,finished+timedelta(minutes=15)),
            last_error="WB ограничил частоту запросов. Продолжим после паузы." if exc.status==429 else
                       "Данные акций WB не обновлены. Сохранена предыдущая выборка.")
        return True
    with transaction.atomic():
        current=GuardAccount.objects.select_for_update().get(pk=account.pk)
        locked=PromotionSnapshot.objects.select_for_update().filter(pk=row.pk,locked_until=lease).first()
        if locked is None:
            return True
        if current.token_ciphertext!=account.token_ciphertext or not permitted(current):
            locked.locked_until=None
            locked.save(update_fields=["locked_until"])
            return True
        locked.promotions=rows
        locked.next_refresh_at=max(locked.next_refresh_at,timezone.now()+cooldown)
        if state["phase"]=="calendar" and state.get("offset",0)==0:
            locked.fetched_at=now
        done=new_state["phase"]=="done"
        locked.partial=not done or new_state["incomplete"]
        locked.scan_state={} if done else new_state
        locked.refresh_requested=not done
        if done:
            locked.completed_at=now
        locked.locked_until=None
        locked.last_error=""
        locked.save()
    return True


def run_due_promotion_checks():
    """Called after the ordinary guard, not a second background service."""
    if not settings.SAAS_WB_NETWORK_ENABLED:
        return 0
    policy=OwnerOperationsSettings.runtime()
    if not policy or not policy.guard_checks_enabled:
        return 0
    now=timezone.now()
    candidates=GuardAccount.objects.filter(marketplace="wb",token_ciphertext__gt="",
        initial_sync_completed_at__isnull=False).filter(
        Q(promotion_snapshot__next_refresh_at__isnull=True)|Q(promotion_snapshot__next_refresh_at__lte=now)).filter(
        Q(promotion_snapshot__locked_until__isnull=True)|Q(promotion_snapshot__locked_until__lte=now)).filter(
        Q(promotion_snapshot__isnull=True)|Q(promotion_snapshot__refresh_requested=True)|
        Q(promotion_snapshot__completed_at__isnull=True)|Q(promotion_snapshot__completed_at__lte=now-AUTO_INTERVAL)
        ).order_by(F("promotion_snapshot__next_refresh_at").asc(nulls_first=True),"pk")
    for account in candidates.iterator(chunk_size=50):
        if refresh_one(account,at=now):
            return 1
    return 0


def policy_assessment(product,evidence):
    """Re-evaluate against today's local rule; currency and provider terms matter."""
    plan=money(evidence.get("planned"))
    discount=evidence.get("plan_discount")
    if (product.currency!="RUB" or evidence.get("currency")!="RUB" or
            plan is None or plan<=0 or type(discount) is not int or not 0<=discount<=99):
        return "unknown"
    if discount>product.allowed_discount or (product.price_floor_rub is not None and plan<product.price_floor_rub):
        return "violates"
    return "within"
