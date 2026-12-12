from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import DatabaseError, transaction
import logging
from django.db.models import Q, Exists, OuterRef, Case, When, Value, IntegerField, Subquery, Window, F
from django.db.models.functions import RowNumber
from django.utils import timezone

from billing.access import guard_is_permitted, first_inventory_import_permitted, capabilities_for_plan
from billing.models import AccessGrant, OwnerOperationsSettings
from django.conf import settings
from .crypto import decrypt_token
from .models import GuardAccount, GuardEvent, Product, Upload, WBManualPriceEdit, WB_MANUAL_EDIT_RUNNABLE, WBQuarantineSnapshot
from .wb import WBApiError, WBClient, WBLocalRateDeferred, WBBudgetDeferred, WBWriteUncertain, WBTokenExpired, get_token_type, get_token_permissions, get_token_expiry
from billing import wb_write_journal, wb_rate_gate
from billing.models import WBWriteJournal
from .wb_inventory_scan import advance as advance_inventory_scan, publish_initial_snapshot
from .wb_card_scan import advance_cards,completed_cards,normalize_card
from .wb_paid_scan import apply_observed_page
from .wb_price_floor import snapshot_price_facts, effective_ceiling
from billing.api_usage import scope_for, optional_work
from billing.marketplace_limits import check_initial_import, lock_customer, TariffLimitReached, min_interval, remember_catalog_rejection


def _event(account, kind, message, nm_id=None, details=None):
    GuardEvent.objects.create(
        account=account, kind=kind, nm_id=nm_id, message=message[:2000],
        details=details or {},
    )


def _price(size, key):
    value = size.get(key)
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None


def _card_data(client):
    data={}
    for card in client.get_product_cards():
        nm,fields=normalize_card(card)
        if nm in data:
            raise WBApiError("WB вернул повтор карточки.")
        data[nm]=fields
    return data


def _save_card_data(account,card_data):
    # Avoid one UPDATE per SKU; do not overwrite prices, activity or rules.
    batch=[]
    for product in Product.objects.filter(account=account).only("pk","nm_id","title","photo_url").iterator(chunk_size=500):
        fields=card_data.get(product.nm_id)
        if fields is None:
            continue
        product.title=fields["title"]
        product.photo_url=fields["photo_url"]
        batch.append(product)
        if len(batch)==500:
            Product.objects.bulk_update(batch,["title","photo_url"],batch_size=500)
            batch.clear()
    if batch:
        Product.objects.bulk_update(batch,["title","photo_url"],batch_size=500)


logger = logging.getLogger(__name__)


def _refresh_cards(account, client, *, token_ciphertext, rules_version, resumable=False, max_pages=None, publish=True):
    """Only apply a complete catalog to the connection that requested it."""
    generation=advance_cards(account,client,**({"max_pages":max_pages} if max_pages is not None else {})) if resumable else None
    if resumable and (generation is None or not publish):
        return None
    data=None if resumable else _card_data(client)
    with transaction.atomic():
        current = GuardAccount.objects.select_for_update().filter(
            pk=account.pk, marketplace="wb", token_ciphertext=token_ciphertext,
            rules_version=rules_version,
        ).first()
        if current is None:
            raise WBApiError("Настройки WB изменились во время загрузки карточек.")
        if resumable:
            scan,data=completed_cards(current,generation)
        _save_card_data(current, data)
        if resumable:
            scan.delete()
        current.wb_cards_refreshed_at = timezone.now()
        current.wb_cards_retry_at = None
        current.save(update_fields=["wb_cards_refreshed_at", "wb_cards_retry_at"])
    return data


def _metadata_due(account, interval, now):
    if account.wb_cards_retry_at and account.wb_cards_retry_at > now:
        return False
    return (account.wb_cards_refreshed_at is None or
            account.wb_cards_refreshed_at + timedelta(minutes=interval) <= now)


def _defer_optional_cards(current, token_ciphertext, rules_version, seconds):
    try:
        GuardAccount.objects.filter(
            pk=current.pk, token_ciphertext=token_ciphertext, rules_version=rules_version,
        ).update(wb_cards_retry_at=timezone.now()+timedelta(seconds=min(max(1,seconds)+5,86400*30)))
    except DatabaseError:
        logger.warning("wb_optional_cards_cooldown_persist_failed store=%s",current.pk)


def _optional_cards(account, client, *, token_ciphertext, rules_version, resumable=False, publish=True):
    """Run after price work; a metadata outage must not fake a price failure."""
    policy = OwnerOperationsSettings.runtime()
    if not policy or not policy.guard_checks_enabled or not policy.wb_card_refresh_minutes:
        return
    current = GuardAccount.objects.filter(
        pk=account.pk, token_ciphertext=token_ciphertext, rules_version=rules_version,
    ).first()
    if current is None or not guard_is_permitted(current):
        return
    if not _metadata_due(current, policy.wb_card_refresh_minutes, timezone.now()):
        return
    try:
        # Existing shops only: optional metadata must not consume the
        # protection headroom. One page per fenced price cycle keeps latency bounded.
        with optional_work():
            _refresh_cards(current, client, token_ciphertext=token_ciphertext,
                           rules_version=rules_version,resumable=resumable,
                           max_pages=1 if resumable else None,publish=publish)
    except WBLocalRateDeferred as error:
        # A local quota deferral sent no HTTP request. Do not invent a
        # one-hour provider cooldown for a one-second shared content window.
        _defer_optional_cards(current,token_ciphertext,rules_version,error.retry_after or 1)
    except WBBudgetDeferred:
        _defer_optional_cards(current,token_ciphertext,rules_version,3600)
    except WBApiError as error:
        # Keep the previously complete metadata snapshot. Retry independently
        # of price checks; a provider Retry-After always wins.
        seconds = max(3600 if error.status == 429 else 900, error.retry_after or 0)
        _defer_optional_cards(current,token_ciphertext,rules_version,seconds)
        logger.warning("wb_optional_cards_failed store=%s status=%s", current.pk, error.status)
    except DatabaseError:
        logger.warning("wb_optional_cards_persist_failed store=%s", current.pk)


