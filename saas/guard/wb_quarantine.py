"""Read-only WB price quarantine within the existing account worker lease.

An explicit sync requests a traversal. Price protection, staged writes and
manual edits retain priority. A complete price scan must occur between
quarantine pages. The previous complete observation remains visible while
refreshing or after failure. Never write Product prices from rejected values.
"""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

from django.db import transaction
from django.utils import timezone
from billing.access import guard_is_permitted
from .models import GuardAccount, WBQuarantineSnapshot
from .wb import WBApiError, WBLocalRateDeferred, WBBudgetDeferred, get_token_permissions
from .wb_price_floor import money

PAGE_SIZE=1000
MAX_ROWS=10000
REFRESH_COOLDOWN=timedelta(minutes=65)
MAX_SCAN_AGE=timedelta(days=2)


def digest(account):
    return sha256(account.token_ciphertext.encode()).hexdigest()


def request_quarantine(account, *, now=None):
    """Caller holds the account row lock and has checked entitlement."""
    if not guard_is_permitted(account) or not account.initial_sync_completed_at:
        return False
    now=now or timezone.now()
    fingerprint=digest(account)
    snap,_=WBQuarantineSnapshot.objects.select_for_update().get_or_create(
        account=account,defaults={"credential_digest":fingerprint})
    if snap.credential_digest!=fingerprint:
        snap.credential_digest=fingerprint
        snap.rows=[]
        snap.fetched_at=None
        snap.requested_at=None
        snap.attempted_at=None
        snap.next_request_at=None
    if snap.requested_at or (snap.next_request_at and snap.next_request_at>now):
        return False
    snap.requested_at=now
    snap.staged_rows=[]
    snap.next_offset=0
    snap.last_error=""
    snap.save()
    return True


def visible_snapshot(account):
    return WBQuarantineSnapshot.objects.filter(account=account,credential_digest=digest(account)).first()


def quarantine_pending(account):
    return WBQuarantineSnapshot.objects.filter(account=account,credential_digest=digest(account),
        requested_at__isnull=False).exists()


def _normalize(rows):
    result=[]
    seen=set()
    for row in rows:
        nm=row.get("nmID")
        currency=row.get("currencyIsoCode4217")
        old,new=money(row.get("oldPrice")),money(row.get("newPrice"))
        old_discount,new_discount=row.get("oldDiscount"),row.get("newDiscount")
        if (type(nm) is not int or not 0<nm<2**63 or nm in seen or
                row.get("sizeID") is not None or not isinstance(currency,str) or len(currency)!=3 or
                old is None or old<=0 or new is None or new<=0 or
                any(type(v) is not int or not 0<=v<=100 for v in (old_discount,new_discount))):
            raise WBApiError("WB вернул неоднозначные сведения о карантине.")
        seen.add(nm)
        result.append({"nm_id":nm,"currency":currency,
            "old_price":str(old),"new_price":str(new),"old_discount":old_discount,
            "new_discount":new_discount,
            "old_net":str((old*Decimal(100-old_discount)/100).quantize(Decimal("0.01"))),
            "new_net":str((new*Decimal(100-new_discount)/100).quantize(Decimal("0.01")))})
    return result


def advance_quarantine(account,client,token,*,now=None):
    """None means yield to normal inventory. Otherwise exactly one GET."""
    now=now or timezone.now()
    snap=visible_snapshot(account)
    if not snap:
        WBQuarantineSnapshot.objects.filter(account=account,requested_at__isnull=False).exclude(
            credential_digest=digest(account)).update(requested_at=None,staged_rows=[],next_offset=0)
        return None
    if not snap.requested_at or not guard_is_permitted(account):
        return None
    if not account.initial_sync_completed_at:
        return None
    # Always finish a normal price pass after a sync request and after
    # each quarantine page; do not starve the protective price monitor.
    if not account.last_check_at or account.last_check_at<max(
            snap.requested_at,snap.attempted_at or snap.requested_at):
        return None
    if (account.apply_all_requested or account.apply_requested_ids or account.basic_staged_changes or
            (snap.next_request_at and snap.next_request_at>now)):
        return None
    permission=get_token_permissions(token)
    if not permission or "Цены и скидки" not in permission["categories"]:
        WBQuarantineSnapshot.objects.filter(pk=snap.pk,requested_at=snap.requested_at).update(
            requested_at=None,last_error="Токену нужна категория «Цены и скидки».")
        return "quarantine_done"
    if now-snap.requested_at>MAX_SCAN_AGE:
        WBQuarantineSnapshot.objects.filter(pk=snap.pk,requested_at=snap.requested_at).update(
            requested_at=None,staged_rows=[],next_offset=0,last_error="Проход карантина устарел. Повторите синхронизацию.")
        return "quarantine_done"
    error=""
    defer=None
    normalized=None
    continuation=None
    try:
        page,continuation=client.get_quarantine_page(snap.next_offset)
        if (not isinstance(page,list) or len(page)>PAGE_SIZE or
                continuation!=(snap.next_offset+PAGE_SIZE if len(page)==PAGE_SIZE else None)):
            raise WBApiError("Неполная страница карантина WB.")
        normalized=_normalize(page)
        previous={row["nm_id"] for row in snap.staged_rows}
        if previous.intersection(row["nm_id"] for row in normalized):
            raise WBApiError("Список карантина изменился во время постраничного чтения.")
        if len(previous)+len(normalized)>MAX_ROWS or (continuation is not None and continuation>=MAX_ROWS):
            raise WBApiError("Карантин превышает безопасный предел одного прохода.")
    except (WBLocalRateDeferred,WBBudgetDeferred) as exc:
        defer=exc
        error="Ожидаем разрешённого окна API WB."
    except WBApiError as exc:
        if exc.status==429:
            defer=exc
            error="WB ограничил частоту запросов карантина."
        else:
            error="Карантин WB не обновлён. Последние подтверждённые данные сохранены."
    with transaction.atomic():
        current=GuardAccount.objects.select_for_update().get(pk=account.pk)
        locked=WBQuarantineSnapshot.objects.select_for_update().filter(pk=snap.pk,
            requested_at=snap.requested_at,credential_digest=snap.credential_digest,next_offset=snap.next_offset).first()
        if locked is None or digest(current)!=snap.credential_digest or not guard_is_permitted(current):
            return "quarantine_done"
        locked.attempted_at=timezone.now()
        if error:
            locked.last_error=error
            if defer is None:
                locked.requested_at=None
                locked.staged_rows=[]
                locked.next_offset=0
                locked.next_request_at=locked.attempted_at+REFRESH_COOLDOWN
        else:
            locked.staged_rows+=normalized
            locked.last_error=""
            if continuation is None:
                locked.rows=locked.staged_rows
                locked.staged_rows=[]
                locked.next_offset=0
                locked.fetched_at=timezone.now()
                locked.requested_at=None
                locked.next_request_at=locked.fetched_at+REFRESH_COOLDOWN
            else:
                locked.next_offset=continuation
        locked.save()
    if defer is not None:
        raise defer
    return "quarantine_pending" if locked.requested_at else "quarantine_done"
