"""Explicit bounded local aggregates: no credentials, seller payloads or commands."""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Count, Sum, Min
from django.utils import timezone

from billing.models import (AccessGrant, OwnerAISettings, OwnerMCPSettings,
    OwnerOperationsSettings, OwnerTariffOffer, OwnerAPIBudgetPolicy, MarketplaceAPIAttempt,
    WBPackageReconciliation, WBRateWindow, WBWriteJournal, SubscriptionPayment, PaymentRefundAttempt)
from billing.release_readiness import release_report
from billing.api_usage import usage_report
from guard.models import (AssistantAIRequest, GuardAccount, GuardEvent, Upload, WBManualPriceEdit,
                          SmartActionProposal, OwnerMCPAudit)
from push.models import PushDelivery
from .owner_auth import authorize_call
from .runtime_evidence import read_status


def _stamp(value):
    return value.isoformat() if value is not None else None


def system_status():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        database_ok = cursor.fetchone() == (1,)
    ai = OwnerAISettings.objects.filter(pk=1).first()
    mcp = OwnerMCPSettings.runtime()
    ops = OwnerOperationsSettings.runtime()
    return {"as_of": _stamp(timezone.now()), "database_responding": database_ok,
        "active_sellers": get_user_model().objects.filter(is_active=True,is_superuser=False).count(),
        "wb_stores": GuardAccount.objects.filter(marketplace="wb").count(),
        "ozon_stores": GuardAccount.objects.filter(marketplace="ozon").count(),
        "wb_network_allowed": bool(settings.SAAS_WB_NETWORK_ENABLED),
        "wb_write_allowed": bool(settings.SAAS_WB_NETWORK_ENABLED and not settings.SAAS_WB_READ_ONLY),
        "seller_mcp_enabled": bool(mcp and mcp.enabled),
        "ai_enabled": bool(ai and ai.ai_enabled),
        "guard_checks_enabled": bool(ops and ops.guard_checks_enabled),
        "smart_chat_ready": bool(settings.NOSALE_SMART_CHAT_READY),
        "smart_voice_ready": bool(settings.NOSALE_SMART_VOICE_READY),
        "worker_runtime": "see_owner_runtime_evidence",
        "external_provider_health": "not_checked", "backup_restore": "not_verified_here"}


def queue_status():
    now = timezone.now()
    jobs = WBManualPriceEdit.objects
    counts = dict(jobs.values("state").annotate(n=Count("pk")).values_list("state","n"))
    return {"as_of": _stamp(now),
        "manual_price_jobs": {state: counts.get(state,0) for state in
            ("queued", "ready", "sending", "submitted", "conflict", "unknown", "failed", "partial", "confirmed")},
        "oldest_active_job": _stamp(jobs.filter(state__in=("queued","ready","sending","submitted","conflict")).aggregate(
            oldest=Min("created_at"))["oldest"]),
        "pending_uploads": Upload.objects.filter(status__in=("pending","unknown")).count(),
        "write_journal_holds": WBWriteJournal.objects.count(),
        "rate_window_holds": WBRateWindow.objects.filter(pending_request__isnull=False).count(),
        "pending_notifications": PushDelivery.objects.filter(state__in=("pending","failed")).count(),
        "smart_unapproved": SmartActionProposal.objects.filter(approved_at__isnull=True,cancelled_at__isnull=True,expires_at__gt=now).count(),
        "local_only": True}


