"""Seller-owned credential status; no secret values in responses."""
from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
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
        state,message="waiting","Ключ сохранён. Ожидается разрешённое окно WB API."
    else:
        state,message="pending","Ключ сохранён. Проверяем цены и карточки магазина."
    return {"state":state,"message":message,"status_url":status_url,
            "next_at":account.next_check_at.isoformat() if state=="waiting" else None}
