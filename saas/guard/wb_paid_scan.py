"""Apply a fresh paid-monitoring page with no upstream writes.

This helper executes inside the scan advancement transaction under the account
row lock. Only observed rows are refreshed. A multi-page pass cannot prove
that absent rows were deleted by WB, so it leaves them active and stale.
"""
from django.conf import settings
from django.db.models import F, IntegerField, Value
from django.db.models.functions import Coalesce
from billing.access import guard_is_permitted
from .models import GuardEvent, Product
from .wb import WBApiError
from .wb_price_floor import effective_ceiling


def apply_observed_page(account, scan, rows, *, token_readonly):
    if account.initial_sync_completed_at is None or not guard_is_permitted(account):
        raise WBApiError("Доступ к мониторингу WB изменился.")
    if account.basic_staged_changes:
        raise WBApiError("Сначала необходимо обработать сохранённую очередь WB.")
    ids = [row.nm_id for row in rows]
    old = {product.nm_id: product for product in Product.objects.filter(account=account, nm_id__in=ids)}
    manual_ids = {int(nm) for nm in account.apply_requested_ids}
    changes = []
    products = []
    events = []
    can_stage = not token_readonly and not settings.SAAS_WB_READ_ONLY
    for row in rows:
        previous = old.get(row.nm_id)
        allowed = previous.allowed_discount_override if previous is not None else None
        if allowed is None:
            allowed = account.default_allowed_discount
        floor = previous.price_floor_rub if previous else None
        allowed = effective_ceiling(allowed, floor, row.wb_price_facts)
        products.append(Product(
            account=account, nm_id=row.nm_id, vendor_code=row.vendor_code,
            title=previous.title if previous else "", photo_url=previous.photo_url if previous else "",
            price=row.price, discounted_price=row.discounted_price, currency=row.currency,
            current_discount=row.discount, checked_at=row.observed_at, active=True,
            wb_price_facts=row.wb_price_facts,
        ))
        if previous is not None and previous.current_discount != row.discount:
            events.append(GuardEvent(account=account, kind="discount_changed", nm_id=row.nm_id,
                message=f"Скидка в WB: {previous.current_discount}% → {row.discount}%.",
                details={"before":previous.current_discount,"after":row.discount,"vendor_code":row.vendor_code}))
        if previous is not None and previous.price != row.price:
            events.append(GuardEvent(account=account,kind="price_changed",nm_id=row.nm_id,
                message=f"Цена первого размера: {previous.price or '—'} → {row.price or '—'} {row.currency}."))
        if row.discount <= allowed:
            continue
        manual = account.apply_all_requested or row.nm_id in manual_ids
        if scan is not None and can_stage and manual:
            scan.manual_repeat = True
        if can_stage and (manual or account.enabled) and len(changes) < account.max_fixes:
            changes.append([row.nm_id, allowed])
    if products:
        Product.objects.bulk_create(products,batch_size=500,update_conflicts=True,
            unique_fields=["account","nm_id"],
            update_fields=["vendor_code","title","photo_url","price","discounted_price","currency",
                           "current_discount","checked_at","active","wb_price_facts"])
    if events:
        GuardEvent.objects.bulk_create(events,batch_size=500)
    if scan is not None and scan.complete and scan.next_offset < 1000:
        Product.objects.filter(account=account).exclude(nm_id__in=scan.items.values("nm_id")).update(active=False)
    if scan is not None and scan.complete and can_stage and manual_ids and scan.next_offset >= 1000:
        # Absence on a drifting offset traversal is not proof of correction.
        if scan.items.filter(nm_id__in=manual_ids).count() != len(manual_ids):
            scan.manual_repeat = True
    if scan is not None and scan.complete and can_stage and (account.apply_all_requested or manual_ids):
        # Manual requests can arrive between pages without a rules-version
        # change. Do not clear one merely because its page was read earlier.
        candidates = Product.objects.filter(account=account, active=True)
        if not account.apply_all_requested:
            candidates = candidates.filter(nm_id__in=manual_ids)
        if candidates.annotate(_limit=Coalesce("allowed_discount_override",
                Value(account.default_allowed_discount), output_field=IntegerField())).filter(current_discount__gt=F("_limit")).exists():
            scan.manual_repeat = True
        elif any(p.current_discount > p.effective_discount for p in candidates.filter(
                price_floor_rub__isnull=False).select_related("account").iterator(chunk_size=500)):
            scan.manual_repeat = True
    if scan is not None:
        scan.save(update_fields=["manual_repeat"])
    if changes:
        account.basic_staged_changes = changes
        account.basic_staged_rules_version = account.rules_version
        account.save(update_fields=["basic_staged_changes","basic_staged_rules_version"])
    return bool(changes), scan.manual_repeat if scan is not None else False
