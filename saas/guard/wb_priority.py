"""Priority price reads, not a second scheduler or payment ledger."""
from datetime import timedelta
from decimal import Decimal
import re
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from billing.access import guard_is_permitted
from billing.api_usage import optional_work, scope_for
from billing.marketplace_limits import min_interval, lock_customer
from billing.models import OwnerAPIBudgetPolicy, MarketplacePriceSelection
from billing import wb_rate_gate
from billing.api_pricing import match_rule, PriceListError
from .models import GuardAccount, Product, WBPriorityAllocation, WBInventoryScan, GuardEvent
from .wb import WBApiError, WBLocalRateDeferred, WBTokenExpired
from .wb_inventory_scan import _normalize
from .wb_paid_scan import apply_observed_page

BASE_INTERVALS=(30,60,120,180,360,720,1440)
FAST_INTERVALS=(1,5,15,30,60,120,180,360,720)


def interval_label(minutes):
    if minutes==1:
        return "Каждую минуту"
    if minutes==30:
        return "Дважды в час"
    if minutes==60:
        return "Раз в час"
    if minutes==1440:
        return "Раз в сутки"
    if minutes%60==0:
        return f"Каждые {minutes//60} ч."
    return f"Каждые {minutes} мин."


def base_choices(account):
    allowed = [n for n in BASE_INTERVALS if n>=min_interval(account,"min_price_minutes",30)]
    # Preserve a previously granted frequency as an actual selectable option,
    # without offering new sub-30-minute mass intervals before tariff rollout.
    current = account.interval_minutes
    if 5 <= current < 30 and current >= min_interval(account,"min_price_minutes",5):
        allowed.append(current)
    return sorted(set(allowed))


def base_minutes(account):
    return min_interval(account,"min_price_minutes",max(1,account.interval_minutes))


