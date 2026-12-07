"""Standard manual prices: exact preview, queued consent, no optimistic writes.

The existing Guard account lease serializes all provider price calls. Each
manual phase performs at most one network operation. The durable WB journal
and Upload model remain the only outbound-write recovery mechanism.
"""
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import re
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.db import DatabaseError, transaction
from django.utils import timezone

from billing.access import guard_is_permitted
from billing.api_usage import scope_for,optional_work
from billing.marketplace_limits import lock_customer
from billing.models import OwnerOperationsSettings
from billing import wb_write_journal
from .crypto import decrypt_token
from .store_identity import wb_identity
from .models import GuardAccount, GuardEvent, Product, Upload, WBInventoryScan, WBManualPriceEdit, WB_MANUAL_EDIT_ACTIVE
from .wb import WBApiError, WBWriteUncertain, WBLocalRateDeferred, WBBudgetDeferred, WBProtectionBudgetDeferred, get_token_expiry, get_token_permissions
from .wb_price_edits import MAX_PRICE, normalize_price_operation
from .wb_special_prices import make_special_row, special_baseline, read_special, observation, matches_target
from .wb_price_floor import target_meets_floor, snapshot_price_facts
from .wb_price_conflicts import rebase_rows, validate_rebased

SALT = "nosale.wb.manual-price.v1"
PREVIEW_SECONDS = 600
OBSERVATION_AGE = timedelta(minutes=20)
JOB_AGE = timedelta(hours=2)


class EditError(ValueError):
    pass


def credential_digest(account):
    return sha256(account.token_ciphertext.encode()).hexdigest()


def can_edit(account, *, token=None):
    if (account.marketplace != "wb" or not account.initial_sync_completed_at or
            not account.token_ciphertext or not re.fullmatch(r"[a-f0-9]{64}", account.external_store_identity or "") or
            settings.SAAS_WB_READ_ONLY or not guard_is_permitted(account)):
        return False
    policy = OwnerOperationsSettings.runtime()
    if not policy or not policy.guard_checks_enabled:
        return False
    try:
        token = token if token is not None else decrypt_token(account.token_ciphertext)
        info = get_token_permissions(token)
        expiry = get_token_expiry(token)
        return bool(wb_identity(token) == account.external_store_identity and
                    info and info["token_type"] in ("base","service") and info["access"] == "Чтение и запись" and
                    "Цены и скидки" in info["categories"] and
                    (expiry is None or expiry > timezone.now()))
    except (ValueError, TypeError):
        return False


def active_edit(account):
    return WBManualPriceEdit.objects.filter(account=account, state__in=WB_MANUAL_EDIT_ACTIVE).first()


def _positive_integer(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value() or not 1 <= number <= MAX_PRICE:
            raise ValueError
        return int(number)
    except (InvalidOperation, ValueError, TypeError):
        raise EditError("У товара нет подтверждённой целой цены в рублях.") from None


def _local_row(product, price, discount):
    if product.currency != "RUB":
        raise EditError("Ручное изменение пока доступно для цен в рублях.")
    old_price = _positive_integer(product.price)
    old_discount = product.current_discount
    target_price = old_price if price is None else price
    target_discount = old_discount if discount is None else discount
    if not 0 <= target_discount <= 99 or target_discount > product.allowed_discount:
        raise EditError(f"WB {product.nm_id}: скидка превышает ваш предел {product.allowed_discount}%. Сначала измените правило.")
    if not target_meets_floor(target_price,target_discount,product.price_floor_rub):
        raise EditError(f"WB {product.nm_id}: цена со скидкой ниже установленного минимума {product.price_floor_rub} ₽.")
    if (target_price, target_discount) == (old_price, old_discount):
        return None
    row = {"nmID": product.nm_id, "before_price": old_price,
           "before_discount": old_discount, "limit": product.allowed_discount, "floor": product.price_floor_rub,
           "target_price": target_price, "target_discount": target_discount}
    if target_price != old_price:
        row["price"] = target_price
    if target_discount != old_discount:
        row["discount"] = target_discount
    return row


def payload_rows(rows):
    return normalize_price_operation([{key: row[key] for key in ("nmID", "price", "discount","sizeID","clubDiscount","promotionID") if key in row}
                                     for row in rows])[1]


def prepare_preview(account, ids, price, discount, *, agent_action=None):
    if not can_edit(account) or wb_write_journal.has_hold(scope_for(account)):
        raise EditError("Изменение цен WB сейчас недоступно.")
    if active_edit(account):
        raise EditError("Сначала завершите текущую операцию с ценами.")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or
            any(type(nm) is not int or not 1 <= nm < 2**63 for nm in ids) or len(set(ids)) != len(ids)):
        raise EditError("Выберите от 1 до 1000 товаров.")
    if price is None and discount is None:
        raise EditError("Введите новую цену или скидку.")
    products = {p.nm_id: p for p in Product.objects.filter(account=account, active=True, nm_id__in=ids).select_related("account")}
    if set(products) != set(ids):
        raise EditError("Некоторые выбранные товары недоступны.")
    rows = [row for nm in ids if (row := _local_row(products[nm], price, discount)) is not None]
    if not rows:
        raise EditError("У выбранных товаров нет изменений.")
    return _signed_preview(account,rows,products,agent_action=agent_action)


