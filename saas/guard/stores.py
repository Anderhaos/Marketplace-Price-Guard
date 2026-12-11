"""Per-request seller-store selection. All access MUST be owner-scoped."""
from django.http import Http404
from django.shortcuts import get_object_or_404
from .models import GuardAccount

SESSION_KEY = "mpno_selected_store_id"


def selected_store(request):
    shops = GuardAccount.objects.filter(user=request.user).order_by("id")
    selected_id = request.session.get(SESSION_KEY)
    if selected_id is not None:
        try:
            selected = shops.filter(pk=int(selected_id)).first()
        except (ValueError, TypeError):
            selected = None
        if selected:
            return selected
        request.session.pop(SESSION_KEY, None)
    selected = shops.first()
    if selected is None:
        selected = GuardAccount.objects.create(user=request.user,interval_minutes=60)
    request.session[SESSION_KEY] = selected.pk
    return selected


def owned_store(request, store_id, *, marketplace=None):
    """Explicit target for independent store forms; never trust a session fallback."""
    try:
        pk = int(store_id)
    except (TypeError, ValueError, OverflowError):
        raise Http404("Unknown store")
    if not 0 < pk < 2**63:
        raise Http404("Unknown store")
    shops = GuardAccount.objects.filter(user=request.user)
    if marketplace:
        shops = shops.filter(marketplace=marketplace)
    return get_object_or_404(shops, pk=pk)
