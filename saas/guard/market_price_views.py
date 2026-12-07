from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from .market_price import enabled, watch, assess, GEO, query_for
from .models import Product, MarketPriceWatch
from .stores import owned_store

@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def market_price(request, store_id, nm_id):
    account = owned_store(request, store_id, marketplace="wb")
    product = get_object_or_404(Product, account=account, nm_id=nm_id, active=True)
    if not enabled(request.user):
        raise Http404
    if request.method == "POST":
        if request.POST.get("action") == "stop":
            MarketPriceWatch.objects.filter(product=product).delete()
        elif request.POST.get("action") == "watch":
            watch(product)
        return redirect("market_price", store_id=store_id, nm_id=nm_id)
    row = MarketPriceWatch.objects.filter(product=product).select_related("search").first()
    search = row.search if row else None
    return render(request, "guard/market_price.html", {"account": account, "product": product,
        "watching": bool(row), "assessment": assess(search, product), "geo": GEO, "can_watch": bool(query_for(product))})
