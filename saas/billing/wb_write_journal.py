"""Durable write fence for WB discounts, independent of seller transactions."""
import re
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from .api_usage import db_alias
from .models import WBWriteJournal


HOLD_MESSAGE = (
    "Исход отправки скидок WB не подтверждён. Автоматические изменения "
    "приостановлены до проверки операции; защита не подтверждена."
)
DEFINITE_REJECTIONS = frozenset({400, 401, 402, 403, 429})


class JournalBlocked(RuntimeError):
    pass


def _identity(scope):
    identity = scope.provider_identity if scope else None
    return identity if isinstance(identity, str) and re.fullmatch(r"[a-f0-9]{64}", identity) else None


def _matches(row, scope):
    return row.customer_id == scope.customer_id and row.store_id == scope.store_id


def begin(scope, operation, body, *, path="/api/v2/upload/task"):
    """Before any network write; atomic insert also fences parallel callers."""
    key = _identity(scope)
    if not key:
        if not settings.MARKETPLACE_API_REQUIRE_SCOPE:
            # Explicitly unscoped synthetic transport fixtures only.
            return None
        raise JournalBlocked("Для изменения скидок подтвердите идентификатор магазина WB заново.")
    if not scope.customer_id or not scope.store_id:
        raise JournalBlocked("Не подтверждён владелец операции WB.")
    from guard.wb_price_edits import normalize_price_operation, ORDINARY_PATH
    try:
        selected,entries = normalize_price_operation(body.get("data") if isinstance(body, dict) else None,path=path)
    except ValueError as error:
        raise JournalBlocked(str(error)) from None
    # Preserve the old discount-only representation for existing guard
    # operations. Price writes retain every explicit field for recovery.
    changes = [[item["nmID"], item["discount"]] if selected==ORDINARY_PATH and "price" not in item else item
               for item in entries]
    try:
        with transaction.atomic(using=db_alias()):
            row, created = WBWriteJournal.objects.using(db_alias()).get_or_create(
                key=key, defaults=dict(operation=operation, customer_id=scope.customer_id,
                    store_id=scope.store_id, changes=changes),
            )
            if not created:
                raise JournalBlocked(HOLD_MESSAGE)
    except DatabaseError:
        raise JournalBlocked("Не удалось сохранить намерение записи WB; запрос не отправлен.") from None
    return row


def valid_upload_id(value):
    return type(value) is int and 0 < value <= 2**63-1


def accepted(row, upload_id):
    if not valid_upload_id(upload_id):
        raise JournalBlocked(HOLD_MESSAGE)
    if row is None:
        return
    try:
        updated = WBWriteJournal.objects.using(db_alias()).filter(
            key=row.pk, operation=row.operation, upload_id__isnull=True,
        ).update(upload_id=upload_id)
        if updated != 1:
            raise JournalBlocked(HOLD_MESSAGE)
    except DatabaseError:
        raise JournalBlocked(HOLD_MESSAGE) from None


def rejected(row):
    """Only when no request was sent or WB definitely rejected it."""
    if row is None:
        return
    try:
        count, _ = WBWriteJournal.objects.using(db_alias()).filter(
            key=row.pk, operation=row.operation, upload_id__isnull=True,
        ).delete()
        if count != 1:
            raise JournalBlocked(HOLD_MESSAGE)
    except DatabaseError:
        raise JournalBlocked(HOLD_MESSAGE) from None


def preserve_rate_pause(account, reason, now):
    """Keep the legacy scheduler's WB 429 marker until its window ends."""
    if ("429" in account.last_error and account.next_check_at > now and
            "429" not in reason):
        return reason + " Действует ранее установленная пауза WB (HTTP 429)."
    return reason


def has_hold(scope):
    key = _identity(scope)
    return bool(key and WBWriteJournal.objects.filter(key=key).exists())