def prepare_special_preview(account,nm,kind,value,size_id=None):
    if not can_edit(account) or wb_write_journal.has_hold(scope_for(account)) or active_edit(account):
        raise EditError("Изменение цен WB сейчас недоступно.")
    product=Product.objects.filter(account=account,active=True,nm_id=nm).select_related("account").first()
    if not product:
        raise EditError("Товар недоступен.")
    row=make_special_row(product,kind,value,size_id)
    return _signed_preview(account,[row],{nm:product})


def _signed_preview(account,rows,products,*,agent_action=None):
    payload_rows(rows)
    preview={"id": str(uuid4()), "account": account.pk, "user": account.user_id,
        "rules": account.rules_version, "credential": credential_digest(account), "rows": rows}
    if agent_action is not None:
        preview["agent_action"]=agent_action
    token = signing.dumps(preview, salt=SALT, compress=True)
    return token, [dict(row, title=products[row["nmID"]].title or products[row["nmID"]].vendor_code,
        estimated=Decimal(row["target_price"]*(100-row["target_discount"]))/100) for row in rows]


def _check_local(account, rows, *, check_baseline=False):
    products = {p.nm_id: p for p in Product.objects.filter(account=account, active=True,
        nm_id__in=[row["nmID"] for row in rows]).select_related("account")}
    if len(products) != len(rows):
        raise EditError("Состав товаров изменился. Подтвердите заново.")
    for row in rows:
        product = products[row["nmID"]]
        if (product.currency != "RUB" or
                product.allowed_discount != row["limit"] or row["target_discount"] > product.allowed_discount or
                product.price_floor_rub != row.get("floor") or not target_meets_floor(
                    row["target_price"],row["target_discount"],product.price_floor_rub)):
            raise EditError(f"WB {product.nm_id}: правило изменилось. Подтвердите заново.")
        if row.get("edit_kind")=="promotion":
            from .wb_promotion_edits import check_promotion_rule
            check_promotion_rule(product,row)
        if check_baseline:
            try:
                price,discount,club = special_baseline(product,row) if row.get("edit_kind") in ("size","club") else (
                    _positive_integer(product.price),product.current_discount,None)
                if price!=row["before_price"] or discount!=row["before_discount"] or (
                        row.get("edit_kind")=="club" and club!=row["before_clubDiscount"]):
                    raise ValueError("changed")
            except ValueError:
                raise EditError(f"WB {product.nm_id}: цена, скидка или правило изменились. Подтвердите заново.") from None