def _reconcile_uploads(account, client, *, basic=False):
    pending = Upload.objects.filter(account=account, status="pending").order_by("created_at")
    if basic:
        # Oldest unpolled/least recently polled first for fenced shared quota.
        if settings.SAAS_WB_SHARED_PRICE_GATE_READY:
            from django.db.models import F
            pending = pending.order_by(F("checked_at").asc(nulls_first=True), "created_at", "pk")
        pending = pending[:1]
    still_pending = False
    successful_upload = False
    for upload in pending:
        if basic and settings.SAAS_WB_SHARED_PRICE_GATE_READY:
            source = upload.wb_status_source
            try:
                status = client.get_upload_state(upload.upload_id, source=source)
            except WBApiError as error:
                if error.status not in (400, 404):
                    raise
                # Exactly one request; persist the alternate endpoint for
                # the next admitted cycle rather than repeat history forever.
                upload.wb_status_source = "buffer" if source == "history" else "history"
                upload.checked_at = timezone.now()
                upload.save(update_fields=["wb_status_source", "checked_at"])
                still_pending = True
                continue
        else:
            status = client.get_upload_state(upload.upload_id)
        upload.checked_at = timezone.now()
        if status == 1:
            still_pending = True
            upload.save(update_fields=["checked_at"])
            continue
        if status == 3:
            upload.status = "success"
            successful_upload = True
            upload.details = f"Подтверждено WB: {len(upload.product_ids)} товаров"
            changed_field = ("цен и скидок" if any(
                isinstance(change, dict) and "price_after" in change
                for change in upload.change_details
            ) else "скидок")
            _event(
                account, "submitted" if upload.manual_price_edit else "confirmed",
                (f"WB обработал загрузку {upload.upload_id}. Проверяем фактические цены." if upload.manual_price_edit
                 else f"WB подтвердил изменение {changed_field}, загрузка {upload.upload_id}: {len(upload.product_ids)} товаров."),
                details={"upload_id": upload.upload_id, "changes": upload.change_details,
                         "manual": upload.manual_price_edit},
            )
        elif status in {4, 5, 6}:
            upload.status = "failed" if status in {4, 6} else "partial"
            errors = []
            if status in {5, 6} and not basic:
                for item in client.get_upload_details(upload.upload_id):
                    if item.get("errorText"):
                        errors.append(f"{item.get('nmID')}: {item['errorText']}")
            upload.details = "\n".join(errors)[:4000] or f"WB status: {status}"
            _event(
                account, "upload_error", f"Загрузка {upload.upload_id}: {upload.details}",
                details={"upload_id": upload.upload_id, "changes": upload.change_details},
            )
        else:
            still_pending = True
            upload.save(update_fields=["checked_at"])
            continue
        upload.save(update_fields=["status", "details", "checked_at"])
    return still_pending, successful_upload


def _record_upload(account, upload_id, changes, details, *, clear_stage=False, rules_version=None):
    """Publish the local upload and acknowledge the provider ID atomically."""
    try:
        with transaction.atomic():
            current = GuardAccount.objects.select_for_update().filter(
                pk=account.pk, user_id=account.user_id, marketplace="wb",
                external_store_identity=account.external_store_identity,
            ).first()
            if current is None:
                raise wb_write_journal.JournalBlocked(wb_write_journal.HOLD_MESSAGE)
            # HTTP 208 may return an already processed upload. Never reset
            # confirmed/failed status or replace historical change details.
            upload, created = Upload.objects.get_or_create(account=current, upload_id=upload_id, defaults={
                "status": "pending", "product_ids": [nm for nm, _ in changes],
                "corrected_count": len(changes), "change_details": details,
            })
            if not created and upload.status == "unknown":
                upload.status = "pending"
                upload.wb_status_source = "history"
                upload.save(update_fields=["status", "wb_status_source"])
            if clear_stage and current.rules_version == rules_version:
                current.basic_staged_changes = []
                current.basic_staged_rules_version = 0
                current.save(update_fields=["basic_staged_changes", "basic_staged_rules_version"])
            wb_write_journal.acknowledge(scope_for(current), upload_id)
    except (DatabaseError, wb_write_journal.JournalBlocked):
        raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE) from None


