"""Resumable, bounded WB price reads. No provider writes here."""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from billing.access import guard_is_permitted, first_inventory_import_permitted
from billing.marketplace_limits import check_initial_import, lock_customer
from .models import GuardAccount, Product, WBInventoryScan, WBInventoryScanItem
from .wb import WBApiError
from .wb_price_floor import snapshot_price_facts

MAX_ITEMS = 100000
MAX_AGE = timedelta(hours=36)
MAX_IDLE = timedelta(hours=6)


@dataclass(frozen=True)
class Progress:
    generation: object
    count: int
    complete: bool
    started_at: object
    staged: bool = False
    manual_repeat: bool = False


def _current(account):
    current = GuardAccount.objects.select_for_update().filter(
        pk=account.pk, marketplace="wb", token_ciphertext=account.token_ciphertext,
        rules_version=account.rules_version,
    ).first()
    if current is None or not (guard_is_permitted(current) or first_inventory_import_permitted(current)):
        raise WBApiError("Подключение или доступ WB изменились.")
    return current


def _expired(scan, now):
    return now - scan.started_at >= MAX_AGE or now - scan.updated_at >= MAX_IDLE


def _money(value):
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            raise ValueError
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number < Decimal("1000000000000"):
            raise ValueError
        number = number.quantize(Decimal("0.01"))
        if number >= Decimal("1000000000000"):
            raise ValueError
        return number
    except (InvalidOperation, ValueError, TypeError):
        raise WBApiError("Некорректная цена в каталоге WB.") from None


def _normalize(item, stamp):
    nm = item.get("nmID")
    discount = item.get("discount")
    if type(nm) is not int or not 0 < nm < 2**63 or type(discount) is not int or not 0 <= discount <= 100:
        raise WBApiError("Некорректный товар в каталоге WB.")
    sizes = item.get("sizes") or []
    if not isinstance(sizes, list) or (sizes and not isinstance(sizes[0], dict)):
        raise WBApiError("Некорректные размеры в каталоге WB.")
    first = sizes[0] if sizes else {}
    currency = item.get("currencyIsoCode4217") or "RUB"
    vendor = item.get("vendorCode") or ""
    if not isinstance(currency, str) or len(currency) != 3 or not isinstance(vendor, str):
        raise WBApiError("Некорректные поля каталога WB.")
    return WBInventoryScanItem(nm_id=nm, observed_at=stamp, discount=discount,
        vendor_code=vendor[:255], currency=currency,
        price=_money(first.get("price")), discounted_price=_money(first.get("discountedPrice")),
        wb_price_facts=snapshot_price_facts(item))


def advance(account, client, *, apply_page=None):
    """Exactly one page per invocation; save continuation before yielding.

    A generation is bound to the current rules version and credential.
    The account lock is released before HTTP. A late response cannot update
    a different generation, changed credential or already advanced offset.
    """
    now = timezone.now()
    with transaction.atomic():
        current = _current(account)
        scan = WBInventoryScan.objects.filter(account=current).first()
        if scan and (scan.rules_version != current.rules_version or _expired(scan, now)):
            scan.delete()
            scan = None
        if scan is None:
            scan = WBInventoryScan.objects.create(account=current, generation=uuid4(),
                rules_version=current.rules_version, started_at=now, updated_at=now)
        if scan.complete:
            if apply_page is not None:
                # A completed read-only import is not a paid monitoring page.
                # Start a new traversal instead of staging old observations.
                scan.delete()
                scan = WBInventoryScan.objects.create(account=current, generation=uuid4(),
                    rules_version=current.rules_version, started_at=now, updated_at=now)
            else:
                return Progress(scan.generation, scan.items.count(), True, scan.started_at)
        generation, offset = scan.generation, scan.next_offset

    page, continuation = client.get_product_page(offset)
    stamp = timezone.now()
    if (not isinstance(page, list) or len(page) > 1000 or
            continuation != (offset + 1000 if len(page) == 1000 else None) or
            offset + len(page) > MAX_ITEMS):
        raise WBApiError("Нарушена граница постраничной загрузки WB.")
    if any(not isinstance(item, dict) for item in page):
        raise WBApiError("Некорректная страница WB.")
    rows = [_normalize(item, stamp) for item in page]
    ids = {row.nm_id for row in rows}
    duplicate = len(ids) != len(rows)
    with transaction.atomic():
        # Serialize catalog publication with initial imports across stores.
        if apply_page is not None:
            lock_customer(account.user_id)
        current = _current(account)
        scan = WBInventoryScan.objects.select_for_update().filter(
            account=current, generation=generation, rules_version=current.rules_version,
            next_offset=offset, complete=False,
        ).first()
        if scan is None:
            raise WBApiError("Устаревший ответ страницы WB.")
        # Offset pagination is not an immutable provider snapshot. Duplicates
        # indicate catalog drift. Restart rather than treating omissions as
        # evidence that a product disappeared.
        if duplicate or scan.items.filter(nm_id__in=sorted(ids)).exists() or _expired(scan, stamp):
            scan.delete()
            rejected = True
        else:
            rejected = False
            for row in rows:
                row.scan = scan
            WBInventoryScanItem.objects.bulk_create(rows, batch_size=500)
            scan.next_offset = offset + len(rows)
            scan.complete = continuation is None
            scan.updated_at = stamp
            scan.save(update_fields=["next_offset", "complete", "updated_at"])
            if apply_page is None:
                result = Progress(generation, scan.next_offset, scan.complete, scan.started_at)
            else:
                # Observation publication and staged local intents commit with
                # continuation. A crash cannot skip an unprocessed page.
                staged, repeat = apply_page(current, scan, rows)
                result = Progress(generation, scan.next_offset, scan.complete,
                                  scan.started_at, staged, repeat)
                if scan.complete:
                    scan.delete()
    if rejected:
        raise WBApiError("Каталог WB изменился во время загрузки. Нужен новый проход.")
    return result


