"""Read-only Standard release evidence; local flags never authorize launch."""
from datetime import timedelta
from django.conf import settings
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from guard.models import GuardAccount, Product, Upload
from .access import capabilities_for_plan
from .models import (
    OwnerTariffOffer, PaymentRefundAttempt, SubscriptionPayment, FormulaPaymentSnapshot,
    OwnerWBServiceSecret, MarketplacePriceSelection, MarketplaceAPIAttempt,
    WBWriteJournal, WBRateWindow, OwnerAPIBudgetPolicy, OwnerTariffLimitSelection,
    WBPackageReconciliation, PricingFormulaRevision, StandardFormulaSelection,
)
from .release_evidence import evidence_rows
from .standard_tiers import published_tiers

REQUIRED_EXTERNAL_EVIDENCE = (
    ("wb_saas_permission","Подтверждение регистрации сервиса WB API"),
    ("wb_signed_traffic","Безопасная активация секрета, атрибуция WB и фактический профиль лимитов"),
    ("wb_pricing","Актуальный полный прайс и сверка статистики кабинета WB"),
    ("seller_onboarding","Реальный новый продавец WB: email/PIN, trial, изоляция и защита"),
    ("bank_card","Оплата Standard 599 ₽ картой, чек и AccessGrant"),
    ("bank_sbp","Оплата Standard 599 ₽ по СБП, чек и AccessGrant"),
    ("owner_refund","Возврат через админку, чек и отзыв AccessGrant"),
    ("legal","Актуальные оферта, privacy и разрешения Standard"),
    ("offsite_backup","Успешное восстановление из внешнего зашифрованного бэкапа"),
    ("ci_and_review","Финальный SHA, CI, авторское ревью, rollback и runtime-приёмка"),
    ("promotion_enrollment","Эксплуатационная приёмка поддерживаемого вступления в обычную акцию WB"),
    ("support","Приём обращений support@nosale.pro"),
)


def _item(code,ok,evidence):
    return {"id":code,"ok":bool(ok),"evidence":evidence}


