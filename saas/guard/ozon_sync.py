"""Ozon read-only inventory/price sync. No WB work and no Ozon writes."""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q, Exists, OuterRef
from django.utils import timezone

from billing.access import has_active_access
from billing.models import OwnerOperationsSettings, AccessGrant

from .models import GuardAccount, GuardEvent, OzonProduct
from .ozon import OzonAPIError, OzonClient, open_ozon_credentials
from billing.api_usage import scope_for
from billing.marketplace_limits import check_initial_import, lock_customer, TariffLimitReached, min_interval, remember_catalog_rejection


def sync_ozon_account(account):
    if account.marketplace != "ozon":
        raise ValueError("Ozon sync received a non-Ozon account")
    if not getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False):
        raise OzonAPIError("Ozon API отключён.")
    original_credential = account.token_ciphertext
    client_id, key = open_ozon_credentials(original_credential)
    client = OzonClient(client_id, key)
    client._api_scope = scope_for(account)
    products = client.products()
    ids = [row["product_id"] for row in products]
    # Never present partial, mixed-page data as a complete refresh.
    prices = client.prices(ids)
    details = client.details(ids)
    missing_prices = len(set(ids) - set(prices))
    # Missing prices are not silently interpreted as zero/no-risk.
    if missing_prices:
        raise OzonAPIError("Ozon не вернул цены для %s товаров. Данные не заменены." % missing_prices)

    stamp = timezone.now()
    rows = []
    for item in products:
        pk = item["product_id"]
        price = prices[pk]
        card = details.get(pk) or {}
        rows.append(OzonProduct(
            account=account, product_id=pk, offer_id=item["offer_id"],
            title=card.get("title") or item["offer_id"],
            photo_url=card.get("image") or "",
            seller_price=price["seller_price"],
            marketing_price=price["marketing_price"],
            min_price=price["min_price"],
            old_price=price["old_price"],
            currency=price["currency"], active=not item["archived"],
            checked_at=stamp,
        ))

    with transaction.atomic():
        lock_customer(account.user_id)
        fresh = GuardAccount.objects.select_for_update().get(pk=account.pk)
        if fresh.marketplace != "ozon" or fresh.token_ciphertext != original_credential:
            raise OzonAPIError("Ключ Ozon сменился во время синхронизации.")
        check_initial_import(fresh, sum(row.active for row in rows))
        for start in range(0, len(rows), 500):
            OzonProduct.objects.bulk_create(
                rows[start:start + 500],
                batch_size=500, update_conflicts=True,
                unique_fields=["account", "product_id"],
                update_fields=[
                    "offer_id", "title", "photo_url", "seller_price",
                    "marketing_price", "min_price", "old_price",
                    "currency", "active", "checked_at",
                ],
            )
        # Only after successful full pagination, price reads, and DB upserts.
        OzonProduct.objects.filter(account=fresh).exclude(checked_at=stamp).update(active=False)
        fresh.last_check_at = stamp
        if fresh.initial_sync_completed_at is None:
            fresh.initial_sync_completed_at = stamp
        fresh.last_error = ""
        fresh.check_requested = False
        fresh.lock_until = None
        fresh.next_check_at = stamp + timedelta(minutes=min_interval(fresh,"min_price_minutes",max(30,fresh.interval_minutes)))
        fresh.save(update_fields=[
            "last_check_at", "initial_sync_completed_at", "last_error",
            "check_requested", "lock_until", "next_check_at",
        ])
        GuardEvent.objects.create(
            account=fresh, kind="ozon_check",
            message="Ozon: обновлено товаров: %s. Только чтение." % len(products),
            details={"count": len(products), "read_only": True},
        )
    return len(products)


def run_due_ozon_checks():
    if not getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False):
        return 0
    policy = OwnerOperationsSettings.runtime()
    if policy is None or not policy.guard_checks_enabled:
        return 0
    now = timezone.now()
    due = (GuardAccount.objects.filter(
        marketplace="ozon", token_ciphertext__gt="", next_check_at__lte=now,
    ).filter(
        Q(check_requested=True) | Q(initial_sync_completed_at__isnull=False)
    ).filter(
        Q(lock_until__isnull=True) | Q(lock_until__lte=now)
    ))
    if settings.SAAS_ACCESS_ENFORCED:
        grants = AccessGrant.objects.filter(user_id=OuterRef("user_id"))
        due = due.annotate(
            _has_access=Exists(grants.filter(starts_at__lte=now, ends_at__gt=now, revoked_at__isnull=True)),
            _has_prior_grant=Exists(grants),
        ).filter(Q(_has_access=True) | Q(_has_prior_grant=False,
            initial_sync_completed_at__isnull=True, check_requested=True, enabled=False,
            apply_all_requested=False, apply_requested_ids=[]))
    due = due.order_by("next_check_at", "pk")[:5]
    processed = 0
    for account in due:
        policy = OwnerOperationsSettings.runtime()
        if not policy or not policy.guard_checks_enabled:
            break
        if settings.SAAS_ACCESS_ENFORCED and not has_active_access(account.user_id):
            if (account.initial_sync_completed_at is not None or not account.check_requested
                    or account.enabled or account.apply_all_requested or account.apply_requested_ids
                    or AccessGrant.objects.filter(user_id=account.user_id).exists()):
                continue
        claimed = GuardAccount.objects.filter(
            pk=account.pk, marketplace="ozon", next_check_at__lte=now,
        ).filter(
            Q(lock_until__isnull=True) | Q(lock_until__lte=now)
        ).update(lock_until=now + timedelta(minutes=30))
        if not claimed:
            continue
        processed += 1
        try:
            sync_ozon_account(account)
            if account.enabled or account.apply_all_requested or account.apply_requested_ids:
                from .ozon_guard import apply_ozon_protection
                apply_ozon_protection(account)
        except TariffLimitReached as error:
            remember_catalog_rejection(account,error)
            message = str(error)
            if account.last_error != message:
                GuardEvent.objects.create(account=account,kind="error",message=message)
            GuardAccount.objects.filter(pk=account.pk).update(
                lock_until=None, next_check_at=timezone.now()+timedelta(hours=1),last_error=message)
        except OzonAPIError as error:
            hold = max(30, min(180, (error.retry_after or 0) // 60 + 1))
            GuardAccount.objects.filter(pk=account.pk).update(
                lock_until=None, next_check_at=timezone.now() + timedelta(minutes=hold),
                last_error=str(error)[:220],
            )
        except Exception:
            GuardAccount.objects.filter(pk=account.pk).update(
                lock_until=None, next_check_at=timezone.now() + timedelta(minutes=60),
                last_error="Не удалось обновить Ozon. Повторим позже.",
            )
    return processed
