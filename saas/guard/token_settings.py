"""Seller-owned credential status; no secret values in responses."""
from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from billing.access import guard_is_permitted


def requested(request):
    return request.method=="POST" and request.POST.get("settings_tokens")=="1"


def result(ok, *, message, state="saved", status=200, **extra):
    response=JsonResponse({"ok":bool(ok),"state":state,"message":message,**extra},status=status)
    response["Cache-Control"]="no-store, private"
    return response


def primary_state(account):
    status_url=reverse("settings")+"?token_status=1&store_id="+str(account.pk)
    if not account.token_ciphertext:
        state,message="missing","Основной токен не подключён."
    elif account.initial_sync_completed_at is not None and not account.wb_reconnecting:
        state,message="complete","Ключ сохранён. Каталог синхронизирован."
    elif account.wb_reconnecting and not guard_is_permitted(account):
        state,message="blocked","Ключ сохранён. Синхронизация требует действующего доступа и доступного WB API."
    elif not settings.SAAS_WB_NETWORK_ENABLED:
        state,message="blocked","Ключ сохранён. Запросы WB временно отключены."
    elif account.next_check_at>timezone.now():
        state="waiting"
        message=("Ключ сохранён. WB ограничил частоту запросов; повтор после паузы."
                 if "429" in account.last_error else
                 "Ключ сохранён. Загрузка пока не завершена; ожидается следующая проверка."
                 if account.last_error else "Ключ сохранён. Ожидается разрешённое окно WB API.")
    else:
        state,message="pending","Ключ сохранён. Проверяем цены и карточки магазина."
    return {"state":state,"message":message,"status_url":status_url,
            "next_at":account.next_check_at.isoformat() if state=="waiting" else None}

@sensitive_variables("cipher","token")
def _metadata(cipher):
    from .crypto import decrypt_token
    from .wb import get_token_expiry, get_token_permissions
    if not cipher:
        return {"saved":False,"hint":"","expiry":None,"access":""}
    try:
        token=decrypt_token(cipher)
        info=get_token_permissions(token) or {}
        return {"saved":True,"hint":token[:4]+"…"+token[-4:] if len(token)>=12 else "сохранён",
                "expiry":get_token_expiry(token),"access":info.get("access","Права не определены")}
    except (ValueError,TypeError):
        return {"saved":True,"hint":"Недоступен","expiry":None,"access":"Права не определены"}


def additional_slots(user,shops,finances,finance_allowed):
    from .models import SmartAdvertisingSnapshot, SmartAnalyticsSnapshot, SmartFulfillmentSnapshot, SmartContentSnapshot
    from . import smart_ads, smart_analytics, smart_fulfillment, smart_content, smart_card_edits, smart_replies
    ids=[s.pk for s in shops if s.marketplace=="wb"]
    if not ids: return {}
    ads={r.account_id:r.encrypted_token for r in SmartAdvertisingSnapshot.objects.filter(account_id__in=ids).only("account_id","encrypted_token")}
    analytics={r.account_id:r.encrypted_token for r in SmartAnalyticsSnapshot.objects.filter(account_id__in=ids).only("account_id","encrypted_token")}
    supplies={r.account_id:r.encrypted_token for r in SmartFulfillmentSnapshot.objects.filter(account_id__in=ids,kind="supplies").only("account_id","encrypted_token")}
    content={(r.account_id,r.kind):r.encrypted_token for r in SmartContentSnapshot.objects.filter(account_id__in=ids).only("account_id","kind","encrypted_token")}
    active=settings.SAAS_WB_NETWORK_ENABLED
    ads_ok=active and smart_ads.entitled(user)
    analytics_ok=active and smart_analytics.entitled(user)
    supply_ok=active and smart_fulfillment.entitled(user)
    content_ok=active and smart_content.entitled(user)
    slots={}
    for account in shops:
        if account.marketplace!="wb": continue
        key=account.pk
        ready=bool(account.initial_sync_completed_at and not account.wb_reconnecting)
        rows=[]
        def add(kind,label,rights,route,connect,revoke,cipher,allowed,field="token",consent="consent",value="1"):
            meta=_metadata(cipher)
            if not (meta["saved"] or allowed): return
            rows.append({"kind":kind,"label":label,"rights":rights,"route":reverse(route),
                "connect":connect,"revoke":revoke,"available":bool(allowed and ready),
                "field":field,"consent":consent,"consent_value":value,**meta})
        f=finances.get(key)
        add("finance","Финансы","Отдельная категория · только чтение","finance_audit","connect","revoke",
            f.encrypted_finance_token if f else "",finance_allowed,"finance_token","finance_consent","yes")
        add("ads","Продвижение","Отдельная категория · запись нужна для паузы рекламы",
            "smart_ads","connect","revoke",ads.get(key),ads_ok)
        add("analytics","Аналитика","Только чтение · используется также для остатков",
            "smart_analytics","connect","revoke",analytics.get(key),analytics_ok)
        add("supplies","Поставки","Только чтение","smart_fulfillment","connect_supplies","revoke_supplies",supplies.get(key),supply_ok)
        add("content","Контент","Только чтение","smart_content","connect_content","revoke_content",content.get((key,"content")),content_ok)
        add("feedback","Вопросы и отзывы","Только чтение","smart_content","connect_feedback","revoke_feedback",content.get((key,"feedback")),content_ok)
        add("content_write","Изменение карточек","Чтение и запись","smart_content","card_edit_connect","revoke_content_write",
            content.get((key,"content_write")),content_ok and ready and bool(content.get((key,"content"))) and smart_card_edits.enabled(account))
        add("feedback_write","Публикация ответов","Чтение и запись","smart_content","reply_connect","revoke_feedback_write",
            content.get((key,"feedback_write")),content_ok and ready and bool(content.get((key,"feedback"))) and smart_replies.enabled(account))
        slots[key]=rows
    return slots
