"""Bounded cursor continuation for the existing basic-token card read."""
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from billing.access import guard_is_permitted,first_inventory_import_permitted
from .models import GuardAccount,WBCardScan,WBCardScanItem,WBInventoryScan
from .wb import WBApiError,WBLocalRateDeferred

MAX_ITEMS=100000
MAX_PAGES_PER_CYCLE=10
MAX_IDLE=timedelta(hours=36)
MAX_AGE=timedelta(days=7)


def normalize_card(card):
    nm=card.get("nmID") if isinstance(card,dict) else None
    if type(nm) is not int or not 0<nm<2**63:
        raise WBApiError("Некорректный идентификатор карточки WB.")
    photos=card.get("photos") or []
    if not isinstance(photos,list) or (photos and not isinstance(photos[0],dict)):
        raise WBApiError("Некорректные фотографии карточки WB.")
    photo=photos[0] if photos else {}
    return nm,{"title":str(card.get("title") or "")[:500],
               "photo_url":str(photo.get("big") or photo.get("c246x328") or "")[:200]}


def _current(account):
    current=GuardAccount.objects.select_for_update().filter(pk=account.pk,marketplace="wb",
        token_ciphertext=account.token_ciphertext,rules_version=account.rules_version).first()
    if current is None or not (guard_is_permitted(current) or first_inventory_import_permitted(current)):
        raise WBApiError("Подключение или доступ WB изменились.")
    return current


def _expired(scan,now):
    return now-scan.started_at>=MAX_AGE or now-scan.updated_at>=MAX_IDLE


def advance_cards(account,client,*,max_pages=MAX_PAGES_PER_CYCLE):
    """Return completed generation or None. Every successful page commits.
    
    No business transaction is held across HTTP. A late response cannot
    advance another store, generation, rules revision or cursor.
    """
    for index in range(max(1,min(MAX_PAGES_PER_CYCLE,max_pages))):
        now=timezone.now()
        with transaction.atomic():
            current=_current(account)
            scan=WBCardScan.objects.filter(account=current).first()
            if scan and (scan.rules_version!=current.rules_version or _expired(scan,now)):
                scan.delete()
                scan=None
            if scan is None:
                scan=WBCardScan.objects.create(account=current,generation=uuid4(),
                    rules_version=current.rules_version,started_at=now,updated_at=now)
            if scan.complete:
                return scan.generation
            generation,cursor=scan.generation,scan.cursor
        try:
            page,following=client.get_product_card_page(cursor)
        except WBLocalRateDeferred:
            if index:
                return None
            raise
        if (not isinstance(page,list) or len(page)>100 or
                (following is None)!=(len(page)<100) or
                (following is not None and (not isinstance(following,dict) or
                    set(following)!={"updatedAt","nmID"} or following==cursor))):
            raise WBApiError("Некорректное продолжение карточек WB.")
        normalized=[normalize_card(card) for card in page]
        ids={nm for nm,_ in normalized}
        stamp=timezone.now()
        with transaction.atomic():
            current=_current(account)
            scan=WBCardScan.objects.select_for_update().filter(account=current,generation=generation,
                rules_version=current.rules_version,cursor=cursor,complete=False).first()
            if scan is None:
                raise WBApiError("Устаревший ответ карточек WB.")
            rejected=(len(ids)!=len(normalized) or scan.count+len(page)>MAX_ITEMS or
                scan.items.filter(nm_id__in=ids).exists() or _expired(scan,stamp))
            if rejected:
                scan.delete()
            else:
                WBCardScanItem.objects.bulk_create([WBCardScanItem(scan=scan,nm_id=nm,**fields)
                    for nm,fields in normalized],batch_size=100)
                scan.cursor=following or {}
                scan.count+=len(page)
                scan.complete=following is None
                scan.updated_at=stamp
                scan.save(update_fields=["cursor","count","complete","updated_at"])
                if current.initial_sync_completed_at is None:
                    # Metadata progress keeps an already complete initial
                    # price traversal alive, but cannot extend its max age
                    # or change any product observation timestamp.
                    WBInventoryScan.objects.filter(account=current,complete=True,
                        rules_version=current.rules_version).update(updated_at=stamp)
                if scan.complete:
                    return generation
        if rejected:
            raise WBApiError("Карточки WB изменились во время обхода; нужен новый проход.")
    return None


def completed_cards(account,generation):
    """Caller owns account transaction; reject incomplete or stale generation."""
    current=_current(account)
    scan=WBCardScan.objects.select_for_update().filter(account=current,generation=generation,
        rules_version=current.rules_version,complete=True).first()
    if scan is None or _expired(scan,timezone.now()):
        raise WBApiError("Нет завершённого актуального прохода карточек WB.")
    data={nm:{"title":title,"photo_url":photo} for nm,title,photo in
        scan.items.values_list("nm_id","title","photo_url").iterator(chunk_size=500)}
    if len(data)!=scan.count:
        raise WBApiError("Неполный сохранённый каталог карточек WB.")
    return scan,data


def purge_expired_card_scans(*,now=None,limit=2):
    now=now or timezone.now()
    ids=list(WBCardScan.objects.filter(updated_at__lte=now-MAX_IDLE)
        .order_by("updated_at").values_list("account_id",flat=True)[:max(1,min(2,limit))])
    removed=0
    for pk in ids:
        with transaction.atomic():
            if GuardAccount.objects.select_for_update().filter(pk=pk).first() is None:
                continue
            scan=WBCardScan.objects.filter(account_id=pk,updated_at__lte=now-MAX_IDLE).first()
            if scan:
                scan.delete()
                removed+=1
    return removed