def release_report(*,now=None):
    now = now or timezone.now()
    User = get_user_model()
    owners = User.objects.filter(is_active=True,is_staff=True,is_superuser=True).count()
    sellers = User.objects.filter(is_active=True,is_superuser=False).count()
    secure = all((not settings.DEBUG,settings.SESSION_COOKIE_SECURE,settings.CSRF_COOKIE_SECURE,
        settings.SECURE_SSL_REDIRECT,settings.SAAS_ACCESS_ENFORCED,settings.SAAS_PIN_AUTH_ENABLED,
        settings.REQUIRE_EMAIL_VERIFICATION))
    cutoff = now-timedelta(hours=24)
    active = GuardAccount.objects.filter(enabled=True,marketplace="wb")
    recent = active.filter(last_check_at__gte=cutoff,last_check_at__lte=now,last_error="",token_ciphertext__gt="").annotate(
        _has_products=Exists(Product.objects.filter(account_id=OuterRef("pk"),active=True)),
        _stale=Exists(Product.objects.filter(account_id=OuterRef("pk"),active=True).filter(
            Q(checked_at__lt=cutoff)|Q(checked_at__isnull=True)|Q(checked_at__gt=now)|
            Q(price__isnull=True)|Q(discounted_price__isnull=True))),
        _pending=Exists(Upload.objects.filter(account_id=OuterRef("pk"),status__in=("pending","unknown"))),
    ).filter(_has_products=True,_stale=False,_pending=False,basic_staged_changes=[])
    holds = WBWriteJournal.objects.count()
    rate_holds = WBRateWindow.objects.filter(pending_request__isnull=False).count()
    verified_inventory = recent.exclude(external_store_identity__in=WBWriteJournal.objects.values("key")).count()
    wb_ok = bool(settings.SAAS_WB_NETWORK_ENABLED and not settings.SAAS_WB_READ_ONLY and verified_inventory and not holds and not rate_holds)
    offers = {p["slug"]:p for p in OwnerTariffOffer.objects.values("slug","enabled","price_kopeks")}
    tiers = published_tiers()
    rollout = StandardFormulaSelection.objects.filter(pk=1).first()
    formula_revision = rollout.revision_id if rollout else None
    offer_mode = "formula" if formula_revision is not None else "legacy_bands" if tiers else "fixed"
    offers_ok = (not tiers and offers.get("standard",{}).get("enabled",False)
        and (offers["standard"]["price_kopeks"] == 59900 if offer_mode == "fixed" else
             bool(rollout.approval_source and (rollout.public or rollout.pilot_user_ids))
             and 100 <= offers["standard"]["price_kopeks"] <= 10_000_000)
        and not offers.get("smart",{}).get("enabled",False)
        and "discount_guard" in capabilities_for_plan("standard"))
    secret_configured = OwnerWBServiceSecret.objects.filter(pk=1,enabled=True).exclude(encrypted_secret="").exists()
    price_configured = MarketplacePriceSelection.objects.filter(marketplace="wb",
        revision__marketplace="wb",revision__effective_date__lte=timezone.localdate(now)).exists()
    signed_attempts = MarketplaceAPIAttempt.objects.filter(marketplace="wb",signed=True,
        status__gte=200,status__lt=300,started_at__gte=cutoff).count()
    # Recent observations from ordinary traffic, never a rollout decision.
    price_observations = list(MarketplaceAPIAttempt.objects.filter(
        marketplace="wb", signed=True, status__gte=200, status__lt=300,
        endpoint="discounts-prices-api:/api/v2/list/goods/filter",
        method="GET", started_at__gte=cutoff,
    ).order_by("-started_at", "-pk").values_list("wb_rate_headers", flat=True)[:100])
    remaining = [h["x-ratelimit-remaining"] for h in price_observations
                 if isinstance(h, dict) and type(h.get("x-ratelimit-remaining")) is int]
    max_remaining = max(remaining, default=None)
    bank_ok = bool(settings.TOCHKA_BILLING_ENABLED and settings.NOSALE_FISCALIZATION_CONFIRMED)
    refunds = PaymentRefundAttempt.objects.filter(status="confirmed").count()
    paid = SubscriptionPayment.objects.filter(status="paid",plan="standard").count()
    # A pointer to a draft is insufficient. Verify a real immutable quote
    # at the selected WB price, including the payment amount and policy.
    from .formula_checkout import validate_snapshot
    from .pricing_formula import selected_price, CURRENT_QUOTE_VERSION
    provider = selected_price() if formula_revision else None
    snapshot = None
    if formula_revision:
        refunds = 0
    if formula_revision and provider and not tiers:
        snapshot = FormulaPaymentSnapshot.objects.select_related(
            "payment", "provider_revision", "policy").filter(
            policy_id=formula_revision, provider_revision=provider, payload__version=CURRENT_QUOTE_VERSION,
            payment__status__in=("paid", "refunded"), payment__paid_at__lte=now,
            created_at__lte=now).order_by("-pk").first()
        if snapshot:
            try:
                validate_snapshot(snapshot)
            except (ValidationError, TypeError, ValueError, KeyError):
                snapshot = None
        refunds = PaymentRefundAttempt.objects.filter(status="confirmed",
            payment__status="refunded", payment__formula_snapshot__policy_id=formula_revision,
            payment__formula_snapshot__provider_revision=provider,
            payment__formula_snapshot__payload__version=CURRENT_QUOTE_VERSION).count()
    checks = [
        _item("security",secure,"Secure cookies, HTTPS, email/PIN, grant enforcement"),
        _item("owner",owners==1,f"active_owners={owners}; active_sellers={sellers}"),
        _item("wb",wb_ok,f"active_stores={active.count()}; recent_local_inventory={verified_inventory}; unresolved_writes={holds}; unresolved_rate_windows={rate_holds}"),
        _item("offers",offers_ok,f"mode={offer_mode}; Standard enabled; Smart hidden; Guard entitlement required"),
        _item("bank_fiscal",bank_ok,f"configured={bank_ok}; Standard paid_rows={paid}"),
        _item("admin_refund",refunds>0,f"confirmed_admin_refund_attempts={refunds}; live proof separate"),
        _item("wb_secret",secret_configured,f"configured_and_enabled={secret_configured}; local_signed_2xx={signed_attempts}; signed_price_header_samples={len(remaining)}; max_remaining={max_remaining}; provider attribution separate"),
        _item("wb_price_catalog",price_configured,"Selected effective price list; provider charges unverified"),
        _item("wb_scheduler_rollout",settings.SAAS_WB_SHARED_PRICE_GATE_READY and settings.SAAS_WB_SIGNED_PRICE_PROFILE_READY,
              "Technical fences; actual provider/load acceptance remains external"),
    ]
    # Commercial configuration checks never authorize enabling anything.
    policy=OwnerAPIBudgetPolicy.objects.filter(pk=1).first()
    selection=OwnerTariffLimitSelection.objects.filter(offer_id="standard",
        revision__offer_id="standard").select_related("revision").first()
    limits=selection.revision if selection else None
    from .budget_preflight import opening_report
    budget = opening_report(policy, now=now)
    budget_ok = budget["ready_local"]
    intervals_ok=bool(limits and limits.min_price_minutes and limits.min_promotion_minutes)
    formula_drafts=PricingFormulaRevision.objects.count()
    checks.extend([
        _item("standard_formula_rollout",snapshot is not None,
              f"draft_revisions={formula_drafts}; legacy_published_bands={len(tiers)}; "
              f"selected_formula_revision={formula_revision}; "
              f"validated_paid_wb_quote={snapshot is not None}; current WB price and policy required"),
        _item("standard_operational_limits",intervals_ok,
              f"selected_revision={limits.pk if limits else None}; explicit price/promotion intervals required"),
        _item("wb_budget_rollout",budget_ok,
              f"enabled={bool(policy and policy.enabled)}; "
              f"unreserved_attempts={budget['unreserved_attempts']}; "
              f"underreserved_attempts={budget['underreserved_attempts']}; "
              f"unknown_attempts={budget['unknown_attempts']}; "
              f"unattributed_attempts={budget['unattributed_attempts']}; "
              f"prior_open_attempts={budget['prior_open_attempts']}; "
              f"truncated={budget['truncated']}; exhausted={budget['exhausted_scopes']}; "
              "service/customer/store caps and covered local opening evidence required; provider settlement separate"),
    ])
    from portal.legal_versions import LEGAL_EDITION
    external=evidence_rows(REQUIRED_EXTERNAL_EVIDENCE,now=now,legal_edition=LEGAL_EDITION,
        standard_price=offers.get("standard",{}).get("price_kopeks"),published_bands=bool(tiers),
        formula_selected=formula_revision is not None)
    from .release_receipts import overlay
    if formula_revision:
        for item in external:
            if item["id"] in ("bank_card", "bank_sbp"):
                item["requirement"] = item["requirement"].replace("599 ₽", "по формуле WB")
    external = overlay(external, now=now)
    from .release_review import current_review
    review = current_review(now)
    if review:
        for item in external:
            if item["id"] == "ci_and_review":
                item.update(status="operator_attested", satisfied=True, receipt=review)
    technical_ok=all(c["ok"] for c in checks)
    external_ok=all(r["satisfied"] for r in external)
    if technical_ok and external_ok:
        decision="READY_FOR_OWNER_DECISION"
    elif technical_ok:
        decision="NO_GO_EXTERNAL_ACCEPTANCE_REQUIRED"
    else:
        decision="NO_GO_TECHNICAL_AND_EXTERNAL" if not external_ok else "NO_GO_TECHNICAL"
    beta_ids={"security","owner","wb"}
    return {
        "as_of":now.isoformat(),
        "scope":("Standard WB guard 599 RUB/month" if offer_mode == "fixed" else
            f"Standard WB guard; commercial mode={offer_mode}; commercial acceptance checked separately")
            + "; Smart outside iteration 01; Ozon Shared only",
        "commercial_contract": {
            "mode": offer_mode,
            "configured_base_kopecks": (PricingFormulaRevision.objects.filter(pk=formula_revision).values_list(
                "base_kopecks", flat=True).first() if formula_revision else offers.get("standard",{}).get("price_kopeks")),
            "formula_revision": formula_revision,
            "formula_public": bool(rollout and rollout.public),
            "draft_revisions": formula_drafts,
            "legacy_published_bands": len(tiers),
            "complete_cost_source_available": snapshot is not None,
        },
        "local_progress": {"passed":sum(c["ok"] for c in checks),"total":len(checks)},
        "external_progress": {"passed":sum(r["satisfied"] for r in external),"total":len(external)},
        "checks":checks,
        "controlled_beta_technically_ready":all(c["ok"] for c in checks if c["id"] in beta_ids),
        "external_evidence":external,
        "historical_observations":{
            "wb_success_uploads":Upload.objects.filter(account__marketplace="wb",status="success").count(),
            "standard_paid_1rub":SubscriptionPayment.objects.filter(plan="standard",amount_kopeks=100,status="paid").count(),
            "standard_refunded_1rub":SubscriptionPayment.objects.filter(plan="standard",amount_kopeks=100,status="refunded").count(),
            "package_reconciliations":WBPackageReconciliation.objects.count(),
        },
        "ready_for_owner_decision":technical_ok and external_ok,
        "owner_decision_required":True,
        # Diagnostic only, never a signature authorizing launch.
        "public_go":False,
        "decision":decision,
    }