def recover(account):
    """Recover a known upload ID after a process died before saving Upload.

    The default DB transaction atomically publishes local evidence and clears
    the journal. An unknown ID or a different tenant never becomes success.
    """
    from guard.models import GuardAccount, GuardEvent, Upload, WBInventoryScan
    from .api_usage import scope_for
    scope = scope_for(account)
    key = _identity(scope)
    if not key or not WBWriteJournal.objects.filter(key=key).exists():
        return False
    with transaction.atomic():
        current = GuardAccount.objects.select_for_update().filter(
            pk=account.pk, user_id=scope.customer_id, marketplace="wb",
            external_store_identity=key,
        ).first()
        if current is None:
            raise JournalBlocked(HOLD_MESSAGE)
        row = WBWriteJournal.objects.select_for_update().filter(key=key).first()
        if row is None:
            return False
        if not _matches(row, scope) or not valid_upload_id(row.upload_id):
            raise JournalBlocked(HOLD_MESSAGE)
        from guard.wb_price_edits import normalize_price_operation, ORDINARY_PATH
        try:
            if not isinstance(row.changes, list):
                raise ValueError("Invalid WB journal")
            path,entries = normalize_price_operation([
                {"nmID": item[0], "discount": item[1]}
                if isinstance(item, list) and len(item) == 2 else item
                for item in row.changes
            ])
        except ValueError:
            raise JournalBlocked(HOLD_MESSAGE) from None
        from guard.manual_price_edits import recover_manual
        if recover_manual(current, row, entries):
            return True
        if path != ORDINARY_PATH:
            # Specialized writes must recover their exact originating
            # confirmed job, not be misclassified as automatic discounts.
            raise JournalBlocked(HOLD_MESSAGE)
        details = []
        for entry in entries:
            detail = {"nm_id": entry["nmID"]}
            if "discount" in entry:
                detail["after"] = entry["discount"]
            if "price" in entry:
                detail["price_after"] = entry["price"]
            details.append(detail)
        upload, created = Upload.objects.get_or_create(account=current, upload_id=row.upload_id, defaults={
            "status": "pending", "product_ids": [item["nmID"] for item in entries],
            "corrected_count": sum("price" not in item for item in entries),
            "change_details": details,
        })
        if not created and upload.status == "unknown":
            # A replacement credential for the same verified store may
            # again check the known provider ID; no success is inferred.
            upload.status = "pending"
            upload.wb_status_source = "history"
            upload.save(update_fields=["status", "wb_status_source"])
        GuardEvent.objects.create(account=current, kind="submitted",
            message="Восстановлен ID загрузки WB. Требуется проверка статуса площадки.",
            details={"upload_id": row.upload_id})
        current.basic_staged_changes = []
        current.basic_staged_rules_version = 0
        current.check_requested = True
        current.save(update_fields=["basic_staged_changes", "basic_staged_rules_version", "check_requested"])
        WBInventoryScan.objects.filter(account=current).delete()
        row.delete()
    return True


def acknowledge(scope, upload_id):
    """Called in the same default transaction as the local Upload write."""
    key = _identity(scope)
    if not key:
        return
    row = WBWriteJournal.objects.select_for_update().filter(key=key).first()
    if row is None:
        return
    if not _matches(row, scope) or row.upload_id != upload_id:
        raise JournalBlocked(HOLD_MESSAGE)
    row.delete()


def review_release(operation, *, audit):
    """Explicit owner attestation, not provider proof or automatic retry.

    The UI requires confirmation that no unresolved WB write remains. Never
    clear a current worker's operation or reuse its stale price observations.
    """
    from guard.models import GuardAccount, GuardEvent, WBInventoryScan
    try:
        operation = UUID(operation)
    except (ValueError, TypeError, AttributeError):
        raise JournalBlocked("Некорректный идентификатор операции.") from None
    with transaction.atomic():
        candidate = WBWriteJournal.objects.filter(operation=operation).first()
        if candidate is None:
            raise JournalBlocked("Операция уже обработана.")
        current = GuardAccount.objects.select_for_update().filter(
            marketplace="wb", external_store_identity=candidate.key,
        ).first()
        row = WBWriteJournal.objects.select_for_update().filter(operation=operation).first()
        now = timezone.now()
        if row is None or row.created_at > now-timedelta(minutes=15) or (
                current and current.lock_until and current.lock_until > now):
            raise JournalBlocked("Операция ещё может выполняться; повторите проверку позже.")
        if current:
            current.basic_staged_changes = []
            current.basic_staged_rules_version = 0
            current.check_requested = bool(current.token_ciphertext)
            current.rules_version += 1
            current.last_error = preserve_rate_pause(current,
                "Владелец проверил неопределённую запись WB. Требуется свежее чтение цен.", now)
            # Do not shorten any previously scheduled provider cooldown.
            current.save(update_fields=["basic_staged_changes", "basic_staged_rules_version",
                "check_requested", "rules_version", "last_error"])
            WBInventoryScan.objects.filter(account=current).delete()
            GuardEvent.objects.create(account=current, kind="paused", message=current.last_error)
        audit(row)
        row.delete()
