"""Server-side limits attached to existing grants and tariff offers.

No selected revision means legacy/unlimited. Connected stores and already
imported catalogues are grandfathered: overages are visible; do not silently
drop protected products or disable their protection.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone
from .models import AccessGrant, OwnerTariffLimitSelection


class TariffLimitReached(RuntimeError):
    pass


def selected_limits(user_id, *, using="default"):
    if not settings.SAAS_ACCESS_ENFORCED:
        return None
    now = timezone.now()
    grants = AccessGrant.objects.using(using).filter(user_id=user_id)
    plan = grants.filter(starts_at__lte=now, ends_at__gt=now, revoked_at__isnull=True).order_by(
        Case(When(plan="smart", then=Value(0)), default=Value(1), output_field=IntegerField()),
        "-ends_at",
    ).values_list("plan", flat=True).first()
    if plan is None:
        # No active grant must not become an unlimited admission loophole.
        # Existing access gates still control trial and expired access.
        plan = "standard"
    selection = OwnerTariffLimitSelection.objects.using(using).select_related("revision").filter(
        offer_id=plan, revision__offer_id=plan).first()
    return selection.revision if selection else None


def lock_customer(user_id):
    """Called inside the same transaction that admits a new connection/import."""
    return get_user_model().objects.select_for_update().only("pk").get(pk=user_id)


def check_connection(user_id, account=None):
    """Requires customer lock; existing connection rotation never consumes slot."""
    from guard.models import GuardAccount
    if account is not None and account.token_ciphertext:
        return
    limits = selected_limits(user_id)
    if limits is None or limits.max_stores is None:
        return
    count = GuardAccount.objects.filter(user_id=user_id, token_ciphertext__gt="").count()
    if count >= limits.max_stores:
        raise TariffLimitReached("Достигнут лимит подключённых магазинов по тарифу.")


def count_products(user_id, exclude_account=None):
    from guard.models import Product, OzonProduct
    wb = Product.objects.filter(account__user_id=user_id, active=True)
    oz = OzonProduct.objects.filter(account__user_id=user_id, active=True)
    if exclude_account is not None:
        wb = wb.exclude(account_id=exclude_account)
        oz = oz.exclude(account_id=exclude_account)
    return wb.count() + oz.count()


def check_initial_import(account, incoming):
    """Requires customer lock. Never truncate a catalogue to its quota."""
    from guard.models import Product, OzonProduct
    if account.initial_sync_completed_at is not None:
        return
    model = Product if account.marketplace == "wb" else OzonProduct
    # Reconnect of a store with already imported products is grandfathered.
    if model.objects.filter(account=account).exists():
        return
    limits = selected_limits(account.user_id)
    if limits and limits.max_products is not None:
        if count_products(account.user_id, account.pk) + incoming > limits.max_products:
            raise TariffLimitReached("Каталог превышает лимит товаров по тарифу. Защита нового магазина не активирована.")


def min_interval(account, field, fallback):
    limits = selected_limits(account.user_id)
    value = getattr(limits, field) if limits else None
    return max(fallback, value or 0)


def seller_limits(user_id):
    from guard.models import GuardAccount
    limits = selected_limits(user_id)
    if not limits:
        return None
    stores = GuardAccount.objects.filter(user_id=user_id, token_ciphertext__gt="").count()
    products = count_products(user_id)
    return dict(revision=limits, stores=stores, products=products,
        over_stores=limits.max_stores is not None and stores > limits.max_stores,
        over_products=limits.max_products is not None and products > limits.max_products)
