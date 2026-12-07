"""Standard pricing bands, independent of feature entitlements."""
from dataclasses import dataclass
from .models import StandardTierOffer
from .tochka import AcquiringUnavailable, approved_price_kopeks

TIERS = ("s","m","l")
SLUGS = {"standard":"s","standard_s":"s","standard_m":"m","standard_l":"l"}

class CatalogTooLarge(AcquiringUnavailable):
    pass

class CatalogUnknown(AcquiringUnavailable):
    pass

@dataclass(frozen=True)
class Quote:
    plan: str
    amount: int
    tier: str = ""
    max_products: int | None = None

def catalog(using="default"):
    return StandardTierOffer.objects.using(using).in_bulk(TIERS)

def rollout(using="default"):
    s = StandardTierOffer.objects.using(using).filter(tier="s",published=True).first()
    return s if s and 1 <= s.max_products <= 100000 else None

def published_tiers(using="default"):
    rows = catalog(using)
    s = rows.get("s")
    if not s or not s.published or not 1 <= s.max_products <= 100000:
        return []
    result = [s]
    last = s.max_products
    for code in ("m","l"):
        row=rows.get(code)
        if row and row.published and last < row.max_products <= 100000 and row.price_kopeks is not None and 100 <= row.price_kopeks <= 10000000:
            result.append(row)
            last=row.max_products
    return result

def quote(plan, user_id):
    """Called under customer lock. Existing legacy invoices are untouched."""
    if plan == "smart":
        return Quote("smart",approved_price_kopeks("smart"))
    if plan not in SLUGS:
        raise AcquiringUnavailable("Unsupported NoSale tariff")
    tiers=published_tiers()
    if not tiers:
        if plan != "standard":
            raise AcquiringUnavailable("Standard tier grid not published")
        return Quote("standard",approved_price_kopeks("standard"))
    row=next((r for r in tiers if r.tier == SLUGS[plan]),None)
    if row is None:
        raise AcquiringUnavailable("Standard tier not published")
    base_amount=approved_price_kopeks("standard")
    from .marketplace_limits import checkout_catalog_size
    count=checkout_catalog_size(user_id)
    if count is None:
        raise CatalogUnknown("Сначала подключите магазин и дождитесь определения размера каталога.")
    if count > row.max_products:
        raise CatalogTooLarge("Тариф не покрывает текущий каталог. Выберите больший размер Standard.")
    return Quote("standard",base_amount if row.tier=="s" else row.price_kopeks,row.tier,row.max_products)

def tier_label(plan, tier):
    if not plan:
        return None
    return "Standard "+tier.upper() if plan=="standard" and tier in TIERS else plan.title()