def confirm_preview(account, signed, schedule, *, agent_proposal_id=None):
    try:
        preview = signing.loads(signed, salt=SALT, max_age=PREVIEW_SECONDS)
        job_id = UUID(preview["id"])
    except (signing.BadSignature, ValueError, KeyError, TypeError):
        raise EditError("Подтверждение устарело. Создайте новое.") from None
    if preview["account"] != account.pk or preview["user"] != account.user_id:
        raise EditError("Подтверждение относится к другому магазину.")
    with transaction.atomic():
        lock_customer(account.user_id)
        current = GuardAccount.objects.select_for_update().get(pk=account.pk, user_id=account.user_id, marketplace="wb")
        from .models import SmartActionProposal
        agent = SmartActionProposal.objects.filter(pk=job_id, account=current).first()
        existing = WBManualPriceEdit.objects.filter(pk=job_id, account=current).first()
        agent_marked=bool(preview.get("agent_action") or any("smart_promo_economics" in row for row in preview["rows"])
                          or (existing and existing.agent_origin))
        if agent is not None or agent_proposal_id is not None or agent_marked:
            if (agent is None or agent_proposal_id != job_id or agent.approved_at is None
                    or (preview.get("agent_action") and preview["agent_action"] != agent.action)):
                raise EditError("Подтвердите предложение в интерфейсе агента.")
            from .agent_actions import assert_agent_job_allowed
            assert_agent_job_allowed(current, job_id, rows=preview["rows"],agent_origin=True)
        if existing:
            return existing, False
        if (not can_edit(current) or wb_write_journal.has_hold(scope_for(current)) or
                current.rules_version != preview["rules"] or credential_digest(current) != preview["credential"]):
            raise EditError("Подключение или правила изменились. Подтвердите заново.")
        if active_edit(current):
            raise EditError("Сначала завершите текущую операцию с ценами.")
        rows = preview["rows"]
        payload_rows(rows)
        _check_local(current, rows)
        if rows[0].get("edit_kind")=="promotion":
            from .wb_promotion_edits import assert_promotion_access
            assert_promotion_access(current,rows)
        now = timezone.now()
        job = WBManualPriceEdit.objects.create(pk=job_id, account=current, rows=rows,
            agent_origin=agent is not None,rules_version=current.rules_version, credential_digest=credential_digest(current),
            expires_at=now+JOB_AGE, message="Ожидает проверки актуальных цен WB.")
        current.check_requested = True
        current.next_check_at = schedule(current, now)
        current.save(update_fields=["check_requested","next_check_at"])
        return job, True


def cancel_edit(account, job_id):
    with transaction.atomic():
        GuardAccount.objects.select_for_update().get(pk=account.pk, user_id=account.user_id, marketplace="wb")
        job = WBManualPriceEdit.objects.select_for_update().filter(pk=job_id, account=account).first()
        if not job or job.state not in ("queued","ready","conflict"):
            raise EditError("Отменить можно только ещё не отправленную операцию.")
        _set(job, "cancelled", "Отменено продавцом до отправки.")


def _set(job, state, message, **fields):
    job.state, job.message = state, message[:240]
    for key, value in fields.items():
        setattr(job, key, value)
    job.save(update_fields=["state","message","updated_at",*fields])


def _provider_facts(raw, ids):
    """Do not infer a uniform base price from first size or missing flags."""
    found = {}
    seen = set()
    for item in raw:
        nm = item.get("nmID")
        if type(nm) is not int or nm not in ids or nm in seen:
            raise WBApiError("WB вернул неоднозначный состав выбранных товаров.")
        seen.add(nm)
        if item.get("currencyIsoCode4217") != "RUB" or item.get("editableSizePrice") is not False:
            continue
        discount = item.get("discount")
        sizes = item.get("sizes")
        if type(discount) is not int or not 0 <= discount <= 100 or not isinstance(sizes, list) or not sizes:
            continue
        try:
            prices = {_positive_integer(size["price"]) for size in sizes if isinstance(size, dict)}
            # Reject missing/malformed size data, not merely a different price.
            if len(prices) != 1 or any(not isinstance(size, dict) or "price" not in size for size in sizes):
                continue
            discounted = Decimal(str(sizes[0]["discountedPrice"]))
            if not discounted.is_finite() or not 0 <= discounted < Decimal("1000000000000"):
                continue
        except (EditError, KeyError, TypeError, InvalidOperation, ValueError):
            continue
        found[nm] = (prices.pop(), discount, discounted.quantize(Decimal("0.01")), snapshot_price_facts(item))
    return found


