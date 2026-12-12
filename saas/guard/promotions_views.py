"""Seller-only calendar UI; POST queues, GET renders cached evidence."""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseNotAllowed, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone

from billing.access import has_plan_capability
from .models import Product, PromotionSnapshot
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
    return render(request,"guard/promotions.html",{
        **presentation,"catalog_total":len(products),"catalog_over_limit":sum(p.current_discount>p.effective_discount for p in products),
        "economics_available":account.marketplace=="wb" and economics_entitled(request.user),
        "account":account,"snapshot":snapshot,"promotions":snapshot.promotions if snapshot else [],
        "wb_network_enabled":settings.SAAS_WB_NETWORK_ENABLED,
        "promotion_stale":bool(snapshot and snapshot.fetched_at and timezone.now()-snapshot.fetched_at>=AUTO_INTERVAL),
        "can_refresh":bool(account.marketplace=="wb" and account.token_ciphertext and
            account.initial_sync_completed_at and settings.SAAS_WB_NETWORK_ENABLED and not (snapshot and snapshot.refresh_requested)),
    })
