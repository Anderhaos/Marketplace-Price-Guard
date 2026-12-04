"""Store-scoped price floor rule; no WB request on form submission."""
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from billing.access import guard_is_permitted
from .models import GuardAccount, Product, GuardEvent
from .stores import owned_store, SESSION_KEY
from .views import _account_can_write, _dashboard_redirect, _scheduled_wb_due
from .wb_price_edits import MAX_PRICE


class FloorForm(forms.Form):
    price_floor_rub = forms.IntegerField(required=False,min_value=1,max_value=MAX_PRICE)


@login_required
@never_cache
@require_POST
def price_floor(request, nm_id):
    if not request.user.is_active or request.user.is_superuser:
        return HttpResponseForbidden("Только кабинет продавца")
    account = owned_store(request,request.POST.get("store_id"),marketplace="wb")
    request.session[SESSION_KEY] = account.pk
    form = FloorForm(request.POST)
    if "price_floor_rub" not in request.POST or not form.is_valid():
        messages.error(request,"Введите целую минимальную цену в рублях или очистите поле.")
        return _dashboard_redirect(request)
    floor = form.cleaned_data["price_floor_rub"]
    with transaction.atomic():
        current = GuardAccount.objects.select_for_update().get(pk=account.pk,user_id=request.user.pk,marketplace="wb")
        product = get_object_or_404(Product,account=current,nm_id=nm_id,active=True)
        if (not current.initial_sync_completed_at or not guard_is_permitted(current) or
                not (settings.SAAS_WB_READ_ONLY or _account_can_write(current))):
            messages.error(request,"Для изменения правила нужен действующий доступ.")
            return _dashboard_redirect(request)
        if product.currency != "RUB" and floor is not None:
            messages.error(request,"Минимальная цена доступна для товаров в рублях.")
            return _dashboard_redirect(request)
        if product.price_floor_rub == floor:
            messages.info(request,"Минимальная цена не изменена.")
            return _dashboard_redirect(request)
        if current.lock_until and current.lock_until > timezone.now():
            messages.info(request,"Идёт проверка WB. Сохраните правило после её завершения.")
            return _dashboard_redirect(request)
        product.price_floor_rub = floor
        product.save(update_fields=["price_floor_rub"])
        current.rules_version += 1
        fields = ["rules_version"]
        if current.enabled and not settings.SAAS_WB_READ_ONLY:
            current.check_requested = True
            current.next_check_at = _scheduled_wb_due(current,timezone.now())
            fields += ["check_requested","next_check_at"]
        current.save(update_fields=fields)
        message = f"Минимальная цена продавца: {floor} ₽." if floor is not None else "Минимальная цена удалена."
        GuardEvent.objects.create(account=current,nm_id=nm_id,kind="rule",message=message)
    messages.success(request,message+(" Защита применит правило при проверке." if current.enabled and not settings.SAAS_WB_READ_ONLY else " Сохранено в NoSale."))
    return _dashboard_redirect(request)