def rescheduled_base_due(account, minutes, *, now=None):
    """Move an ordinary periodic deadline, never a provider pause or queued work.

    Called with the account row locked. Durable transport admission remains
    authoritative if the new deadline is earlier than a WB rate window.
    """
    now = now or timezone.now()
    if (minutes == account.interval_minutes or not account.enabled
            or not account.last_check_at or account.last_error
            or account.check_requested or account.apply_all_requested
            or account.apply_requested_ids or account.basic_staged_changes
            or (account.lock_until and account.lock_until > now)
            or account.wb_reconnecting):
        return account.next_check_at
    from .models import Upload, WBManualPriceEdit, WB_MANUAL_EDIT_RUNNABLE, WBQuarantineSnapshot
    from billing.wb_write_journal import has_hold
    if (Upload.objects.filter(account=account,status="pending").exists()
            or WBInventoryScan.objects.filter(account=account).exists()
            or WBManualPriceEdit.objects.filter(account=account,state__in=WB_MANUAL_EDIT_RUNNABLE).exists()
            or WBQuarantineSnapshot.objects.filter(account=account,requested_at__isnull=False).exists()
            or Product.objects.filter(account=account,active=True,priority_interval_minutes__isnull=False).exists()
            or has_hold(scope_for(account))):
        return account.next_check_at
    from .crypto import decrypt_token
    from .wb import get_token_type
    from .price_freshness import periodic_minutes
    try:
        token=decrypt_token(account.token_ciphertext)
        kind=get_token_type(token)
        fast=wb_rate_gate.signed_profile_ready(token,scope_for(account))
    except (ValueError,TypeError):
        return account.next_check_at
    if kind is None:
        return account.next_check_at
    previous=periodic_minutes(account,token_type=kind,signed_fast=fast)
    if account.next_check_at != account.last_check_at+timedelta(minutes=previous):
        return account.next_check_at
    target=min_interval(account,"min_price_minutes",minutes)
    if kind=="base" and not fast:
        target=max(target,int(wb_rate_gate.PRICE_INTERVAL.total_seconds()//60))
    return max(now,account.last_check_at+timedelta(minutes=target))


def allocation(account, *, now=None, lock=False):
    now=now or timezone.now()
    if account.marketplace!="wb" or not account.external_store_identity:
        return None
    qs=WBPriorityAllocation.objects.select_related("grant").filter(account=account,enabled=True,
        provider_identity=account.external_store_identity,grant__user_id=account.user_id,
        grant__source="payment",grant__plan="standard",grant__revoked_at__isnull=True,
        grant__starts_at__lte=now,grant__ends_at__gt=now)
    if lock:
        qs=qs.select_for_update()
    row=qs.first()
    if not row or not re.fullmatch(r"[a-f0-9]{64}",row.provider_identity):
        return None
    if not (1<=row.max_products<=1000 and row.min_minutes in FAST_INTERVALS and
            100<=row.monthly_surcharge_kopecks<=10000000 and row.approval_ref.strip()):
        return None
    return row


def runtime_allocation(account, token, *, now=None):
    if (not account.enabled or account.wb_reconnecting or not account.initial_sync_completed_at
        or settings.SAAS_WB_READ_ONLY or not guard_is_permitted(account)):
        return None
    row=allocation(account,now=now)
    if not row or not wb_rate_gate.signed_profile_ready(token,scope_for(account)):
        return None
    # Extra reads must not spend the protected base headroom. Unknown or
    # unbounded policy deliberately disables only the extension.
    policy=OwnerAPIBudgetPolicy.objects.filter(pk=1,enabled=True,emergency_stop=False).first()
    if not policy or not (0<policy.protection_reserve_percent<100 and
        all(v is not None and v>0 for v in (policy.service_kopecks,policy.customer_kopecks,policy.store_kopecks))):
        return None
    return row


def selected(account, row, *, base=None):
    products=list(Product.objects.filter(account=account,active=True,
        priority_interval_minutes__isnull=False).only("nm_id","checked_at","priority_interval_minutes")
        .order_by("nm_id")[:row.max_products+1])
    # Catalogue reactivation or a reduced allocation must never silently
    # authorize extra slots. Preserve saved rules; fall back to normal scan.
    if len(products)>row.max_products:
        return []
    base=base_minutes(account) if base is None else base
    return [p for p in products if p.priority_interval_minutes in FAST_INTERVALS
            and row.min_minutes<=p.priority_interval_minutes<base]


def full_due(account, now):
    if not account.last_check_at or account.last_check_at>now:
        return now
    return account.last_check_at+timedelta(minutes=base_minutes(account))


def due_at(product,now):
    stamp=product.checked_at
    if stamp is None or stamp>now:
        return now
    return stamp+timedelta(minutes=product.priority_interval_minutes)


def next_due(account, token, *, now=None):
    now=now or timezone.now()
    row=runtime_allocation(account,token,now=now)
    if not row:
        return None
    products=selected(account,row)
    if not products:
        return None
    priority=min(due_at(p,now) for p in products)
    if account.wb_priority_retry_at:
        priority=max(priority,account.wb_priority_retry_at)
    return max(now+timedelta(seconds=5), min(full_due(account,now),priority))


def configure(account, *, ids, minutes):
    """Atomic scoped bulk/individual edit; no provider call or charge."""
    with transaction.atomic():
        lock_customer(account.user_id)
        current=GuardAccount.objects.select_for_update().get(pk=account.pk,user_id=account.user_id,marketplace="wb")
        if not current.initial_sync_completed_at or current.wb_reconnecting or not guard_is_permitted(current):
            raise ValueError("Для настройки частоты нужен действующий доступ и загруженный каталог.")
        if not ids or len(ids)>1000 or len(set(ids))!=len(ids):
            raise ValueError("Выберите от 1 до 1000 товаров.")
        target=Product.objects.filter(account=current,active=True,nm_id__in=ids)
        if target.count()!=len(ids):
            raise ValueError("Часть товаров недоступна в выбранном магазине.")
        if minutes is not None:
            row=allocation(current,lock=True)
            if not row or minutes not in FAST_INTERVALS or not row.min_minutes<=minutes<base_minutes(current):
                raise ValueError("Интервал недоступен по выделенному расширению частоты.")
            other=Product.objects.filter(account=current,active=True,priority_interval_minutes__isnull=False).exclude(nm_id__in=ids).count()
            if other+len(ids)>row.max_products:
                raise ValueError(f"Доступно ускорение не более {row.max_products} товаров.")
        target.update(priority_interval_minutes=minutes)
        # Do not invalidate existing discount writes or change a durable
        # provider cooldown merely for a cadence edit. The response handler
        # revalidates the selected article intervals before publishing.


def estimate_extension(row):
    """Illustrative 30-day extra-read cost at max slots/minutes, no writes.
    Full-scan overlap can reduce it; separate deadlines may increase calls.
    Never use this entity projection as a hard budget or invoice.
    """
    if not row:
        return None
    price=MarketplacePriceSelection.objects.filter(marketplace="wb").select_related("revision").first()
    if not price:
        return None
    try:
        rule=match_rule(price.revision.rules,"POST","/api/v2/list/goods/filter")
    except PriceListError:
        return None
    if not rule or rule["basis"]!="response" or rule["selector"]!="$.data.listGoods[*]" or rule["size"]<=0:
        return None
    cycles=(43200+row.min_minutes-1)//row.min_minutes
    units=row.max_products*cycles
    one_batch_bound=((row.max_products+rule["size"]-1)//rule["size"])*rule["price_kopecks"]
    return dict(pooled_rub=Decimal(((units+rule["size"]-1)//rule["size"])*rule["price_kopecks"])/100,
        grouped_reserve_rub=Decimal(cycles*one_batch_bound)/100,
        entities=units,calls=cycles)


def seller_context(account, products):
    row=allocation(account)
    base=base_minutes(account)
    cap=row.max_products if row else 0
    count=sum(p.priority_interval_minutes is not None for p in products)
    choices=[n for n in FAST_INTERVALS if row and row.min_minutes<=n<base]
    effective={}
    available=False
    if row:
        from .crypto import decrypt_token
        try:
            available=bool(runtime_allocation(account,decrypt_token(account.token_ciphertext)))
        except (ValueError,TypeError):
            pass
        if available:
            effective={p.nm_id:p.priority_interval_minutes for p in selected(account,row)}
    allowed=base_choices(account)
    return dict(base=base,base_choices=allowed,base_options=[(n,interval_label(n)) for n in allowed],
        slots=cap,assigned=count,choices=[(n,interval_label(n)) for n in choices],
        effective=effective,available=available,
        enabled=bool(row),price_rub=Decimal(row.monthly_surcharge_kopecks)/100 if row else None,
        retry_at=account.wb_priority_retry_at,ends_at=row.grant.ends_at if row else None)


def advance_if_due(account, client, token, *, token_readonly=False):
    """Return None for ordinary full scan; otherwise consume one targeted read.

    A full/initial/manual pass or pending correction always wins. No absence
    inference; only exact requested rows are accepted and only actual prices
    are updated. A targeted read can stage normal fenced discount reductions.
    """
    now=timezone.now()
    if token_readonly or not account.lock_until or account.lock_until<=now:
        return None
    if (account.check_requested or account.apply_all_requested or account.apply_requested_ids
            or account.basic_staged_changes or full_due(account,now)<=now
            or WBInventoryScan.objects.filter(account=account,complete=False).exists()
            or (account.wb_priority_retry_at and account.wb_priority_retry_at>now)):
        return None
    row=runtime_allocation(account,token,now=now)
    if not row:
        return None
    # All due products in one request, regardless of which interval they use.
    due={p.nm_id:p.priority_interval_minutes for p in selected(account,row) if due_at(p,now)<=now}
    ids=list(due)
    if not ids:
        return "priority_idle"
    try:
        with optional_work():
            raw=client.get_products_by_ids(ids,require_signed=True)
        stamp=timezone.now()
        if not isinstance(raw,list) or any(not isinstance(item,dict) for item in raw):
            raise WBApiError("Некорректный выборочный ответ WB.")
        rows=[_normalize(item,stamp) for item in raw]
        if len(rows)!=len(ids) or {r.nm_id for r in rows}!=set(ids) or any(
                r.price is None or r.discounted_price is None for r in rows):
            raise WBApiError("WB не подтвердил цены всех выбранных товаров.")
        with transaction.atomic():
            lock_customer(account.user_id)
            fresh=GuardAccount.objects.select_for_update().filter(pk=account.pk,marketplace="wb",
                token_ciphertext=account.token_ciphertext,rules_version=account.rules_version,
                lock_until=account.lock_until,enabled=True,wb_reconnecting=False).first()
            if not fresh or fresh.lock_until<=timezone.now():
                return "priority_obsolete"
            current=runtime_allocation(fresh,token)
            if not current or current.pk!=row.pk or current.updated_at!=row.updated_at:
                return "priority_obsolete"
            if fresh.check_requested or fresh.apply_all_requested or fresh.apply_requested_ids or fresh.basic_staged_changes:
                return "priority_obsolete"
            latest={p.nm_id:p.priority_interval_minutes for p in selected(fresh,current)}
            if any(latest.get(nm)!=minutes for nm,minutes in due.items()):
                return "priority_obsolete"
            staged,_=apply_observed_page(fresh,None,rows,token_readonly=False)
            fresh.wb_priority_retry_at=None
            fresh.save(update_fields=["wb_priority_retry_at"])
            return "priority_staged" if staged else "priority_observed"
    except (WBLocalRateDeferred,WBTokenExpired):
        raise
    except WBApiError as exc:
        # Upstream 429 applies to the shared price group; never bypass it.
        if exc.status==429:
            raise
        # Extra read failure/budget must not delay the scheduled base pass.
        GuardAccount.objects.filter(pk=account.pk,token_ciphertext=account.token_ciphertext,
            rules_version=account.rules_version,lock_until=account.lock_until).update(
                wb_priority_retry_at=timezone.now()+timedelta(hours=1))
        return "priority_deferred"
