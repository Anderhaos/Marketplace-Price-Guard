"""Compact seller price edit preview/confirmation; HTTP never writes to WB."""
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from billing.access import guard_is_permitted
from billing.models import OwnerOperationsSettings
from .models import GuardAccount, Product, WBManualPriceEdit
import json
from django.shortcuts import render, redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_GET
from uuid import UUID

from .manual_price_edits import EditError, prepare_preview, prepare_special_preview, confirm_preview, cancel_edit, active_edit, resolve_conflict
from .stores import owned_store, SESSION_KEY
from .views import _dashboard_redirect, _scheduled_wb_due,_scheduled_wb_edit_due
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
    # Only an internal named destination, never a caller-provided URL.
    from_promotions = request.POST.get("return_to") == "promotions"
    return_response = redirect("promotion_audit") if from_promotions else _dashboard_redirect(request)
    try:
        if action in ("preview","preview_special","preview_promotion","preview_all"):
            form = PriceEditForm(request.POST)
            if not form.is_valid():
                raise EditError("Введите целую цену в рублях и скидку от 0 до 99%.")
            ids = request.POST.getlist("nm_id")
            if action == "preview_all":
                # Global discount is the complete active catalogue of this owned store,
                # never the visible page, client-supplied IDs, or a partial first 1000.
                if ids or form.cleaned_data["price"] is not None or form.cleaned_data["discount"] is None:
                    raise EditError("Для общей скидки укажите только процент скидки.")
                ids = [str(nm) for nm in Product.objects.filter(account=account, active=True)
                       .order_by("nm_id").values_list("nm_id", flat=True)[:1001]]
                if not ids:
                    raise EditError("Нет активных товаров для изменения.")
                if len(ids) > 1000:
                    raise EditError("Общая скидка поддерживает до 1000 товаров за операцию. Используйте пакетное изменение.")
            if len(ids) > 1000 or any(not nm.isascii() or not nm.isdecimal() or len(nm)>19 for nm in ids):
                raise EditError("Некорректный выбор товаров.")
            if action=="preview_promotion":
                from .wb_promotion_edits import prepare_promotion_preview
                promotion=request.POST.get("promotion_id","")
                if not promotion.isascii() or not promotion.isdecimal() or len(promotion)>18:
                    raise EditError("Выберите акцию WB.")
                token,rows=prepare_promotion_preview(account,int(promotion),[int(nm) for nm in ids])
            elif action=="preview_special":
                if len(ids)!=1:
                    raise EditError("Выберите один товар.")
                kind=request.POST.get("edit_kind")
                if kind=="size":
                    if form.cleaned_data["discount"] is not None or form.cleaned_data["price"] is None:
                        raise EditError("Введите только цену размера.")
                    raw_size=request.POST.get("size_id","")
                    if not raw_size.isascii() or not raw_size.isdecimal() or len(raw_size)>19:
                        raise EditError("Выберите размер.")
                    token,rows=prepare_special_preview(account,int(ids[0]),kind,form.cleaned_data["price"],int(raw_size))
                elif kind=="club":
                    if form.cleaned_data["price"] is not None or form.cleaned_data["discount"] is None:
                        raise EditError("Введите только скидку WB Клуба.")
                    token,rows=prepare_special_preview(account,int(ids[0]),kind,form.cleaned_data["discount"])
                else:
                    raise EditError("Неизвестный вид изменения.")
            else:
                token, rows = prepare_preview(account, [int(nm) for nm in ids], **form.cleaned_data)
            return render(request,"guard/price_edit_preview.html",{"account":account,"price_edit_token":token,
                "rows":rows,"return_url":return_response.url,"return_to_promotions":from_promotions,
                "filter_name":request.POST.get("dashboard_filter","all"),
                "sort_name":request.POST.get("dashboard_sort","default"),"inventory_query":request.POST.get("dashboard_query","")[:80],
                "promotion_selection":{"id":request.POST.get("promotion_id",""),"scope":request.POST.get("promotion_scope","")}})
        if action == "confirm":
            if request.POST.get("confirmed") != "1":
                raise EditError("Подтвердите выбранные изменения.")
            signed = request.POST.get("price_edit_token","")
            if len(signed) > 250000:
                raise EditError("Некорректное подтверждение.")
            job, created = confirm_preview(account,signed,_scheduled_wb_edit_due)
            messages.info(request,"Изменения поставлены в очередь WB." if created else "Эта операция уже зарегистрирована.")
        elif action == "resolve":
            raw=request.POST.get("choices","")
            if len(raw)>100000:
                raise EditError("Некорректный выбор.")
            try:
                job_id=UUID(request.POST.get("job_id",""))
                choices=json.loads(raw)
            except (ValueError,TypeError):
                raise EditError("Некорректный выбор.") from None
            resolve_conflict(account,job_id,request.POST.get("version",""),choices,_scheduled_wb_edit_due)
            messages.success(request,"Выбор сохранён. Синхронизация поставлена в очередь.")
        elif action == "sync":
            policy=OwnerOperationsSettings.runtime()
            if (not settings.SAAS_WB_NETWORK_ENABLED or not policy or not policy.guard_checks_enabled or
                    not account.initial_sync_completed_at or not account.token_ciphertext or not guard_is_permitted(account)):
                raise EditError("Синхронизация WB сейчас недоступна.")
            with transaction.atomic():
                current=GuardAccount.objects.select_for_update().get(pk=account.pk,user_id=request.user.pk,marketplace="wb")
                if not guard_is_permitted(current):
                    raise EditError("Нет действующего доступа.")
                current.check_requested=True
                current.next_check_at=_scheduled_wb_due(current,timezone.now())
                current.save(update_fields=["check_requested","next_check_at"])
                from .wb_quarantine import request_quarantine
                quarantine_queued=request_quarantine(current)
                from .promotion_sync import queue_promotion_refresh
                try:
                    queue_promotion_refresh(current)
                except ValueError:
                    promotions_queued=False
                else:
                    promotions_queued=True
            job=active_edit(current)
            parts=["Цены"]
            if quarantine_queued:
                parts.append("карантин")
            if promotions_queued:
                parts.append("акции")
            messages.info(request,", ".join(parts)+": синхронизация поставлена в очередь. Учитываем лимиты API.")
            if job and job.state=="conflict":
                response=_dashboard_redirect(request)
                response["Location"] += "#wb-conflicts"
                return response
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
    return return_response


@login_required
@never_cache
@require_GET
def price_edit_status(request):
    if not request.user.is_active or request.user.is_superuser:
        return HttpResponseForbidden("Только кабинет продавца")
    account=owned_store(request,request.GET.get("store_id"),marketplace="wb")
    if not guard_is_permitted(account):
        return HttpResponseForbidden("Нет доступа")
    try:
        job_id=UUID(request.GET.get("job_id",""))
    except ValueError:
        return JsonResponse({"error":"invalid id"},status=400)
    job=WBManualPriceEdit.objects.filter(pk=job_id,account=account).first()
    if not job:
        return JsonResponse({"error":"not found"},status=404)
    return JsonResponse({"state":job.state,"version":job.conflicts.get("version") if job.conflicts else None})