def api_economy():
    now = timezone.now()
    # Read a bounded recent sample rather than scan an unbounded activity ledger.
    recent = list(MarketplaceAPIAttempt.objects.filter(started_at__gte=now-timedelta(hours=24))
        .order_by("-started_at", "-pk").values("marketplace","status","signed","units")[:1001])
    truncated = len(recent)>1000
    sample = recent[:1000]
    policy = OwnerAPIBudgetPolicy.objects.filter(pk=1).first()
    # Reuse canonical shared-package calculation; disclose only aggregate result.
    economics = usage_report(now=now, limit=1000)
    month = now.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    reserved = AssistantAIRequest.objects.filter(created_at__gte=month).aggregate(total=Sum("reserved_kopeks"))["total"] or 0
    ai = OwnerAISettings.objects.filter(pk=1).first()
    return {"as_of": _stamp(now), "window_hours":24, "sample_size":len(sample), "truncated":truncated,
        "signed_2xx":sum(bool(r["signed"] and r["status"] is not None and 200<=r["status"]<300) for r in sample),
        "http_429":sum(r["status"]==429 for r in sample),
        "known_units":sum(r["units"] or 0 for r in sample),
        "unknown_unit_rows":sum(r["units"] is None for r in sample),
        "package_liability_rub":economics["package_liability_rub"],
        "economics_period_start":economics["start"].isoformat(),
        "economics_period_end":economics["end"].isoformat(),
        "economics_truncated":economics["truncated"],
        "economics_unknown_units":economics["unknown_units"],
        "configured_service_limit_kopeks":policy.service_kopeks if policy and policy.enabled else None,
        "provider_report_count": WBPackageReconciliation.objects.count(),
        "provider_spend_verified":False,
        "budget_enabled":bool(policy and policy.enabled),
        "emergency_stop":bool(policy and policy.emergency_stop),
        "ai_reserved_kopeks":reserved, "ai_monthly_limit_kopeks":ai.monthly_budget_kopeks if ai else 0}


def billing_status():
    offers = {item.slug:{"enabled":item.enabled,"price_kopeks":item.price_kopeks}
        for item in OwnerTariffOffer.objects.filter(slug__in=("standard","smart"))}
    now=timezone.now()
    return {"as_of":_stamp(now),"offers":offers,
        "active_grants":AccessGrant.objects.filter(starts_at__lte=now,ends_at__gt=now,revoked_at__isnull=True).count(),
        "pending_payments":SubscriptionPayment.objects.filter(status="pending").count(),
        "confirmed_refunds":PaymentRefundAttempt.objects.filter(status="confirmed").count(),
        "acquiring_enabled":bool(settings.TOCHKA_BILLING_ENABLED),
        "fiscalization_confirmed":bool(settings.NOSALE_FISCALIZATION_CONFIRMED),
        "live_bank_checked":False}


def readiness():
    report=release_report()
    return {"as_of":report["as_of"],"decision":report["decision"],"public_go":False,
        "checks":[{"id":r["id"],"ok":r["ok"]} for r in report["checks"]],
        "external_evidence_required":[r["id"] for r in report["external_evidence"] if not r["satisfied"]],
        "historical_evidence_pass":[r["id"] for r in report["external_evidence"] if r["satisfied"]],
        "ready_for_owner_decision":report["ready_for_owner_decision"]}


def events():
    now=timezone.now()
    allowed=("check","price_changed","submitted","confirmed","upload_error","rule")
    rows=list(GuardEvent.objects.filter(created_at__gte=now-timedelta(hours=24))
        .order_by("-created_at","-pk").values_list("kind",flat=True)[:1001])
    counts={kind:sum(value==kind for value in rows[:1000]) for kind in allowed}
    counts["other"]=len(rows[:1000])-sum(counts.values())
    return {"as_of":_stamp(now),"window_hours":24,"sample_size":len(rows[:1000]),
            "truncated":len(rows)>1000,"counts":counts,"raw_messages_excluded":True}


REGISTRY = {"owner_system_status":system_status,"owner_queue_status":queue_status,
    "owner_api_economy":api_economy,"owner_billing_status":billing_status,
    "owner_release_readiness":readiness,"owner_event_summary":events,
    "owner_runtime_evidence":read_status}


def invoke(raw, name):
    if name not in REGISTRY:
        raise PermissionError("Tool unavailable")
    receipt=authorize_call(raw,name)
    try:
        result=REGISTRY[name]()
    except Exception:
        OwnerMCPAudit.objects.filter(pk=receipt).update(outcome="failed")
        raise RuntimeError("Owner diagnostic unavailable") from None
    OwnerMCPAudit.objects.filter(pk=receipt).update(outcome="success")
    return result
