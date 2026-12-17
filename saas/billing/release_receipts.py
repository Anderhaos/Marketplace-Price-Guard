"""Scoped owner attestations. No automatic provider check, activation or launch."""
import re
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from .models import (
    MarketplacePriceSelection, OwnerWBServiceSecret, OwnerTariffOffer,
    OwnerTariffLimitSelection, StandardFormulaSelection, StandardReleaseReceipt,
)

# Technical CI/review provenance and offsite restore remain separate trusted
# receipts; an owner checkbox must never claim independent review.
CRITERIA = {
    "wb_signed_traffic": "WB — атрибуция и фактические лимиты",
    "wb_pricing": "WB — сверка актуального прайса и начислений",
    "seller_onboarding": "Реальный новый продавец WB",
    "bank_card": "Оплата картой и чек",
    "bank_sbp": "Оплата СБП и чек",
    "owner_refund": "Возврат через NoSale, чек и отзыв доступа",
    "promotion_enrollment": "Реальное вступление в обычную акцию",
    "legal": "Действующая оферта и согласия",
    "support": "Входящая почта support@nosale.pro",
}
SOURCE = re.compile(
    r"\Ahttps://github\.com/Anderhaos/Marketplace-Price-Guard/"
    r"(?:issues|pull)/[1-9][0-9]{0,9}#issuecomment-[1-9][0-9]{0,19}\Z"
)


def validate_receipt(row):
    errors = {}
    if row.criterion not in CRITERIA:
        errors["criterion"] = "Этот критерий нельзя подтвердить данным способом."
    if row.verdict not in ("accepted", "withdrawn"):
        errors["verdict"] = "Выберите подтверждение или отзыв."
    if not SOURCE.fullmatch(row.source or ""):
        errors["source"] = "Нужна ссылка на конкретный обезличенный комментарий приёмки в GitHub NoSale."
    if not row.observed_on or row.observed_on > timezone.localdate():
        errors["observed_on"] = "Дата подтверждения не может быть в будущем."
    if errors:
        raise ValidationError(errors)


def _stamp(value):
    return value.isoformat() if value is not None else None


def current_scope(criterion):
    """Only nonsecret configuration; changing its relevant revision invalidates proof."""
    if criterion not in CRITERIA:
        raise ValidationError("Неизвестный критерий.")
    scope = {"v": 1, "criterion": criterion}
    if criterion in ("wb_signed_traffic", "wb_pricing", "seller_onboarding", "promotion_enrollment"):
        price = MarketplacePriceSelection.objects.filter(marketplace="wb").select_related("revision").first()
        scope["wb_price"] = [price.revision_id, price.revision.source_sha256] if price else None
    if criterion in ("bank_card", "bank_sbp", "owner_refund", "legal") and StandardFormulaSelection.objects.filter(pk=1).exists():
        from .pricing_formula import CURRENT_QUOTE_VERSION
        scope["formula_calculation"] = CURRENT_QUOTE_VERSION
        scope["wb_tariff"] = list(MarketplacePriceSelection.objects.filter(marketplace="wb")
            .values_list("revision_id", flat=True))
    if criterion in ("wb_signed_traffic", "seller_onboarding", "promotion_enrollment"):
        secret = OwnerWBServiceSecret.objects.filter(pk=1).values("enabled", "updated_at").first()
        scope["wb_secret_generation"] = _stamp(secret["updated_at"]) if secret and secret["enabled"] else None
    if criterion in ("seller_onboarding", "promotion_enrollment"):
        scope["wb_profile"] = [settings.SAAS_WB_SHARED_PRICE_GATE_READY,
            settings.SAAS_WB_SIGNED_PRICE_PROFILE_READY, settings.SAAS_WB_READ_ONLY,
            settings.SAAS_WB_NETWORK_ENABLED]
    if criterion in ("seller_onboarding", "promotion_enrollment", "bank_card", "bank_sbp", "owner_refund", "legal"):
        from portal.legal_versions import LEGAL_EDITION
        from .standard_tiers import published_tiers
        offer = OwnerTariffOffer.objects.filter(slug="standard").values(
            "enabled", "price_kopeks", "features", "updated_at").first()
        limits = OwnerTariffLimitSelection.objects.filter(offer_id="standard",
            revision__offer_id="standard").values_list("revision_id", flat=True).first()
        formula = StandardFormulaSelection.objects.filter(pk=1).values_list("revision_id", flat=True).first()
        scope["contract"] = {"edition": LEGAL_EDITION,
            "offer": [offer["enabled"], offer["price_kopeks"], offer["features"],
                      _stamp(offer["updated_at"])] if offer else None,
            "limits": limits, "formula": formula, "legacy_bands": bool(published_tiers())}
    if criterion in ("bank_card", "bank_sbp", "owner_refund"):
        scope["bank"] = [settings.TOCHKA_BILLING_ENABLED, settings.NOSALE_FISCALIZATION_CONFIRMED]
    if criterion == "support":
        scope["mailbox"] = "support@nosale.pro"
    return scope


def overlay(rows, *, now):
    """Latest receipt supersedes earlier claims, including an explicit withdrawal.

    This is owner-attested acceptance, not provider validation. Historical
    reports never see records created after their as-of time.
    """
    latest = {}
    # Portable correlated subquery; avoid loading an unbounded history.
    from django.db.models import OuterRef, Subquery
    eligible = StandardReleaseReceipt.objects.filter(criterion__in=CRITERIA, created_at__lte=now)
    recent = eligible.filter(pk=Subquery(eligible.filter(criterion=OuterRef("criterion"))
        .order_by("-pk").values("pk")[:1]))
    for row in recent:
        latest[row.criterion] = row
    result = []
    for item in rows:
        record = latest.get(item["id"])
        if record is None:
            result.append(item)
            continue
        same = record.scope == current_scope(record.criterion)
        valid = bool(same and record.observed_on <= timezone.localdate(now)
                     and record.verdict == "accepted" and SOURCE.fullmatch(record.source or ""))
        status = "withdrawn" if record.verdict == "withdrawn" else "owner_attested" if valid else "scope_changed"
        result.append({**item, "satisfied": valid, "verified_locally": False, "status": status,
            "receipt": {"date": record.observed_on.isoformat(), "scope": CRITERIA[record.criterion],
                "source": record.source, "summary": (
                    "Владелец подтвердил внешнее доказательство; автоматической проверки провайдера нет."
                    if valid else "Подтверждение отозвано или не соответствует текущей конфигурации.")}})
    return result