def _submit_staged_basic(account, client, *, token_ciphertext, rules_version):
    """One price WRITE per worker cycle, based on previously read WB data.

    Revalidate authorization and live local rules before submission. This
    intentionally does not fetch WB prices again inside the same cycle.
    """
    account.refresh_from_db(fields=[
        "enabled", "apply_all_requested", "apply_requested_ids",
        "basic_staged_changes", "basic_staged_rules_version",
        "token_ciphertext", "rules_version", "max_fixes",
    ])
    stage = account.basic_staged_changes
    if not stage:
        return False
    if (account.rules_version != rules_version
            or account.basic_staged_rules_version != rules_version
            or account.token_ciphertext != token_ciphertext
            or not (account.enabled or account.apply_all_requested or account.apply_requested_ids)):
        GuardAccount.objects.filter(pk=account.pk).update(
            basic_staged_changes=[], basic_staged_rules_version=0,
        )
        _event(account, "paused", "Изменились правила или подключение WB: устаревшая очередь не отправлена.")
        return "basic_stale"
    if not guard_is_permitted(account) or settings.SAAS_WB_READ_ONLY:
        _event(account, "paused", "Нет допуска к отправке скидок WB.")
        return False

    ids = [int(pair[0]) for pair in stage if isinstance(pair, list) and len(pair) == 2]
    active = {p.nm_id: p for p in Product.objects.filter(
        account=account, active=True, nm_id__in=ids,
    )}
    changes = []
    details = []
    if settings.SAAS_WB_SHARED_PRICE_GATE_READY:
        # A delayed/recovered stage cannot authorize a write based on a
        # much older page. Restart observation instead of sending it.
        cutoff = timezone.now() - timedelta(minutes=35)
        if any(p.checked_at < cutoff for p in active.values()):
            with transaction.atomic():
                fresh = GuardAccount.objects.select_for_update().filter(
                    pk=account.pk, rules_version=rules_version,
                    token_ciphertext=token_ciphertext).first()
                if fresh:
                    from .models import WBInventoryScan
                    WBInventoryScan.objects.filter(account=fresh).delete()
                    fresh.basic_staged_changes = []
                    fresh.basic_staged_rules_version = 0
                    fresh.save(update_fields=["basic_staged_changes", "basic_staged_rules_version"])
            _event(account, "paused", "Наблюдения WB устарели. Перед исправлением нужна новая проверка.")
            return "basic_stale"
    for pair in stage:
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        nm_id, stage_limit = int(pair[0]), int(pair[1])
        p = active.get(nm_id)
        if settings.SAAS_WB_SHARED_PRICE_GATE_READY and not (
                account.enabled or account.apply_all_requested or nm_id in account.apply_requested_ids):
            continue
        if p is None:
            continue
        allowed = p.allowed_discount_override
        if allowed is None:
            allowed = account.default_allowed_discount
        allowed = effective_ceiling(allowed, p.price_floor_rub, p.wb_price_facts)
        if (allowed != stage_limit or p.current_discount <= allowed
                or not 0 <= allowed <= 99):
            continue
        changes.append((nm_id, allowed))
        details.append({
            "nm_id": nm_id, "vendor_code": p.vendor_code,
            "title": p.title, "before": p.current_discount, "after": allowed,
        })
        if len(changes) >= account.max_fixes:
            break
    if not changes:
        GuardAccount.objects.filter(pk=account.pk).update(
            basic_staged_changes=[], basic_staged_rules_version=0,
        )
        return False

    # No automatic retries on an accepted upload: store its provider ID and
    # poll status no sooner than the following 16-minute cycle.
    upload_id = client.submit_discounts(changes)
    _record_upload(account, upload_id, changes, details, clear_stage=True, rules_version=rules_version)
    _event(
        account, "submitted",
        f"WB принял загрузку {upload_id} на {len(changes)} товаров. Ожидаем подтверждение.",
        details={"upload_id": upload_id, "changes": details},
    )
    return "waiting_upload"


