"""Read-only Smart acceptance evidence. Never activates capabilities or calls providers."""
from datetime import timedelta
from django.conf import settings
from django.db.models import Count,Q,Sum
from django.utils import timezone
from guard.models import (AssistantAIRequest,SmartAdPauseReceipt,SmartReplyReceipt,
    SmartCardEditReceipt)
from . import api_usage,api_budget
from .access import capabilities_for_plan
from .models import (OwnerTariffOffer,OwnerTariffLimitSelection,OwnerAPIBudgetPolicy,
    OwnerAISettings,OwnerAIGatewayConnection,OwnerWBServiceSecret,MarketplacePriceSelection,
    MarketplaceAPIAttempt,WBPackageReconciliation,WBWriteJournal,WBRateWindow)

# Code admission registry; documentary availability is not live seller permission.
# Exact verb distinguishes read-only POST and advertising GET write.
# Last checked against merged adapter contracts, not an external availability probe.
METHODS=(
    ("economics","finance-api","POST","/api/finance/v1/sales-reports/detailed","read"),
    ("promotions","dp-calendar-api","GET","/api/v1/calendar/promotions","read"),
    ("promotions","dp-calendar-api","GET","/api/v1/calendar/promotions/details","read"),
    ("promotions","dp-calendar-api","GET","/api/v1/calendar/promotions/nomenclatures","read"),
    ("promotions","dp-calendar-api","POST","/api/v1/calendar/promotions/upload","write"),
    ("ads","advert-api","GET","/api/advert/v3/adverts","read"),
    ("ads","advert-api","GET","/api/advert/v4/fullstats","read"),
    ("ads","advert-api","POST","/api/advert/v2/budget","read"),
    ("ads","advert-api","GET","/adv/v0/pause","write"),
    ("analytics","seller-analytics-api","POST","/api/analytics/v3/sales-funnel/products","read"),
    ("analytics","seller-analytics-api","POST","/api/analytics/v3/sales-funnel/products/history","read"),
    ("analytics","seller-analytics-api","POST","/api/v2/search-report/product/search-texts","read"),
    ("fulfillment","seller-analytics-api","POST","/api/v2/stocks-report/products/products","read"),
    ("fulfillment","seller-analytics-api","POST","/api/analytics/v1/stocks-report/wb-warehouses","read"),
    ("fulfillment","seller-analytics-api","POST","/api/analytics/v1/order-feed","read"),
    ("fulfillment","supplies-api","POST","/api/v1/supplies","read"),
    ("content","content-api","POST","/content/v2/get/cards/list","read"),
    ("content","content-api","GET","/content/v2/object/charcs/{subjectId}","read"),
    ("content","content-api","POST","/content/v2/cards/error/list","read"),
    ("content","content-api","POST","/content/v2/cards/update","write"),
    ("feedback","feedbacks-api","GET","/api/v1/questions","read"),
    ("feedback","feedbacks-api","GET","/api/v1/feedbacks","read"),
    ("feedback","feedbacks-api","GET","/api/v1/question","read"),
    ("feedback","feedbacks-api","GET","/api/v1/feedback","read"),
    ("feedback","feedbacks-api","PATCH","/api/v1/questions","write"),
    ("feedback","feedbacks-api","POST","/api/v1/feedbacks/answer","write"),
)
VERTICALS=(
    ("execution","R6.1 — подтверждение действий",("NOSALE_SMART_ACTION_PROPOSALS_READY",)),
    ("economics","R6.2 — экономика и акции",("NOSALE_WB_FINANCE_ENABLED","NOSALE_WB_FINANCE_PERIOD_READY","NOSALE_SMART_PROMO_ECONOMICS_READY","NOSALE_SMART_PROMO_ACTION_READY")),
    ("ads","R6.3 — реклама",("NOSALE_SMART_ADS_READY","NOSALE_SMART_ADS_PAUSE_READY")),
    ("analytics","R6.4 — аналитика",("NOSALE_SMART_ANALYTICS_READY",)),
    ("fulfillment","R6.5 — остатки и поставки",("NOSALE_SMART_FULFILLMENT_READY",)),
    ("content","R6.6 — карточки и ответы",("NOSALE_SMART_CONTENT_READY","NOSALE_SMART_REPLY_READY","NOSALE_SMART_CARD_EDIT_READY")),
    ("chat","R6.7 — чат",("NOSALE_SMART_CHAT_READY",)),
    ("voice","R6.8 — голос",("NOSALE_SMART_VOICE_READY","NOSALE_STT_COST_CAP_CONFIRMED")),
    ("pwa","R6.9 — PWA",()),
    ("owner_mcp","R6.10 — Owner MCP (отдельный контур)",("NOSALE_OWNER_MCP_READY",)),
)
EXTERNAL=(
    ("standard","Отдельная приёмка Standard, действующая защита и восстановление"),
    ("exact_head","Финальный SHA, полный CI, независимая проверка и rollback"),
    ("provider","Атрибуция сервиса WB, права и реальные лимиты на контролируемом магазине"),
    ("vertical_reads","Реальные read-only проверки по каждому заявленному методу/категории, включая Джем"),
    ("vertical_writes","Отдельно разрешённые записи, независимый readback, ошибки и модерация"),
    ("cost","Сверка расходов WB и AI Platform, инфраструктура, комиссии и нагрузка"),
    ("privacy","Условия WB, хранение/удаление данных, согласия и проверка отсутствия PII в AI"),
    ("devices","Живые браузеры/PWA, запись голоса и качество ответа"),
    ("commercial","Утверждение владельцем состава, квот, цены, оферты и процедуры возврата"),
    ("go","Отдельное решение владельца о запуске"),
)
LIMITATIONS=(
    "Реклама: подтверждаемая пауза, не запуск, ставки или пополнение.",
    "Остатки/поставки/заказы: чтение, не прямые операции исполнения.",
    "Карточки: название и описание; характеристики — локальный предпросмотр.",
    "Ответы: первая отправка и проверка статуса; не редактирование ответов.",
    "Чаты покупателей, изменение документов и внешнее Seller MCP не входят в обязательную приёмку.",
)