def _assert_current(account, job, *, token):
    from .agent_actions import assert_agent_job_allowed
    assert_agent_job_allowed(account, job.pk, rows=job.rows,agent_origin=job.agent_origin)
    if (not can_edit(account, token=token) or account.rules_version != job.rules_version or
            credential_digest(account) != job.credential_digest or timezone.now() >= job.expires_at):
        raise EditError("Доступ, ключ или правила изменились либо подтверждение истекло.")
    _check_local(account, job.rows)


def _read_job_facts(client,rows):
    if rows[0].get("edit_kind"):
        if len(rows)!=1:
            raise EditError("Некорректный набор специализированных изменений.")
        return read_special(client,rows[0])
    ids=[row["nmID"] for row in rows]
    return _provider_facts(client.get_products_by_ids(ids),ids)


def _persist_observed(account, facts):
    now = timezone.now()
    for nm, fact in facts.items():
        price,discount,discounted,snapshot=fact[:4]
        if snapshot.get("editable_size"):
            # The legacy catalog display is explicitly the first observed
            # size, never substitute the selected size into that field.
            price=snapshot["sizes"][0]["price"]
            discounted=snapshot["sizes"][0]["discounted"]
        Product.objects.filter(account=account,nm_id=nm,active=True).update(price=price,
            current_discount=discount,discounted_price=discounted,wb_price_facts=snapshot,checked_at=now)


def resolve_conflict(account, job_id, version, choices, schedule):
    """Explicit, versioned choice. Re-read WB before any outbound write."""
    with transaction.atomic():
        lock_customer(account.user_id)
        current=GuardAccount.objects.select_for_update().get(pk=account.pk,user_id=account.user_id,marketplace="wb")
        job=WBManualPriceEdit.objects.select_for_update().filter(pk=job_id,account=current,state="conflict").first()
        if job is None or not job.conflicts or job.conflicts["version"] != version:
            raise EditError("Список конфликтов изменился. Откройте актуальный список.")
        if (not can_edit(current) or wb_write_journal.has_hold(scope_for(current)) or
                current.rules_version != job.rules_version or credential_digest(current) != job.credential_digest):
            raise EditError("Доступ или правила изменились. Отмените операцию и подтвердите заново.")
        from .agent_actions import assert_agent_job_allowed
        assert_agent_job_allowed(current, job.pk, rows=job.rows,agent_origin=job.agent_origin)
        _check_local(current,job.rows)
        expected = {item["key"] for item in job.conflicts["items"]}
        if not isinstance(choices,dict) or set(choices) != expected or any(v not in ("wb","nosale") for v in choices.values()):
            raise EditError("Выберите значение для каждого конфликта.")
        observed={int(nm):value for nm,value in job.conflicts["observations"].items()}
        rows,_=rebase_rows(job.rows,observed,choices)
        validate_rebased(rows)
        GuardEvent.objects.create(account=current,kind="rule",message=f"Разрешены конфликты цен и скидок: {len(choices)}.",
            details={"manual":True,"job_id":str(job.pk),"choices":choices,"version":version})
        # A WB choice is not a permanent local desired value. Only remaining
        # explicit NoSale changes can be sent, after a new provider read.
        if rows:
            payload_rows(rows)
            _set(job,"queued","Выбор сохранён. Повторно проверяем цены WB.",rows=rows,
                conflicts=None,observed_at=None,expires_at=timezone.now()+JOB_AGE)
        else:
            _set(job,"confirmed","Выбраны значения WB. Изменения не отправлялись.",conflicts=None)
        current.check_requested=True
        current.next_check_at=schedule(current,timezone.now())
        current.save(update_fields=["check_requested","next_check_at"])