def complete_snapshot(account, generation):
    """Only a complete current generation is readable; retain per-page time.

    This is read evidence, not proof of an atomic provider snapshot or fresh
    permission to submit a discount. No product table is changed here.
    """
    with transaction.atomic():
        current = _current(account)
        scan = WBInventoryScan.objects.filter(account=current, generation=generation,
            rules_version=current.rules_version, complete=True).first()
        if not scan or _expired(scan, timezone.now()):
            raise WBApiError("Нет завершённого актуального прохода WB.")
        return list(scan.items.order_by("nm_id").values(
            "nm_id", "observed_at", "vendor_code", "discount", "price", "discounted_price", "currency", "wb_price_facts"))


def publish_initial_snapshot(account, generation, cards):
    """Publish first free import atomically, with no price writes.

    Existing grants and configured protection are intentionally outside this
    initial-import function. Re-check admission after all external reads.
    Preserve actual per-page observation times and existing local overrides.
    """
    with transaction.atomic():
        lock_customer(account.user_id)
        current = _current(account)
        paid_read_only = (guard_is_permitted(current) and not current.enabled
                          and not current.apply_all_requested and not current.apply_requested_ids)
        if current.initial_sync_completed_at is not None or not (first_inventory_import_permitted(current) or paid_read_only):
            raise WBApiError("Первичная загрузка WB больше не разрешена.")
        scan = WBInventoryScan.objects.filter(account=current, generation=generation,
            rules_version=current.rules_version, complete=True).first()
        if scan is None or _expired(scan, timezone.now()):
            raise WBApiError("Нет завершённого актуального прохода WB.")
        # Offset pagination across multiple requests is not an immutable WB
        # snapshot. Do not silently drop pre-existing rows absent from it.
        check_initial_import(current, scan.items.count())
        old = {p.nm_id: p for p in Product.objects.filter(account=current)}
        batch = []
        count = 0
        for row in scan.items.order_by("nm_id").iterator(chunk_size=500):
            previous = old.get(row.nm_id)
            card = cards.get(row.nm_id, {})
            batch.append(Product(
                account=current, nm_id=row.nm_id, vendor_code=row.vendor_code,
                title=card.get("title", previous.title if previous else ""),
                photo_url=card.get("photo_url", previous.photo_url if previous else ""),
                price=row.price, discounted_price=row.discounted_price,
                currency=row.currency, current_discount=row.discount, wb_price_facts=row.wb_price_facts,
                checked_at=row.observed_at, active=True,
            ))
            count += 1
            if len(batch) == 500:
                _upsert_initial(batch)
                batch.clear()
        if batch:
            _upsert_initial(batch)
        # A short single-page read is the only case here with no offset drift.
        if scan.next_offset < 1000:
            Product.objects.filter(account=current).exclude(
                nm_id__in=scan.items.values("nm_id")).update(active=False)
        now = timezone.now()
        current.initial_sync_completed_at = now
        current.wb_reconnecting = False
        current.wb_cards_refreshed_at = now
        current.wb_cards_retry_at = None
        current.save(update_fields=["initial_sync_completed_at", "wb_reconnecting", "wb_cards_refreshed_at", "wb_cards_retry_at"])
        scan.delete()
        return count


def _upsert_initial(batch):
    Product.objects.bulk_create(batch, batch_size=500, update_conflicts=True,
        unique_fields=["account", "nm_id"],
        update_fields=["vendor_code", "title", "photo_url", "price",
                       "discounted_price", "currency", "current_discount", "checked_at", "active", "wb_price_facts"])


def purge_expired_scans(*, now=None, limit=2):
    """Bounded worker cleanup; no unbounded history of temporary catalogs."""
    now = now or timezone.now()
    # Account lock order matches advance/reconnect; recheck after locking.
    account_ids = list(WBInventoryScan.objects.filter(updated_at__lte=now-MAX_IDLE)
        .order_by("updated_at").values_list("account_id", flat=True)[:max(1,min(2,limit))])
    removed = 0
    for account_id in account_ids:
        with transaction.atomic():
            account = GuardAccount.objects.select_for_update().filter(pk=account_id).first()
            if account is None:
                continue
            scan = WBInventoryScan.objects.filter(account=account, updated_at__lte=now-MAX_IDLE).first()
            if scan:
                scan.delete()
                removed += 1
    return removed