def check_account(account):
    if account.marketplace != "wb":
        return False
    if not (guard_is_permitted(account) or first_inventory_import_permitted(account)):
        return False
    # A previous process may have died after WB accepted a write. Recover
    # the durable provider ID, or hold the store until the owner checks it.
    try:
        if wb_write_journal.recover(account):
            return "write_recovered"
    except (DatabaseError, wb_write_journal.JournalBlocked):
        raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE) from None
    token_ciphertext = account.token_ciphertext
    rules_version = account.rules_version
    raw_token = decrypt_token(token_ciphertext)
    expiry=get_token_expiry(raw_token)
    if expiry is not None and expiry<=timezone.now():
        raise WBTokenExpired()
    permission = get_token_permissions(raw_token)
    # Historical non-SaaS accounts have legacy credential formats. Only
    # SaaS accounts must prove write permissions in the WB JWT scope.
    token_readonly = account.wb_reconnecting or (
        permission["access"] != "Чтение и запись" if permission
        else settings.SAAS_PIN_AUTH_ENABLED
    )
    client = WBClient(raw_token)
    client._api_scope = scope_for(account)
    basic = get_token_type(raw_token) == "base"
    # Base-price API limit is four requests per hour, one per 15 minutes.
    # A cycle is therefore exactly one of: read products, submit saved
    # reductions, or confirm one upload. Never GET+POST in the same cycle.
    if token_readonly:
        still_pending, successful_upload = False, False
    elif basic and Upload.objects.filter(account=account, status="pending").exists():
        _reconcile_uploads(account, client, basic=True)
        if WBManualPriceEdit.objects.filter(account=account,state__in=WB_MANUAL_EDIT_RUNNABLE).exists():
            return "manual_edit_pending"
        return ("waiting_upload" if Upload.objects.filter(
            account=account, status="pending",
        ).exists() else "basic_complete")
    elif basic and GuardAccount.objects.filter(
        pk=account.pk,
    ).exclude(basic_staged_changes=[]).exists():
        return _submit_staged_basic(
            account, client, token_ciphertext=token_ciphertext,
            rules_version=rules_version,
        )
    else:
        still_pending, successful_upload = _reconcile_uploads(account, client)
    if still_pending:
        return "waiting_upload"
    from .manual_price_edits import process_manual
    manual_outcome = process_manual(account, client, token=raw_token)
    if manual_outcome:
        return manual_outcome
    account.refresh_from_db(fields=["enabled", "check_requested", "apply_all_requested", "apply_requested_ids", "default_allowed_discount"])
    from .wb_quarantine import advance_quarantine, quarantine_pending
    quarantine_outcome = advance_quarantine(account,client,raw_token)
    if quarantine_outcome:
        return quarantine_outcome
    force_apply_all = account.apply_all_requested
    force_apply_ids = {int(nm_id) for nm_id in account.apply_requested_ids}
    if not account.enabled and not account.check_requested and not force_apply_all and not force_apply_ids and not successful_upload and not quarantine_pending(account):
        return False
    if (basic and settings.SAAS_WB_SHARED_PRICE_GATE_READY
            and account.initial_sync_completed_at is None
            and (first_inventory_import_permitted(account) or
                 (guard_is_permitted(account) and not account.enabled
                  and not account.apply_all_requested and not account.apply_requested_ids))):
        # Free onboarding is strictly read-only. Complete the resumable
        # price traversal before importing cards or opening the cabinet.
        progress = advance_inventory_scan(account, client)
        if not progress.complete:
            return "inventory_pending"
        generation=advance_cards(account,client)
        if generation is None:
            return "inventory_pending"
        # Acquire customer lock before account lock as in price publication.
        with transaction.atomic():
            lock_customer(account.user_id)
            scan,cards=completed_cards(account,generation)
            count=publish_initial_snapshot(account,progress.generation,cards)
            scan.delete()
        _event(account, "check", f"Первичная загрузка WB завершена: {count} товаров.")
        return "inventory_imported"
    if basic and settings.SAAS_WB_SHARED_PRICE_GATE_READY and account.initial_sync_completed_at is not None:
        from .wb_priority import advance_if_due
        priority=advance_if_due(account,client,raw_token,token_readonly=token_readonly)
        if priority is not None:
            return priority
        progress = advance_inventory_scan(account, client, apply_page=lambda current, scan, rows:
            apply_observed_page(current, scan, rows, token_readonly=token_readonly))
        # Advance at most one optional metadata page after a price page.
        # Large catalogues must not wait for a full price traversal before
        # each metadata page; never interpose it before staged corrections.
        policy = OwnerOperationsSettings.runtime()
        if policy and policy.wb_card_refresh_minutes and not progress.staged:
            _optional_cards(account, client, token_ciphertext=token_ciphertext,
                            rules_version=rules_version,resumable=True,publish=progress.complete)
        if progress.complete:
            if not (policy and policy.wb_card_refresh_minutes) and (not account.wb_cards_retry_at or account.wb_cards_retry_at <= timezone.now()):
                try:
                    _refresh_cards(account, client, token_ciphertext=token_ciphertext,
                                   rules_version=rules_version,resumable=True)
                except (WBApiError, DatabaseError):
                    logger.warning("wb_paid_scan_cards_failed store=%s", account.pk)
            _event(account, "check", f"Проход каталога WB завершён: получено {progress.count} товаров. Время цен указано по каждой карточке.")
        if progress.staged:
            return "basic_scan_staged"
        if not progress.complete:
            return "inventory_pending"
        return "inventory_repeat" if progress.manual_repeat else "inventory_monitored"
    policy = OwnerOperationsSettings.runtime()
    optional_cards = bool(account.initial_sync_completed_at is not None
                          and policy and policy.wb_card_refresh_minutes)
    card_data = {}
    if not optional_cards:
        try:
            now = timezone.now()
            if account.wb_cards_retry_at and account.wb_cards_retry_at > now:
                if account.initial_sync_completed_at is None:
                    raise WBApiError("Ожидаем разрешённой загрузки карточек WB.", 429,
                                     int((account.wb_cards_retry_at - now).total_seconds()) + 1)
            else:
                card_data = _refresh_cards(account, client, token_ciphertext=token_ciphertext,
                                           rules_version=rules_version)
        except WBApiError:
            # First import must include a complete metadata snapshot.
            if account.initial_sync_completed_at is None:
                raise

    def finish(outcome):
        if optional_cards:
            _optional_cards(account, client, token_ciphertext=token_ciphertext,
                            rules_version=rules_version)
        return outcome

    goods = list({int(item["nmID"]): item for item in client.get_products()}.values())
    checked_at = timezone.now()
    existing_products = {product.nm_id: product for product in Product.objects.filter(
        account=account, nm_id__in=[int(item["nmID"]) for item in goods]
    )}
    upserts = []
    changes = []
    change_details = []
    corrected_count = 0
    problems = 0
    more_work = False
    for item in goods:
        nm_id = int(item["nmID"])
        sizes = item.get("sizes") or []
        first_size = sizes[0] if sizes else {}
        discount = int(item.get("discount") or 0)
        previous = existing_products.get(nm_id)
        product = Product(
            account=account, nm_id=nm_id,
            allowed_discount_override=previous.allowed_discount_override if previous else None,
            price_floor_rub=previous.price_floor_rub if previous else None,
            wb_price_facts=snapshot_price_facts(item),
            vendor_code=str(item.get("vendorCode") or "")[:255],
            title=card_data.get(nm_id, {}).get("title", previous.title if previous else ""),
            photo_url=card_data.get(nm_id, {}).get("photo_url", previous.photo_url if previous else ""),
            price=_price(first_size, "price"),
            discounted_price=_price(first_size, "discountedPrice"),
            currency=str(item.get("currencyIsoCode4217") or "RUB")[:3],
            current_discount=discount, checked_at=checked_at, active=True,
        )
        upserts.append(product)
        if previous:
            if previous.current_discount != discount:
                _event(
                    account, "discount_changed",
                    f"Скидка в WB: {previous.current_discount}% → {discount}%.", nm_id,
                    details={"before": previous.current_discount, "after": discount, "vendor_code": product.vendor_code},
                )
            if previous.price != product.price:
                _event(account, "price_changed", f"Цена первого размера: {previous.price or '—'} → {product.price or '—'} {product.currency}.", nm_id)
        allowed = product.allowed_discount_override
        if allowed is None:
            allowed = account.default_allowed_discount
        allowed = effective_ceiling(allowed, product.price_floor_rub, product.wb_price_facts)
        if discount > allowed:
            problems += 1
            manual_requested = force_apply_all or nm_id in force_apply_ids
            automatic_requested = account.enabled and len(changes) < account.max_fixes
            if manual_requested or automatic_requested:
                if len(changes) >= 1000:
                    more_work = True
                    continue
                changes.append((nm_id, allowed))
                change_details.append({
                    "nm_id": nm_id, "vendor_code": product.vendor_code,
                    "title": product.title, "before": discount, "after": allowed,
                })
                corrected_count += 1
    with transaction.atomic():
        lock_customer(account.user_id)
        current = GuardAccount.objects.select_for_update().filter(
            pk=account.pk, token_ciphertext=token_ciphertext, rules_version=rules_version).first()
        if current is None:
            raise WBApiError("Настройки WB изменились во время проверки.")
        check_initial_import(current, len(upserts))
        if upserts:
            Product.objects.bulk_create(
                upserts, batch_size=500, update_conflicts=True,
                unique_fields=["account", "nm_id"],
                update_fields=["vendor_code", "title", "photo_url", "price",
                               "discounted_price", "currency", "current_discount", "checked_at", "active", "wb_price_facts"],
            )
        Product.objects.filter(account=account).exclude(checked_at=checked_at).update(active=False)
        if current.wb_reconnecting:
            current.wb_reconnecting=False
            current.initial_sync_completed_at=timezone.now()
            current.enabled=False
            current.apply_all_requested=False
            current.apply_requested_ids=[]
            current.save(update_fields=["wb_reconnecting","initial_sync_completed_at","enabled",
                                        "apply_all_requested","apply_requested_ids"])
    _event(account, "check", f"Проверено товаров: {len(goods)}; скидка выше разрешённой: {problems}.")
    if token_readonly or settings.SAAS_WB_READ_ONLY or not changes or (not account.enabled and not force_apply_all and not force_apply_ids):
        return finish("prices_observed")
    account.refresh_from_db(fields=["enabled", "apply_all_requested", "apply_requested_ids", "token_ciphertext", "rules_version"])
    if (not account.enabled and not account.apply_all_requested and not account.apply_requested_ids) or account.token_ciphertext != token_ciphertext or account.rules_version != rules_version:
        _event(account, "paused", "Настройки подключения изменились во время проверки; изменения не отправлены.")
        return "prices_observed_pending"
    # A grant may expire or be revoked during a long API check.
    if not guard_is_permitted(account):
        _event(account, "paused", "Доступ остановлен до отправки исправления.")
        return "prices_observed_pending"
    if basic:
        # Persist the one-price-read result; next worker cycle sends a single
        # POST after the 16-minute bank-compliant cooldown. Revalidate rules
        # and authorization then, never trust stale queued values blindly.
        GuardAccount.objects.filter(
            pk=account.pk, token_ciphertext=token_ciphertext,
            rules_version=rules_version,
        ).update(
            basic_staged_changes=[[nm, allowed] for nm, allowed in changes],
            basic_staged_rules_version=rules_version,
        )
        _event(account, "staged", (
            f"Подготовлено исправлений: {len(changes)}. "
            "Базовый токен WB: отправка не раньше следующего интервала API."
        ))
        return finish("basic_staged")
    upload_id = client.submit_discounts(changes)
    _record_upload(account, upload_id, changes, change_details)
    if force_apply_all:
        _event(account, "submitted", f"Отправлена задача WB {upload_id}: снизить превышения для {len(changes)} товаров. Ожидается подтверждение.", details={"upload_id": upload_id, "changes": change_details})
    else:
        _event(account, "submitted", f"Отправлена задача WB {upload_id}: {len(changes)} товаров. Ожидается подтверждение.", details={"upload_id": upload_id, "changes": change_details})
    return finish("remaining" if more_work else True)


