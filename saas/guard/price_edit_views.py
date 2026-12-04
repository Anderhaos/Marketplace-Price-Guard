"""Compact seller price edit preview/confirmation; HTTP never writes to WB."""
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from uuid import UUID

from .manual_price_edits import EditError, prepare_preview, confirm_preview, cancel_edit
from .stores import owned_store, SESSION_KEY
from .views import _dashboard_redirect, _scheduled_wb_due
from .wb_price_edits import MAX_PRICE


class PriceEditForm(forms.Form):
    price = forms.IntegerField(min_value=1,max_value=MAX_PRICE,required=False)
    discount = forms.IntegerField(min_value=0,max_value=99,required=False)


@login_required
@never_cache
@require_POST
def price_edit(request):
    if not request.user.is_active or request.user.is_superuser:
        return HttpResponseForbidden("Только кабинет продавца")
    account = owned_store(request, request.POST.get("store_id"), marketplace="wb")
    request.session[SESSION_KEY] = account.pk
    action = request.POST.get("action")
    try:
        if action == "preview":
            form = PriceEditForm(request.POST)
            if not form.is_valid():
                raise EditError("Введите целую цену в рублях и скидку от 0 до 99%.")
            ids = request.POST.getlist("nm_id")
            if len(ids) > 1000 or any(not nm.isascii() or not nm.isdecimal() or len(nm)>19 for nm in ids):
                raise EditError("Некорректный выбор товаров.")
            token, rows = prepare_preview(account, [int(nm) for nm in ids], **form.cleaned_data)
            return render(request,"guard/price_edit_preview.html",{"account":account,"price_edit_token":token,
                "rows":rows,"return_url":_dashboard_redirect(request).url,"filter_name":request.POST.get("dashboard_filter","all"),
                "sort_name":request.POST.get("dashboard_sort","default"),
                "promotion_selection":{"id":request.POST.get("promotion_id",""),"scope":request.POST.get("promotion_scope","")}})
        if action == "confirm":
            if request.POST.get("confirmed") != "1":
                raise EditError("Подтвердите выбранные изменения.")
            signed = request.POST.get("price_edit_token","")
            if len(signed) > 250000:
                raise EditError("Некорректное подтверждение.")
            job, created = confirm_preview(account,signed,_scheduled_wb_due)
            messages.info(request,"Изменения поставлены в очередь WB." if created else "Эта операция уже зарегистрирована.")
        elif action == "cancel":
            try:
                job_id = UUID(request.POST.get("job_id",""))
            except ValueError:
                raise EditError("Некорректная операция.") from None
            cancel_edit(account,job_id)
            messages.success(request,"Операция отменена до отправки.")
        else:
            raise EditError("Неизвестное действие.")
    except (EditError, ValueError) as error:
        messages.error(request,str(error))
    return _dashboard_redirect(request)