def _item(code,ok,evidence):
    return {"id":code,"ok":bool(ok),"evidence":evidence}

def smart_report(*,now=None):
    from .api_budget import exposure_expression
    now=now or timezone.now()
    start=now-timedelta(days=30)
    # Strictly bounded SQL group count: only the fixed registry endpoints.
    labels={host+":"+path for _,host,_,path,_ in METHODS}
    qs=MarketplaceAPIAttempt.objects.filter(marketplace="wb",started_at__gte=start,started_at__lte=now,
                                            endpoint__in=labels)
    observations={(x["method"],x["endpoint"]):x for x in qs.values("method","endpoint").annotate(
        attempts=Count("id"),
        signed_ok=Count("id",filter=Q(signed=True,outcome="ok",status__gte=200,status__lt=300,
                                      customer_id__isnull=False,store_id__isnull=False)&~Q(provider_store_key="")),
        unknown=Count("id",filter=Q(classification="unknown")|Q(status__isnull=True)|
            Q(outcome="pending")|Q(classification="paid",units__isnull=True)),
        limited=Count("id",filter=Q(status=429)),
        reserved=Sum(exposure_expression()),
    )}
    selected=MarketplacePriceSelection.objects.select_related("revision").filter(marketplace="wb",
        revision__marketplace="wb",revision__effective_date__lte=timezone.localdate(now)).first()
    methods=[]
    revision=selected.revision if selected else None
    for group,host,method,path,mode in METHODS:
        label=host+":"+path
        # Same classification function as live accounting. No request or secret access.
        classification,_,rule=api_usage.classify_revision("wb",method,path.replace("{subjectId}","1"),
            label,revision,today=timezone.localdate(now))
        row=observations.get((method,label),{})
        methods.append({"group":group,"method":method,"endpoint":label,"mode":mode,
            "classification":classification,"package":rule["package"] if rule else None,
            "basis":rule["basis"] if rule else None,"package_size":rule["size"] if rule else None,
            "package_price_kopecks":rule["price_kopecks"] if rule else None,
            "attempts":row.get("attempts",0),"signed_ok":row.get("signed_ok",0),
            "unknown":row.get("unknown",0),"limited":row.get("limited",0),
            "reserved_kopecks":row.get("reserved") or 0,
            "shared_with_standard":path in ("/api/v1/calendar/promotions","/api/v1/calendar/promotions/details",
                         "/api/v1/calendar/promotions/nomenclatures","/api/v1/calendar/promotions/upload",
                         "/content/v2/get/cards/list","/api/finance/v1/sales-reports/detailed")})
    flags=[{"id":key,"label":label,"flags":[{"name":flag,"enabled":bool(getattr(settings,flag,False))} for flag in names],
            "configured":all(bool(getattr(settings,flag,False)) for flag in names) if names else None}
           for key,label,names in VERTICALS]
    offers={x.slug:x for x in OwnerTariffOffer.objects.filter(slug__in=("standard","smart"))}
    standard=offers.get("standard");smart=offers.get("smart")
    limits=OwnerTariffLimitSelection.objects.select_related("revision").filter(
        offer_id="smart",revision__offer_id="smart").first()
    cap=limits.revision if limits else None
    budget=OwnerAPIBudgetPolicy.objects.filter(pk=1).first()
    ai=OwnerAISettings.objects.filter(pk=1).first()
    gateway=OwnerAIGatewayConnection.objects.filter(pk=1).first()
    model_verified=bool(ai and gateway and gateway.configured and gateway.last_check_ok is True
                        and isinstance(gateway.catalog_tool_models,list) and ai.gateway_model_id in gateway.catalog_tool_models)
    month=api_budget.month_start(now)
    ai_usage=AssistantAIRequest.objects.filter(created_at__gte=month,created_at__lte=now).aggregate(
        calls=Count("pk"),reserved=Sum("reserved_kopeks"),pending=Count("pk",filter=Q(status="reserved")))
    holds=[]
    for name,model,states in (
        ("ads",SmartAdPauseReceipt,("sending","submitted","unknown")),
        ("replies",SmartReplyReceipt,("sending","submitted","unknown","moderation")),
        ("cards",SmartCardEditReceipt,("sending","submitted","unknown")),
    ):
        active=model.objects.filter(state__in=states)
        orphan_unsent=model.objects.filter(proposal__isnull=True,state__in=("prepared","ready"))
        holds.append({"kind":name,"count":active.count(),"orphaned":active.filter(proposal__isnull=True).count(),
            "orphan_unsent":orphan_unsent.count()})
    unknown_methods=sum(m["classification"]=="unknown" for m in methods)
    no_observations=sum(not m["signed_ok"] for m in methods)
    unresolved=sum(x["count"]+x["orphan_unsent"] for x in holds)
    orphan_payloads=SmartCardEditReceipt.objects.filter(proposal__isnull=True).exclude(encrypted_plan="").count()
    checks=[
        _item("standard_unchanged",standard and standard.enabled and standard.price_kopeks==59900
              and "discount_guard" in capabilities_for_plan("standard"),"Standard 599 RUB; existing entitlement"),
        _item("smart_hidden",smart is None or not smart.enabled,"Smart not on public sale"),
        _item("access",settings.SAAS_ACCESS_ENFORCED,"Grant enforcement"),
        _item("wb_connection",settings.SAAS_WB_NETWORK_ENABLED and settings.SAAS_WB_SHARED_PRICE_GATE_READY
              and OwnerWBServiceSecret.objects.filter(pk=1,enabled=True).exclude(encrypted_secret="").exists(),
              "WB network, shared rate gate and configured signing; provider attribution separate"),
        _item("price_coverage",selected is not None and not unknown_methods,
              f"unknown methods={unknown_methods}/{len(methods)}; historical price revision not an invoice"),
        _item("signed_observations",not no_observations,
              f"methods without attributed signed local success={no_observations}/{len(methods)}; shared methods not Smart attribution"),
        _item("smart_limits",cap is not None and all(getattr(cap,key) is not None and getattr(cap,key)>0
              for key in ("max_stores","max_products","min_price_minutes","min_promotion_minutes","monthly_api_kopecks")),
              "Explicit bounded Smart tariff revision; no automatic activation"),
        _item("api_budget",budget and budget.enabled and not budget.emergency_stop
              and budget.service_kopecks is not None and budget.service_kopecks>0,
              "Global service budget cap; unknown methods blocked under caps"),
        _item("protection_budget",budget and budget.enabled and budget.service_kopecks and
              0<budget.protection_reserve_percent<=100,
              "Owner-confirmed reserve for base operations; no live SLA or provider cost proof"),
        _item("ai_budget",ai and ai.ready_for_gateway and ai.ai_platform_cost_cap_confirmed and model_verified
              and (ai_usage["reserved"] or 0)<ai.monthly_budget_kopeks,
              "Local reserve and historically verified tool model; actual spend separate"),
        _item("voice_budget",settings.NOSALE_STT_COST_CAP_CONFIRMED and bool(settings.NOSALE_STT_URL)
              and bool(settings.NOSALE_STT_TOKEN) and settings.NOSALE_STT_RESERVE_KOPEKS>0,
              "Voice configured and cost cap confirmed locally"),
        _item("reconciliation",WBPackageReconciliation.objects.filter(end_date__gte=timezone.localdate(now)-timedelta(days=30),
              end_date__lte=timezone.localdate(now),provider_charge_kopecks__isnull=False).exists(),
              "Recent owner-entered charge observation, not verified settlement"),
        _item("receipt_privacy",not orphan_payloads,f"Detached encrypted card plans={orphan_payloads}"),
        _item("unresolved",not unresolved and not WBWriteJournal.objects.exists()
              and not WBRateWindow.objects.filter(pending_request__isnull=False).exists(),
              f"Smart unresolved sends={unresolved}; shared write/rate holds checked"),
        _item("vertical_flags",all(v["configured"] is not False for v in flags if v["id"]!="owner_mcp"),
              "Technical rollout flags only; PWA and Owner MCP separately accepted"),
    ]
    return {"as_of":now.isoformat(),"window_start":start.isoformat(),
        "scope":"Smart WB source acceptance; Standard 599 RUB unchanged; external Seller MCP optional",
        "checks":checks,"verticals":flags,"methods":methods,"holds":holds,"limitations":list(LIMITATIONS),
        "price_revision":selected.revision.source_sha256 if selected else None,
        "price_date":selected.revision.effective_date.isoformat() if selected else None,
        "smart_limits":{k:getattr(cap,k) if cap else None for k in ("max_stores","max_products","min_price_minutes",
            "min_promotion_minutes","monthly_api_kopecks")},
        "ai":{"calls":ai_usage["calls"],"reserved_kopecks":ai_usage["reserved"] or 0,
              "pending":ai_usage["pending"],"budget_kopecks":ai.monthly_budget_kopeks if ai else None,
              "actual_cost_verified":False},
        "local_smart_method_attempts":sum(m["attempts"] for m in methods),
        "external_evidence":[{"id":key,"requirement":label,"verified_locally":False} for key,label in EXTERNAL],
        "public_go":False,
        "decision":"NO_GO_EXTERNAL_ACCEPTANCE_REQUIRED" if all(x["ok"] for x in checks) else "NO_GO_TECHNICAL_AND_EXTERNAL"}
