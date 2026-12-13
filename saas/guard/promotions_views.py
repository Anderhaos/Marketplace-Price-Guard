"""Seller-only calendar UI; POST queues, GET renders cached evidence."""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseNotAllowed, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone

from billing.access import has_plan_capability
from .models import Product, PromotionSnapshot, WBManualPriceEdit
from .manual_price_edits import active_edit
from .wb_promotion_edits import profile_available
from billing.api_usage import scope_for
from billing.wb_write_journal import has_hold
from datetime import timedelta
from .promotion_presentation import build_promotion_presentation
from .stores import selected_store, owned_store, SESSION_KEY
from .promotion_sync import queue_promotion_refresh,AUTO_INTERVAL
from .promo_economics import entitled as economics_entitled


@login_required
def promotion_audit(request):
    if request.method not in ("GET","POST"):
        return HttpResponseNotAllowed(["GET","POST"])
    if request.user.is_superuser or not request.user.is_active:
        return HttpResponseForbidden("Только кабинет продавца")
    target=request.POST.get("store_id") if request.method=="POST" else None
    account=owned_store(request,target,marketplace="wb") if target is not None else selected_store(request)
    if target is not None:
        request.session[SESSION_KEY]=account.pk
    if not has_plan_capability(request.user.pk,"promotion_audit"):
        return render(request,"guard/assistant_access.html",{
            "access_title":"Контроль акций доступен с активной подпиской",
            "access_explanation":"Для просмотра акций требуется действующий пробный или оплаченный доступ.",
        },status=403)
    if request.method=="POST":
        if request.POST.get("action")!="refresh":
            return HttpResponseNotAllowed(["GET"])
        try:
            queue_promotion_refresh(account)
        except ValueError as exc:
            messages.error(request,str(exc))
        else:
            messages.info(request,"Синхронизация акций поставлена в очередь. Цены не изменяются.")
        return redirect("promotion_audit")
    snapshot=PromotionSnapshot.objects.filter(account=account).first() if account.marketplace=="wb" else None
    products=list(Product.objects.filter(account=account,active=True))
    presentation=build_promotion_presentation(snapshot.promotions if snapshot else [],
        selected_filter=request.GET.get("filter","all"), products=products,
        selected_period=request.GET.get("period","all"), selected_kind=request.GET.get("kind","all"))
    # Local saved evidence only; preview and worker repeat all price/rule,
    # grant, credential and provider admission checks before any write.
    operations = []
    can_enroll = False
    if account.marketplace == "wb":
        jobs = WBManualPriceEdit.objects.filter(account=account, agent_origin=False,
            rows__0__edit_kind="promotion")
        open_job = active_edit(account)
        recent = list(jobs.order_by("-created_at")[:10])
        if open_job and open_job.pk not in {job.pk for job in recent} and not open_job.agent_origin and open_job.rows and open_job.rows[0].get("edit_kind") == "promotion":
            recent = [open_job, *recent[:9]]
        operations = [dict(job=job, campaign=job.rows[0].get("promotion_name","Акция WB"),
            count=len(job.rows), cancellable=job.state in ("queued","ready","conflict"),
            pending=job.state in ("queued","ready","sending","submitted")) for job in recent]
        can_enroll = bool(settings.SAAS_WB_NETWORK_ENABLED and not account.wb_reconnecting
            and not open_job and profile_available(account) and not has_hold(scope_for(account)))
    now = timezone.now()
    for item in [*presentation["promotion_focus"], *presentation["promotion_other"]]:
        item["can_enroll_here"] = bool(can_enroll and item.get("type") == "regular"
            and item["period"] == "active" and item["candidates_at"]
            and now-timedelta(days=1) <= item["candidates_at"] <= now)
    return render(request,"guard/promotions.html",{
        **presentation,"promotion_operations":operations,"catalog_total":len(products),"catalog_over_limit":sum(p.current_discount>p.effective_discount for p in products),
        "economics_available":account.marketplace=="wb" and economics_entitled(request.user),
        "account":account,"snapshot":snapshot,"promotions":snapshot.promotions if snapshot else [],
        "wb_network_enabled":settings.SAAS_WB_NETWORK_ENABLED,
        "promotion_stale":bool(snapshot and snapshot.fetched_at and timezone.now()-snapshot.fetched_at>=AUTO_INTERVAL),
        "can_refresh":bool(account.marketplace=="wb" and account.token_ciphertext and
            account.initial_sync_completed_at and settings.SAAS_WB_NETWORK_ENABLED and not (snapshot and snapshot.refresh_requested)),
    })