def _eligible_due(now):
    """Filter access before scheduling; prioritize outstanding writes fairly."""
    pending = Upload.objects.filter(account_id=OuterRef("pk"),status="pending")
    unresolved = Q(external_store_identity__in=WBWriteJournal.objects.values("key"))
    manual = WBManualPriceEdit.objects.filter(account_id=OuterRef("pk"), state__in=WB_MANUAL_EDIT_RUNNABLE)
    quarantine = WBQuarantineSnapshot.objects.filter(account_id=OuterRef("pk"),requested_at__isnull=False)
    qs = GuardAccount.objects.filter(
        marketplace="wb", token_ciphertext__gt="", next_check_at__lte=now,
    ).filter(Q(lock_until__isnull=True) | Q(lock_until__lte=now)).annotate(
        _pending=Exists(pending), _manual=Exists(manual), _quarantine=Exists(quarantine),
    ).filter(Q(enabled=True) | Q(check_requested=True) | Q(apply_all_requested=True)
             | ~Q(apply_requested_ids=[]) | Q(_pending=True) | Q(_manual=True) | Q(_quarantine=True) | unresolved)
    if settings.SAAS_ACCESS_ENFORCED:
        grants = AccessGrant.objects.filter(user_id=OuterRef("user_id"))
        active = grants.filter(starts_at__lte=now, ends_at__gt=now, revoked_at__isnull=True).order_by(
            Case(When(plan="smart",then=Value(0)),default=Value(1),output_field=IntegerField()),
            "-ends_at",
        )
        plans = [plan for plan in ("standard","smart") if "discount_guard" in capabilities_for_plan(plan)]
        qs = qs.annotate(_plan=Subquery(active.values("plan")[:1]), _any_grant=Exists(grants)).filter(
            Q(_plan__in=plans) |
            Q(_any_grant=False, check_requested=True, enabled=False, apply_all_requested=False,
              apply_requested_ids=[], _pending=False, _manual=False, _quarantine=False)
        )
    return qs


