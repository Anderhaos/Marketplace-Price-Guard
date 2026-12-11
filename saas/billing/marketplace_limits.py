"""Server-side limits attached to existing grants and tariff offers.

No selected revision means legacy/unlimited. Connected stores and already
imported catalogues are grandfathered: overages are visible; do not silently
drop protected products or disable their protection.
"""
from types import SimpleNamespace
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, Count, IntegerField, Value, When
from django.utils import timezone
from .models import AccessGrant, OwnerTariffLimitSelection
from .standard_tiers import rollout


class TariffLimitReached(RuntimeError):
    pass


class CatalogLimitReached(TariffLimitReached):
    def __init__(self, account_id, incoming, total, cap):
        self.account_id = account_id
        self.incoming = incoming
        super().__init__(f"Каталог: {total} товаров; лимит тарифа: {cap}. Выберите подходящий тариф. Защита нового магазина не активирована.")


def remember_catalog_rejection(account, error):
    """Call outside the rolled-back import, on the same fenced store."""
    if isinstance(error, CatalogLimitReached) and error.account_id == account.pk:
        type(account).objects.filter(pk=account.pk, rules_version=account.rules_version,
            token_ciphertext=account.token_ciphertext).update(
                catalog_required_products=error.incoming, catalog_required_at=timezone.now())


def checkout_catalog_size(user_id):
    """Count complete imported cards or the last complete rejected catalogue.
    Unknown initial inventory must not become an undersized paid invoice.
    """
    from guard.models import GuardAccount, Product, OzonProduct
    stores = list(GuardAccount.objects.filter(user_id=user_id,token_ciphertext__gt="").values(
        "pk","marketplace","initial_sync_completed_at","catalog_required_products",
        "catalog_required_at","wb_reconnecting"))
    if not stores:
        return None
    ids = {market: [row["pk"] for row in stores if row["marketplace"] == market]
           for market in ("wb","ozon")}
    counts = {}
    for market,model in (("wb",Product),("ozon",OzonProduct)):
        for row in model.objects.filter(account_id__in=ids[market],active=True).values("account_id").annotate(n=Count("pk")).order_by():
            counts[row["account_id"]] = row["n"]
    total = 0
    for store in stores:
        if store["marketplace"] not in ids or store["wb_reconnecting"]:
            return None
        actual = counts.get(store["pk"],0)
        observed = store["catalog_required_products"]
        # Partial initial rows are not a complete catalogue. A rejected
        # complete import requires a recorded observation timestamp.
        if store["initial_sync_completed_at"] is None and (
                observed is None or store["catalog_required_at"] is None):
            return None
        total += max(actual,observed or 0)
    return total


def selected_limits(user_id, *, using="default"):
    if not settings.SAAS_ACCESS_ENFORCED:
        return None
    now = timezone.now()
    grants = AccessGrant.objects.using(using).filter(user_id=user_id)
    grant = grants.filter(starts_at__lte=now, ends_at__gt=now, revoked_at__isnull=True).order_by(
        Case(When(plan="smart", then=Value(0)), default=Value(1), output_field=IntegerField()),
        "-ends_at",
    ).first()
    plan = grant.plan if grant else None
    if plan is None:
        # No active grant must not become an unlimited admission loophole.
        # Existing access gates still control trial and expired access.
        plan = "standard"
    selection = OwnerTariffLimitSelection.objects.using(using).select_related("revision").filter(
        offer_id=plan, revision__offer_id=plan).first()
    revision = selection.revision if selection else None
    if plan != "standard":
        return revision
    # Snapshots survive owner edits/withdrawal. Legacy subscribers keep
    # their existing SKU allowance until renewal.
    s = rollout(using=using)
    snapshot = grant.standard_max_products if grant and grant.standard_tier in ("s","m","l") else None
    if not s and snapshot is None:
        return revision
    cap = snapshot
    if cap is None:
        if not grant or grant.source == "trial":
            cap = s.max_products if s else None
        elif revision:
            cap = revision.max_products
    return SimpleNamespace(
        pk=revision.pk if revision else None, offer_id="standard",
        max_stores=1, max_products=cap,
        min_price_minutes=revision.min_price_minutes if revision else None,
        min_promotion_minutes=revision.min_promotion_minutes if revision else None,
        monthly_api_kopeks=revision.monthly_api_kopeks if revision else None,
    )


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
            raise CatalogLimitReached(account.pk,incoming,count_products(account.user_id,account.pk)+incoming,limits.max_products)
    if account.catalog_required_products is not None:
        # Cleared in the same transaction as the successful catalogue publish.
        type(account).objects.filter(pk=account.pk).update(catalog_required_products=None,catalog_required_at=None)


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
    required = checkout_catalog_size(user_id)
    return dict(revision=limits, stores=stores, products=products, required_products=required,
        over_stores=limits.max_stores is not None and stores > limits.max_stores,
        over_products=limits.max_products is not None and max(products,required or 0) > limits.max_products)


def can_add_store(user_id):
    """UI advisory; check_connection under lock is the authoritative gate."""
    from guard.models import GuardAccount
    limits = selected_limits(user_id)
    return not limits or limits.max_stores is None or GuardAccount.objects.filter(
        user_id=user_id,token_ciphertext__gt="").count() < limits.max_stores
