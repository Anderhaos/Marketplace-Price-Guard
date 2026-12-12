"""Monthly budget warnings via the existing tenant-isolated notification outbox.

No provider requests, charging, or changes to active protection. The owner
gets one service/aggregate warning per month and sees scope details in
Economics. A seller receives only the state of their own customer/store cap.
"""
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .api_budget import month_start, store_receipts, verified_store_key, exposure_expression
from .api_usage import scope_for
from .marketplace_limits import selected_limits
from .models import OwnerAPIBudgetPolicy, MarketplaceAPIAttempt


def _crossed(total,cap,percent):
    return cap is not None and total > 0 and total*100 >= cap*percent


def queue_budget_notices(*,now=None):
    from guard.models import GuardAccount
    from push.models import PushMessage, NotificationPreference
    from push.service import _enqueue_for_devices
    from billing.access import feature_disabled_for_active_plan
    from billing.models import OwnerOperationsSettings

    now = now or timezone.now()
    policy = OwnerAPIBudgetPolicy.objects.filter(pk=1).first()
    if not policy:
        return 0
    operations = OwnerOperationsSettings.runtime()
    month = month_start(now)
    month_key = month.strftime("%Y-%m")
    receipts = MarketplaceAPIAttempt.objects.filter(marketplace="wb",started_at__gte=month,
        started_at__lte=now).filter(
            Q(budget_exposure_kopecks__isnull=False) | Q(opening_exposure__isnull=False))
    def total(qs):
        return qs.aggregate(n=Sum(exposure_expression()))["n"] or 0
    def notice(user_id,key,title,body,*,owner=False):
        if not owner and feature_disabled_for_active_plan(user_id,"notifications",at=now):
            return 0
        with transaction.atomic():
            message,created = PushMessage.objects.get_or_create(
                user_id=user_id,budget_key=f"{month_key}:{key}",defaults={
                    "kind":"budget","title":title,"body":body,
                    "url":"/admin/control/economics/" if owner else "/notifications/",
                })
            if created and operations and operations.instant_events_enabled:
                pref,_=NotificationPreference.objects.get_or_create(user_id=user_id)
                if pref.instant_enabled:
                    _enqueue_for_devices(message)
        return int(created)

    count = 0
    service_total = total(receipts)
    owner_warning = policy.enabled and _crossed(service_total,policy.service_kopecks,policy.warning_percent)
    # Group only customers with recorded reservations this month. The
    # warning does not create a request or assume zero for missing receipts.
    customer_totals = receipts.exclude(customer_id__isnull=True).values("customer_id").annotate(
        total=Sum(exposure_expression())).order_by("customer_id")
    User=get_user_model()
    for entry in customer_totals.iterator(chunk_size=100):
        uid=entry["customer_id"]
        if not User.objects.filter(pk=uid,is_active=True,is_superuser=False).exists():
            continue
        limits=selected_limits(uid)
        caps=[x for x in (policy.customer_kopecks if policy.enabled else None,
                         limits.monthly_api_kopecks if limits else None) if x is not None]
        cap=min(caps) if caps else None
        if _crossed(entry["total"],cap,policy.warning_percent):
            owner_warning=True
            count+=notice(uid,"customer","Бюджет запросов WB приближается к лимиту",
                "Достигнут порог резервирования API вашего аккаунта. При исчерпании бюджета платные проверки могут быть приостановлены. Это резерв сервиса, не списание с вас.")
    if policy.enabled and policy.store_kopecks is not None:
        stores=GuardAccount.objects.filter(marketplace="wb",token_ciphertext__gt="",user__is_active=True,
            user__is_superuser=False).order_by("pk")
        for store in stores.iterator(chunk_size=100):
            scope=scope_for(store)
            # Do not disclose spend or historical owner details on transfer.
            amount=total(store_receipts(receipts,scope))
            if _crossed(amount,policy.store_kopecks,policy.warning_percent):
                owner_warning=True
                key=verified_store_key(scope) or str(store.pk)
                count+=notice(store.user_id,"store:"+key,"Бюджет WB магазина приближается к лимиту",
                    f"{store.name[:90]}: достигнут порог резерва API. При исчерпании платные проверки могут быть приостановлены. Это не списание с вас.")
    if owner_warning or policy.emergency_stop:
        for uid in User.objects.filter(is_active=True,is_superuser=True).values_list("pk",flat=True):
            if owner_warning:
                count+=notice(uid,"owner","Контроль бюджета API WB",
                    "Достигнут порог одного из бюджетов WB. Проверьте раздел «Экономика API». Резерв не является счётом WB.",owner=True)
            if policy.emergency_stop:
                count+=notice(uid,"emergency","Платные запросы WB остановлены",
                    "Включена аварийная остановка платных и неизвестных методов. Актуальность защиты может быть ограничена. Проверьте экономику API.",owner=True)
    return count


def purge_budget_notices(*,now=None,limit=500):
    from push.models import PushMessage
    cutoff=(now or timezone.now())-timedelta(days=90)
    ids=list(PushMessage.objects.filter(kind="budget",created_at__lt=cutoff).order_by("pk").values_list("pk",flat=True)[:limit])
    if ids:
        PushMessage.objects.filter(pk__in=ids,kind="budget",created_at__lt=cutoff).delete()
    return len(ids)