def _details(job):
    return [dict(nm_id=row["nmID"], manual=True, price_before=row["before_price"],
        price_after=row["target_price"], before=row["before_discount"], after=row["target_discount"],
        edit_kind=row.get("edit_kind","ordinary"),size_id=row.get("sizeID"),
        club_before=row.get("before_clubDiscount"),club_after=row.get("target_clubDiscount"),
        **({"promotion_id":row["promotionID"],"promotion_price":row["promotion_plan"]}
            if row.get("edit_kind")=="promotion" else {}))
        for row in job.rows]


def publish_upload(account, job, upload_id):
    """Publish job and provider receipt together; journal ack shares transaction."""
    try:
        with transaction.atomic():
            current = GuardAccount.objects.select_for_update().get(pk=account.pk, user_id=account.user_id,
                marketplace="wb", external_store_identity=account.external_store_identity)
            locked = WBManualPriceEdit.objects.select_for_update().get(pk=job.pk, account=current, state="sending",
                send_id=job.send_id)
            upload, created = Upload.objects.get_or_create(account=current, upload_id=upload_id, defaults={
                "status":"pending", "product_ids":[row["nmID"] for row in locked.rows],
                "corrected_count":0, "change_details":_details(locked), "manual_price_edit":True,
            })
            if not created and locked.rows[0].get("edit_kind")=="promotion" and (
                    not upload.manual_price_edit or upload.product_ids!=[row["nmID"] for row in locked.rows]
                    or upload.change_details!=_details(locked)):
                raise wb_write_journal.JournalBlocked(wb_write_journal.HOLD_MESSAGE)
            if not created and upload.status == "unknown":
                upload.status, upload.wb_status_source = "pending", "history"
                upload.save(update_fields=["status","wb_status_source"])
            _set(locked, "submitted", "WB принял загрузку. Ожидается обработка.", upload_id=upload_id,verification=None)
            wb_write_journal.acknowledge(scope_for(current), upload_id)
            # A prior partially read scan cannot verify a new manual price.
            WBInventoryScan.objects.filter(account=current).delete()
            GuardEvent.objects.create(account=current, kind="submitted",
                message=f"Ручное изменение цен и скидок отправлено в WB: {len(locked.rows)} товаров.",
                details={"manual":True, "upload_id":upload_id,"changes":_details(locked)})
    except (DatabaseError, WBManualPriceEdit.DoesNotExist, GuardAccount.DoesNotExist, wb_write_journal.JournalBlocked):
        raise WBWriteUncertain(wb_write_journal.HOLD_MESSAGE) from None


def recover_manual(account, journal, entries):
    """Called under existing journal/account locks; no network or replay."""
    job = WBManualPriceEdit.objects.select_for_update().filter(account=account, send_id=journal.operation).first()
    if job is None:
        return False
    if job.state != "sending" or payload_rows(job.rows) != entries:
        raise wb_write_journal.JournalBlocked(wb_write_journal.HOLD_MESSAGE)
    publish_upload(account, job, journal.upload_id)
    account.check_requested = True
    account.save(update_fields=["check_requested"])
    return True


def process_manual(account, client, *, token):
    """One leased phase. Existing auto corrections and pending uploads go first."""
    job = active_edit(account)
    if not job or job.state == "conflict":
        # Waiting for the seller must not pause automatic discount protection
        # or keep a disabled guard in an endless urgent scheduling loop.
        return None
    # Already sent/recovery phases retain the base budget; never abandon
    # readback or a durable write fence to make room for a new optional job.
    from .models import SmartActionProposal
    smart_job=job.state in ("queued","ready") and (
        job.agent_origin or SmartActionProposal.objects.filter(pk=job.pk,account=account).exists()
        or any(isinstance(row,dict) and "smart_promo_economics" in row for row in job.rows))
    if smart_job:
        try:
            with optional_work():
                return _process_manual_phase(account,client,job,token=token)
        except WBProtectionBudgetDeferred:
            # WBClient only emits this before network and releases unsent
            # journal; send phase resets sending -> queued before re-raising.
            # Do not let a repeatedly denied Smart job starve the base scheduler.
            WBManualPriceEdit.objects.filter(pk=job.pk,account=account,state__in=("queued","ready")).update(
                state="failed",message="Недостаточно бюджета Smart; резерв базовых операций сохранён.",
                updated_at=timezone.now())
            return None
    return _process_manual_phase(account,client,job,token=token)