def _fair_due(qs):
    """First due cabinet of each customer before their second, and so on.

    Single-cabinet customers retain oldest-due order. Recompute from durable
    deadlines each cycle; successful claims and deferrals move their own
    deadlines. No in-memory scheduler state or new rate capacity.
    """
    return qs.annotate(_customer_round=Window(
        expression=RowNumber(), partition_by=[F("user_id")],
        order_by=[F("next_check_at").asc(),F("pk").asc()],
    )).order_by("_customer_round","next_check_at","pk")


def _due_candidates(now):
    # Reserve half the batch for outstanding writes; the remaining lane
    # includes every other eligible account, even additional urgent work.
    qs = _eligible_due(now)
    urgent = Q(_pending=True) | Q(_manual=True) | ~Q(basic_staged_changes=[]) | Q(
        external_store_identity__in=WBWriteJournal.objects.values("key"))
    first = list(_fair_due(qs.filter(urgent))[:10])
    yield from first
    yield from _fair_due(qs.exclude(pk__in=[account.pk for account in first])).iterator(chunk_size=100)


def run_due_checks():
    # Checked every cycle and between seller accounts; dynamic owner pause.
    # A running HTTP call cannot be interrupted safely mid-request.
    if not settings.SAAS_WB_NETWORK_ENABLED:
        return 0
    policy = OwnerOperationsSettings.runtime()
    if policy is None or not policy.guard_checks_enabled:
        return 0
    now = timezone.now()
    unresolved = Q(external_store_identity__in=WBWriteJournal.objects.values("key"))
    manual_due = Q(pk__in=WBManualPriceEdit.objects.filter(state__in=WB_MANUAL_EDIT_RUNNABLE).values("account_id"))
    quarantine_due=Q(pk__in=WBQuarantineSnapshot.objects.filter(requested_at__isnull=False).values("account_id"))
    processed = 0
    for account in _due_candidates(now):
        if processed >= 20:
            break
        # Fresh DB policy per account ensures a pause stops subsequent work
        # without accidentally unlocking or mutating an in-flight seller.
        live_policy = OwnerOperationsSettings.runtime()
        if live_policy is None or not live_policy.guard_checks_enabled:
            break
        if not (guard_is_permitted(account) or first_inventory_import_permitted(account)):
            continue
        claim_time = timezone.now()
        lease_until = claim_time + timedelta(minutes=15)
        claimed = GuardAccount.objects.filter(pk=account.pk, next_check_at__lte=claim_time).filter(Q(enabled=True) | Q(check_requested=True) | Q(apply_all_requested=True) | ~Q(apply_requested_ids=[]) | Q(uploads__status="pending") | manual_due | quarantine_due | unresolved).filter(Q(lock_until__isnull=True) | Q(lock_until__lte=claim_time)).update(lock_until=lease_until)
        if not claimed:
            continue
        processed += 1
        account.refresh_from_db()
        current_version = account.rules_version
        try:
            raw_token = decrypt_token(account.token_ciphertext)
            token_type = get_token_type(raw_token)
            permission = get_token_permissions(raw_token)
            token_readonly = (
                permission["access"] != "Чтение и запись" if permission
                else settings.SAAS_PIN_AUTH_ENABLED
            )
        except (ValueError, TypeError):
            raw_token, token_type, token_readonly = "", None, True
        # A basic token can carry write access. Only a truly read-only token
        # or the explicit E5 preview guard must discard pending write intents.
        if token_readonly or settings.SAAS_WB_READ_ONLY or account.wb_reconnecting:
            GuardAccount.objects.filter(pk=account.pk).update(
                enabled=False, apply_all_requested=False, apply_requested_ids=[],
            )

        try:
            outcome = check_account(account)
            # Keep completed scans on the commercial interval. Only an
            # approved, actually signable basic continuation gets fast cadence;
            # the durable transport gate remains authoritative on every call.
            continuation = outcome in ("waiting_upload","basic_complete","basic_stale","basic_staged",
                "basic_scan_staged","inventory_pending","inventory_repeat","remaining","write_recovered",
                "manual_edit_pending","manual_edit_done","quarantine_pending","quarantine_done")
            fast = token_type == "base" and wb_rate_gate.signed_profile_ready(raw_token,scope_for(account))
            if token_type == "base" and not fast:
                delay = timedelta(minutes=16)
            elif fast and continuation:
                delay = timedelta(seconds=5)
            else:
                delay = timedelta(minutes=account.interval_minutes)
            if not continuation:
                from .price_freshness import periodic_minutes
                delay = timedelta(minutes=periodic_minutes(account, token_type=token_type, signed_fast=fast))
            priority_outcome=isinstance(outcome,str) and outcome.startswith("priority_")
            if outcome=="priority_staged":
                delay=timedelta(seconds=5) if fast else timedelta(minutes=16)
            finished_at = timezone.now()
            changes = dict(
                lock_until=None, last_check_at=finished_at, last_error="",
                next_check_at=finished_at + delay,
                enabled=False if (token_readonly or settings.SAAS_WB_READ_ONLY or account.wb_reconnecting) else account.enabled,
            )
            if outcome is False or outcome in ("waiting_upload","basic_complete","basic_stale","basic_scan_staged","write_recovered",
                           "manual_edit_pending","manual_edit_done","quarantine_pending","quarantine_done"):
                changes.pop("last_check_at", None)
            if outcome in (False,"prices_observed_pending"):
                # A lease can be claimed just before access/rules or queued
                # work change. No new evidence: retain error and pending work,
                # never unlock initial onboarding or clear a newer intent.
                changes.pop("last_error", None)
                changes.pop("enabled", None)
            if outcome in ("manual_edit_pending","manual_edit_done","quarantine_pending","quarantine_done"):
                changes.pop("enabled", None)
            if outcome == "write_recovered":
                changes["last_error"] = "Восстановлена загрузка WB; требуется проверка статуса."
            if outcome == "inventory_pending":
                changes.pop("last_check_at", None)
                if account.initial_sync_completed_at is None:
                    changes["last_error"] = "Каталог WB загружается по частям. Данные не опубликованы до завершения."
                else:
                    changes["last_error"] = "Проверка WB продолжается по страницам; не все цены обновлены."
            if settings.SAAS_WB_SHARED_PRICE_GATE_READY and token_type == "base":
                if outcome in ("waiting_upload", "basic_complete", "basic_stale", "basic_scan_staged"):
                    # Upload and partial-page stages are not full fresh reads.
                    changes.pop("last_check_at", None)
                if outcome == "basic_scan_staged":
                    changes["last_error"] = "Получена страница цен WB; исправления ожидают разрешённого окна API."
                elif outcome in ("waiting_upload", "basic_complete", "basic_stale"):
                    changes["last_error"] = "Проверка цен WB будет продолжена после обработки очереди."
                elif outcome == "inventory_repeat":
                    changes["last_error"] = "Для завершения ручных исправлений требуется следующий проход цен WB."
                if not (token_readonly or settings.SAAS_WB_READ_ONLY or account.wb_reconnecting):
                    changes.pop("enabled", None)
            # Only a completed read of the WB inventory may unlock the cabinet.
            # "waiting_upload" returned before the inventory fetch is not success.
            if outcome is not False and outcome not in ("waiting_upload", "basic_complete", "basic_stale", "inventory_pending", "basic_scan_staged", "write_recovered",
                               "manual_edit_pending", "manual_edit_done","quarantine_pending","quarantine_done") and account.initial_sync_completed_at is None and not account.wb_reconnecting:
                changes["initial_sync_completed_at"] = finished_at
            if (outcome in ("waiting_upload", "remaining", "basic_staged", "basic_stale", "inventory_pending", "basic_scan_staged", "inventory_repeat", "write_recovered", "manual_edit_pending", "manual_edit_done","quarantine_pending","quarantine_done")
                    or (outcome == "basic_complete" and (account.apply_all_requested or
                        (settings.SAAS_WB_SHARED_PRICE_GATE_READY and token_type == "base")))):
                # Manual "apply all" must survive 20-item batches and WB
                # upload confirmation until a fresh WB read finds no excess.
                changes["check_requested"] = True
            else:
                changes.update(check_requested=token_readonly,
                               apply_all_requested=False, apply_requested_ids=[])
            if outcome in (False,"prices_observed_pending"):
                for field in ("check_requested","apply_all_requested","apply_requested_ids"):
                    changes.pop(field,None)
            if priority_outcome:
                for field in ("last_check_at","last_error","enabled","check_requested","apply_all_requested","apply_requested_ids","initial_sync_completed_at"):
                    changes.pop(field,None)
            if (fast and outcome=="inventory_monitored") or (priority_outcome and outcome!="priority_staged"):
                from .wb_priority import next_due,full_due
                latest=GuardAccount.objects.filter(pk=account.pk,rules_version=current_version).first()
                if latest:
                    if outcome=="inventory_monitored":
                        latest.last_check_at=finished_at
                    due=next_due(latest,raw_token,now=finished_at)
                    if due is not None:
                        changes["next_check_at"]=due
                    elif priority_outcome:
                        changes["next_check_at"]=max(finished_at+timedelta(seconds=5 if fast else 960),full_due(latest,finished_at))
            from .wb_quarantine import quarantine_pending
            if quarantine_pending(account):
                changes["check_requested"]=True
            with transaction.atomic():
                target = GuardAccount.objects.filter(
                    pk=account.pk, lock_until=lease_until, rules_version=current_version,
                )
                fenced_basic = settings.SAAS_WB_SHARED_PRICE_GATE_READY and token_type == "base"
                if fenced_basic and "apply_requested_ids" in changes and not token_readonly and not settings.SAAS_WB_READ_ONLY:
                    # Do not clear manual intents added during the HTTP read.
                    target = target.filter(apply_requested_ids=account.apply_requested_ids,
                                           apply_all_requested=account.apply_all_requested)
                updated = target.update(**changes)
                if not updated:
                    GuardAccount.objects.filter(pk=account.pk, lock_until=lease_until).update(
                        lock_until=None, next_check_at=finished_at + delay if fenced_basic else timezone.now()
                    )
        except (WBBudgetDeferred, TariffLimitReached, WBWriteUncertain) as error:
            message = str(error)
            with transaction.atomic():
                fresh = GuardAccount.objects.select_for_update().filter(pk=account.pk,
                    lock_until=lease_until,rules_version=current_version).first()
                if fresh:
                    remember_catalog_rejection(fresh,error)
                    now = timezone.now()
                    message = wb_write_journal.preserve_rate_pause(fresh, message, now)
                    if fresh.last_error != message:
                        _event(fresh,"error",message)
                    fresh.lock_until = None
                    fresh.check_requested = True
                    fresh.last_error = message
                    fresh.next_check_at = max(fresh.next_check_at, now+timedelta(hours=1))
                    fresh.save(update_fields=["lock_until","check_requested","last_error","next_check_at"])
        except WBLocalRateDeferred as error:
            # Local admission did not send a provider request. Do not label
            # this as a provider 429 or as a completed price check.
            with transaction.atomic():
                fresh = GuardAccount.objects.select_for_update().filter(
                    pk=account.pk,lock_until=lease_until,rules_version=current_version).first()
                if fresh:
                    stamp = timezone.now()
                    fresh.last_error = wb_write_journal.preserve_rate_pause(
                        fresh,"Ожидаем разрешённого локального интервала запросов WB.",stamp)
                    fresh.next_check_at = max(fresh.next_check_at,
                        stamp+timedelta(seconds=max(1,error.retry_after)+5))
                    fresh.lock_until = None
                    fresh.check_requested = True
                    fresh.save(update_fields=["lock_until","check_requested","last_error","next_check_at"])
        except Exception as error:
            delay = timedelta(minutes=max(60, account.interval_minutes)) if token_type == "base" else timedelta(minutes=account.interval_minutes)
            if isinstance(error,WBTokenExpired):
                delay=max(delay,timedelta(hours=24))
                message=str(error)
            elif isinstance(error, WBApiError) and error.status == 429:
                if error.retry_after:
                    delay = max(delay, timedelta(seconds=error.retry_after + 5))
                message = "Wildberries ограничил частоту запросов (HTTP 429). NoSale автоматически повторит загрузку после разрешённой паузы."
            else:
                message = f"Не удалось обновить данные WB: {type(error).__name__}."
            with transaction.atomic():
                fresh = GuardAccount.objects.select_for_update().filter(
                    pk=account.pk, lock_until=lease_until, rules_version=current_version).first()
                if fresh:
                    stamp = timezone.now()
                    message = wb_write_journal.preserve_rate_pause(fresh,message,stamp)
                    if fresh.last_error != message:
                        _event(fresh,"error",message)
                    fresh.lock_until = None
                    fresh.last_error = message
                    fresh.check_requested = True
                    fresh.next_check_at = max(fresh.next_check_at,stamp+delay)
                    fresh.save(update_fields=["lock_until","last_error","check_requested","next_check_at"])
    return processed
