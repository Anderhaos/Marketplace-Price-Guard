"""Ozon Guard. No promotion activation or deliberate price reduction."""
from datetime import timedelta
from decimal import Decimal
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from billing.access import has_active_access, has_plan_capability
from billing.models import OwnerOperationsSettings
from .models import GuardAccount, GuardEvent, OzonProduct
from .ozon import OzonGuardClient, amount, open_ozon_credentials
from billing.api_usage import scope_for


def guard_connection_ready(account):
    policy = OwnerOperationsSettings.runtime()
    return bool(
        account.marketplace == "ozon" and account.token_ciphertext
        and account.ozon_write_capable and settings.SAAS_OZON_NETWORK_ENABLED
        and policy and policy.guard_checks_enabled and policy.ozon_writes_enabled
    )


def guard_ready(account):
    return bool(
        guard_connection_ready(account)
        and has_active_access(account.user_id)
        and (not settings.SAAS_ACCESS_ENFORCED
             or has_plan_capability(account.user_id, "discount_guard"))
    )


def active_timer(status, at):
    return bool(status and status[0] and status[1] and status[1] > at)


def plan_price_update(product, observed, timer, now):
    """Fixed confirmed reference; never rewrite a sufficient observed price."""
    if not product.reference_valid or product.protected_floor is not None:
        return None, "Требуется подтверждённая база без прежнего рублёвого порога."
    floor = product.effective_floor
    if not observed or observed.get("currency") != product.reference_currency:
        return None, "Не подтверждена валюта цены Ozon."
    current, promo, minimum, old = (observed.get(k) for k in
        ("seller_price", "marketing_price", "min_price", "old_price"))
    if (floor is None or floor <= 0 or current is None or current <= 0
            or promo is None or promo <= 0 or minimum is None or old is None or timer is None):
        return None, "Недостаточно данных Ozon для безопасного применения."
    # A previously confirmed NoSale minimum may be relaxed to the new rule,
    # never below the pre-existing seller minimum. Unknown or externally
    # changed minima must remain untouched. Never reduce the sale price.
    baseline = product.managed_min_baseline if product.owns_minimum(minimum, observed["currency"]) else minimum
    target_min, target_price = max(baseline, floor), max(current, floor)
    if target_min > target_price or (target_price > current and old > 0 and target_price >= old):
        return None, "Ценовые ограничения Ozon конфликтуют с заданным пределом."
    if minimum == target_min and target_price == current and active_timer(timer, now):
        return None, ""
    # Ozon validates min_price against the price in the request, even
    # when the seller's current price is unchanged. Omitting price causes
    # VALIDATION: value of MinPrice must be less or equals than Price.
    # Preserve the observed price unless the confirmed floor requires raising it.
    row = {"product_id": product.product_id, "currency_code": product.reference_currency,
           "price": format(target_price, ".2f"),
           "min_price": format(target_min, ".2f"), "min_price_for_auto_actions_enabled": True}
    return row, ""


def money_below(value, currency, floor):
    if not isinstance(value, dict) or value.get("currency") != currency:
        return False
    price = amount(value.get("amount"))
    return price is not None and 0 < price < floor


def active_action(row, now):
    try:
        start, end = parse_datetime(row["date_start"]), parse_datetime(row["date_end"])
        action_id = int(row["id"])
        if (not start or not end or timezone.is_naive(start) or timezone.is_naive(end)
                or not start <= now < end or action_id <= 0
                or Decimal(str(row["id"])) != action_id):
            return None
        return action_id
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None