def _process_manual_phase(account,client,job,*,token):
    if job.state == "sending":
        # The journal is recovered/held before this function. Without it, a
        # crash before admission or a definite rejection cannot be replayed.
        _set(job, "unknown", "Операция прервана. Проверьте фактические цены перед новым изменением.")
        return "manual_edit_done"
    if job.rows and job.rows[0].get("edit_kind")=="promotion":
        from .wb_promotion_edits import process_promotion
        return process_promotion(account,client,job,token)
    if job.state == "submitted":
        if credential_digest(account) != job.credential_digest:
            _set(job, "unknown", "Ключ изменён. Проверьте фактические цены; повторной отправки не будет.")
            return "manual_edit_done"
        upload = Upload.objects.filter(account=account, upload_id=job.upload_id).first()
        if not upload or upload.status == "unknown":
            _set(job, "unknown", "Исход загрузки WB неизвестен. Повторной отправки не будет.")
            return "manual_edit_done"
        if upload.status == "pending":
            return "manual_edit_pending"
        ids = [row["nmID"] for row in job.rows]
        facts = _read_job_facts(client,job.rows)
        with transaction.atomic():
            current = GuardAccount.objects.select_for_update().get(pk=account.pk)
            locked = WBManualPriceEdit.objects.select_for_update().get(pk=job.pk)
            if credential_digest(current) != job.credential_digest or not guard_is_permitted(current):
                _set(locked, "unknown", "Доступ изменился во время проверки.")
                return "manual_edit_done"
            results = []
            for row in locked.rows:
                nm = row["nmID"]
                fact = facts.get(nm)
                matched = matches_target(row,fact)
                results.append({"nm_id":nm, "matched":matched, "price":fact[0] if fact else None,
                    "discount":fact[1] if fact else None,"size_id":row.get("sizeID"),
                    "club_discount":fact[4] if fact and row.get("edit_kind")=="club" else None})
            _persist_observed(current,facts)
            count = sum(row["matched"] for row in results)
            if upload.status == "success" and count == len(results):
                state, message, kind = "confirmed", f"WB подтвердил фактические цены и скидки: {count} товаров.", "confirmed"
            else:
                known = all(row["price"] is not None for row in results)
                state = "partial" if count else "failed" if known and upload.status == "failed" else "unknown"
                message = f"Совпали с запрошенными: {count} из {len(results)}. Остальные изменения не подтверждены."
                kind = "upload_error"
            _set(locked, state, message, results=results)
            GuardEvent.objects.create(account=current,kind=kind,message=message,
                details={"manual":True,"upload_id":job.upload_id,"changes":_details(locked)})
            for result in results:
                message=(f"Проверка ручного изменения: {result['price']} ₽, скидка {result['discount']}%."
                         if result["price"] is not None else "WB не подтвердил фактическую цену.")
                if result["size_id"]:
                    message+=f" Размер WB {result['size_id']}."
                if result["club_discount"] is not None:
                    message+=f" WB Клуб {result['club_discount']}%."
                GuardEvent.objects.create(account=current,nm_id=result["nm_id"],kind="price_changed",message=message)
        return "manual_edit_done"
    # Check before reading or writing. A changed rule requires new consent.
    try:
        _assert_current(account, job, token=token)
    except EditError as error:
        WBManualPriceEdit.objects.filter(pk=job.pk,state=job.state).update(
            state="failed",message=str(error)[:240],updated_at=timezone.now())
        return "manual_edit_done"
    if job.state == "ready" and (job.observed_at is None or timezone.now()-job.observed_at >= OBSERVATION_AGE):
        WBManualPriceEdit.objects.filter(pk=job.pk,state="ready").update(
            state="queued",message="Нужна повторная проверка актуальных цен WB.",observed_at=None,updated_at=timezone.now())
        return "manual_edit_pending"
    if job.state == "queued":
        ids = [row["nmID"] for row in job.rows]
        facts = _read_job_facts(client,job.rows)
        with transaction.atomic():
            current = GuardAccount.objects.select_for_update().get(pk=account.pk)
            locked = WBManualPriceEdit.objects.select_for_update().get(pk=job.pk)
            if locked.state != "queued":
                return "manual_edit_done"
            try:
                _assert_current(current, locked, token=token)
                if set(facts) != set(ids):
                    raise EditError("WB не подтвердил обычные цены всех выбранных товаров. Проверьте размеры и валюту.")
                observations={row["nmID"]:observation(row,facts[row["nmID"]]) for row in locked.rows}
                rows, conflicts = rebase_rows(locked.rows,observations)
                if not conflicts:
                    validate_rebased(rows)
            except ValueError as error:
                _set(locked, "failed", str(error))
                return "manual_edit_done"
            _persist_observed(current,facts)
            if conflicts:
                _set(locked,"conflict",f"Конфликты: {len(conflicts)}. Выберите значения WB или NoSale.",
                    conflicts={"version":str(uuid4()),"items":conflicts,
                               "observations":{str(nm):value for nm,value in observations.items()}})
                return "manual_edit_done"
            if not rows:
                _set(locked,"confirmed","Цены WB уже совпадают. Изменения не отправлялись.")
                return "manual_edit_done"
            payload_rows(rows)
            _set(locked, "ready", "Цены проверены. Ожидается разрешённое окно отправки.",
                 rows=rows, observed_at=timezone.now())
        return "manual_edit_pending"
    with transaction.atomic():
        lock_customer(account.user_id)
        current = GuardAccount.objects.select_for_update().get(pk=account.pk)
        locked = WBManualPriceEdit.objects.select_for_update().get(pk=job.pk)
        if locked.state != "ready":
            return "manual_edit_done"
        try:
            _assert_current(current, locked, token=token)
        except EditError as error:
            _set(locked, "failed", str(error))
            return "manual_edit_done"
        try:
            _check_local(current,locked.rows,check_baseline=True)
        except EditError:
            _set(locked,"queued","Данные изменились. Повторно проверяем WB.",observed_at=None)
            return "manual_edit_pending"
        if locked.observed_at is None or timezone.now()-locked.observed_at >= OBSERVATION_AGE:
            _set(locked,"queued","Нужна повторная проверка актуальных цен WB.",observed_at=None)
            return "manual_edit_pending"
        send_id = uuid4()
        _set(locked, "sending", "Отправка WB. Результат ещё не подтверждён.", send_id=send_id)
    try:
        upload_id = client.submit_price_changes(payload_rows(locked.rows), request_id=send_id)
        publish_upload(account, locked, upload_id)
    except WBWriteUncertain:
        # Keep send_id; the journal may already contain the actual upload ID.
        raise
    except (WBLocalRateDeferred, WBBudgetDeferred) as error:
        WBManualPriceEdit.objects.filter(pk=job.pk,state="sending",send_id=send_id).update(
            state="queued",send_id=None,observed_at=None,message="Ожидается разрешённое окно API.",updated_at=timezone.now())
        raise
    except WBApiError as error:
        if error.status in wb_write_journal.DEFINITE_REJECTIONS:
            if error.status == 429:
                WBManualPriceEdit.objects.filter(pk=job.pk,state="sending",send_id=send_id).update(
                    state="queued",send_id=None,observed_at=None,message="WB ограничил частоту запросов.",updated_at=timezone.now())
                raise
            WBManualPriceEdit.objects.filter(pk=job.pk,state="sending",send_id=send_id).update(
                state="failed",message=f"WB отклонил изменение (HTTP {error.status}).",updated_at=timezone.now())
            return "manual_edit_done"
        raise
    return "manual_edit_pending"
