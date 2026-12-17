"""Public Standard disclosures from existing owner-owned commercial settings."""
from django.conf import settings
from .access import capabilities_for_plan
from .models import OwnerTariffOffer
from .plans import tariff_offers


def public_standard_context():
    offer=OwnerTariffOffer.objects.filter(slug="standard",enabled=True).first()
    features=capabilities_for_plan("standard")
    bands=[]
    # No inferred legacy env price, unpublished band, Smart or optional
    # provider price may be advertised as an active owner offer.
    if offer and "discount_guard" in features:
        for row in tariff_offers():
            if row["slug"] not in ("standard","standard_m","standard_l") or row["price_kopeks"] is None:
                continue
            bands.append(dict(name=row["name"],price_rub=row["price_rub"],
                max_products=row.get("max_products"),
                can_buy=bool(row["can_buy"] and settings.NOSALE_FISCALIZATION_CONFIRMED)))
    from .models import StandardFormulaSelection
    formula = bool(offer and "discount_guard" in features and not bands and
        StandardFormulaSelection.objects.filter(pk=1, public=True).exists())
    return dict(public_standard_bands=bands, public_standard_formula=formula,
                public_standard_guard="discount_guard" in features,
                public_standard_promotions="promotion_audit" in features,
                public_standard_history="activity_history" in features,
                public_standard_notifications="notifications" in features)