def apply_ozon_protection(account):
    """Bounded worker batch, only with live owner/entitlement/key authorization."""
    with transaction.atomic():
        fresh = GuardAccount.objects.select_for_update().get(pk=account.pk)
        if (not guard_ready(fresh) or fresh.token_ciphertext != account.token_ciphertext
                or fresh.rules_version != account.rules_version
                or not (fresh.enabled or fresh.apply_all_requested or fresh.apply_requested_ids)):
            return 0
        now = timezone.now()
        active = list(OzonProduct.objects.select_for_update().filter(account=fresh, active=True))
        pending = {int(i) for i in fresh.apply_requested_ids if str(i).isdigit()}
        if fresh.apply_all_requested:
            pending.update(p.product_id for p in active if p.reference_valid)
        pending &= {p.product_id for p in active}
        products = [p for p in active if (p.reference_valid and fresh.enabled) or p.product_id in pending]
        products.sort(key=lambda p: (p.product_id not in pending, p.guard_checked_at is not None,
                                    p.guard_checked_at or now, not p.over_limit, p.product_id))
        products = products[:max(1, min(20, fresh.max_fixes))]
        if not products:
            GuardAccount.objects.filter(pk=fresh.pk).update(apply_all_requested=False, apply_requested_ids=[])
            return 0

        def authorize():
            current = GuardAccount.objects.get(pk=fresh.pk)
            return (guard_ready(current) and current.token_ciphertext == fresh.token_ciphertext
                    and current.rules_version == fresh.rules_version
                    and bool(current.enabled or current.apply_all_requested or current.apply_requested_ids))

        client = OzonGuardClient(*open_ozon_credentials(fresh.token_ciphertext), authorize=authorize)
        client._api_scope = scope_for(fresh)
        if not client.verify_permissions():
            GuardAccount.objects.filter(pk=fresh.pk).update(ozon_write_capable=False, enabled=False,
                                                           apply_all_requested=False, apply_requested_ids=[])
            GuardEvent.objects.create(account=fresh, kind="error", message="Ozon: ключ больше не подтверждает права защиты. Замените ключ.")
            return 0
        ids = [p.product_id for p in products]
        observed, timers = client.prices(ids), client.timer_status(ids)
        by_id = {p.product_id: p for p in products}
        floors = {p.product_id: p.effective_floor for p in products}
        writes, issues, eligible = [], {}, set()
        for p in products:
            row, issue = plan_price_update(p, observed.get(p.product_id), timers.get(p.product_id), now)
            if issue:
                issues[p.product_id] = issue
            else:
                eligible.add(p.product_id)
                if row:
                    writes.append(row)
        accepted_prices = client.update_guard_prices(writes) if writes else set()
        accepted = set(accepted_prices)
        write_targets = {row["product_id"]: amount(row["min_price"]) for row in writes}
        for row in writes:
            if row["product_id"] not in accepted:
                issues[row["product_id"]] = "Ozon не подтвердил обновление цены/минимума."
        latest = client.prices(ids) if writes else observed
        current_timers = client.timer_status(ids) if writes else timers
        renew = [pk for pk in eligible if pk not in issues
                 and latest.get(pk, {}).get("currency") == by_id[pk].reference_currency
                 and latest.get(pk, {}).get("min_price") is not None
                 and latest[pk]["min_price"] >= floors[pk]
                 and current_timers.get(pk) and current_timers[pk][0]
                 and current_timers[pk][1] and current_timers[pk][1] <= now + timedelta(days=7)]
        if renew:
            client.renew_guard_timers(renew)
            current_timers = client.timer_status(ids)

        def still_below(pk):
            row = latest.get(pk) or {}
            promo = row.get("marketing_price")
            return (pk in eligible and row.get("currency") == by_id[pk].reference_currency
                    and promo is not None and 0 < promo < floors[pk])

        unresolved = {pk for pk in eligible if still_below(pk)}
        if unresolved:
            for action in client.voucher_actions()[:5]:
                action_id = active_action(action, timezone.now())
                if not action_id:
                    continue
                remove = set()
                for row in client.action_products(action_id, max_pages=3):
                    try:
                        pk = int(row.get("id"))
                    except (ValueError, TypeError):
                        continue
                    if pk not in unresolved or row.get("is_quarantined") is not False:
                        continue
                    currency = by_id[pk].reference_currency
                    if (money_below(row.get("action_price"), currency, floors[pk])
                            and money_below(row.get("marketplace_seller_price"), currency, floors[pk])):
                        remove.add(pk)
                if remove:
                    accepted |= client.deactivate_guard_voucher(action_id, sorted(remove))
                    latest = client.prices(ids)
                    unresolved = {pk for pk in unresolved if still_below(pk)}
                    if not unresolved:
                        break

        stamp = timezone.now()
        corrections, changed_issues = [], 0
        for p in products:
            pk = p.product_id
            row = latest.get(pk) or {}
            before = (observed.get(pk) or {}).get("marketing_price")
            after = row.get("marketing_price")
            issue = issues.get(pk, "")
            verified = bool(pk in eligible and row.get("currency") == p.reference_currency
                and row.get("min_price") is not None and row["min_price"] >= floors[pk]
                and active_timer(current_timers.get(pk), stamp))
            if not issue and not verified:
                issue = "Ozon не подтвердил минимальную цену и срок её действия."
            if not issue and (after is None or after <= 0):
                issue = "Не подтверждена цена с акциями продавца."
            if pk in eligible and still_below(pk):
                issue = issue or "Цена всё ещё ниже лимита. Проверьте условия акции в Ozon."
            if issue and issue != p.guard_issue:
                changed_issues += 1
            if (pk in accepted and pk in eligible and row.get("currency") == p.reference_currency
                    and before is not None and 0 < before < floors[pk]
                    and after is not None and after >= floors[pk]):
                msg = f"Ozon подтвердил цену {before} → {after} {p.currency}."
                corrections.append({"nm_id": pk, "before": str(before), "after": str(after), "currency": p.currency})
                GuardEvent.objects.create(account=fresh, kind="ozon_corrected", nm_id=pk, message=msg)
            p.guard_issue, p.guard_checked_at = issue, stamp
            p.guard_verified_until = current_timers[pk][1] if verified else None
            before_row = observed.get(pk) or {}
            before_min = before_row.get("min_price")
            observed_currency = before_row.get("currency")
            previous_owned = p.owns_minimum(before_min, observed_currency)
            baseline = p.managed_min_baseline if previous_owned else before_min
            final_min = row.get("min_price")
            # Establish ownership only on an acknowledged change with exact
            # readback, not when merely observing a pre-existing minimum.
            if (pk in accepted_prices and verified and before_min is not None
                    and row.get("currency") == observed_currency == p.reference_currency
                    and final_min == write_targets.get(pk) and final_min != before_min
                    and baseline is not None and final_min > baseline):
                p.managed_min_price = final_min
                p.managed_min_baseline = baseline
                p.managed_min_currency = observed_currency
            elif not (previous_owned and p.owns_minimum(final_min, row.get("currency"))):
                p.managed_min_price = None
                p.managed_min_baseline = None
                p.managed_min_currency = ""
            if row and row.get("currency") == p.currency:
                for attr in ("seller_price", "marketing_price", "min_price", "old_price"):
                    if attr in row:
                        setattr(p, attr, row[attr])
            p.save(update_fields=["guard_issue", "guard_checked_at", "guard_verified_until",
                                  "seller_price", "marketing_price", "min_price", "old_price",
                                  "managed_min_price", "managed_min_baseline", "managed_min_currency"])
        if corrections:
            GuardEvent.objects.create(account=fresh, kind="confirmed",
                message=f"Ozon подтвердил исправление цен: {len(corrections)} товаров.",
                details={"changes": corrections})
        if changed_issues:
            GuardEvent.objects.create(account=fresh, kind="error",
                message="Ozon: часть товаров требует проверки условий защиты.",
                details={"count": changed_issues})
        pending -= set(ids)
        GuardAccount.objects.filter(pk=fresh.pk).update(apply_all_requested=False,
                                                       apply_requested_ids=sorted(pending))
        return len(corrections)
