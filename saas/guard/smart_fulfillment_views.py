"""Seller-owned consent, manual read-only observations, revocation and CAS."""
from datetime import timedelta
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404,HttpResponseForbidden
from django.shortcuts import render,redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters,sensitive_variables
from django.views.decorators.http import require_http_methods
from billing import api_usage
from billing.marketplace_limits import lock_customer
from .models import GuardAccount,Product,SmartAnalyticsSnapshot,SmartFulfillmentSnapshot as Snapshot
from .stores import owned_store,selected_store
from .crypto import encrypt_token,decrypt_token
from .token_settings import requested as token_json_requested, result as token_result
from . import smart_fulfillment as f


def _source(account):
    return SmartAnalyticsSnapshot.objects.filter(account=account,identity=account.external_store_identity).first()


@sensitive_variables()
def _token(account,snap):
    if snap.kind=="analytics":
        source=_source(account)
        if not source or source.pk!=snap.analytics_source_id:
            raise f.FulfillmentError("Подключите аналитику магазина заново.")
        return f.check_token(account,decrypt_token(source.encrypted_token),"analytics")
    return f.check_token(account,decrypt_token(snap.encrypted_token),"supplies")


@sensitive_post_parameters("token")
@login_required
@never_cache
@require_http_methods(["GET","POST"])
@sensitive_variables()
def screen(request):
    user=request.user
    if not user.is_active or user.is_superuser:
        return HttpResponseForbidden()
    account=owned_store(request,request.POST.get("store_id"),marketplace="wb") if request.method=="POST" else (
        owned_store(request,request.GET.get("store_id"),marketplace="wb") if request.GET.get("store_id") else selected_store(request))
    if account.marketplace!="wb":
        raise Http404
    action=request.POST.get("action","")
    url=reverse("smart_fulfillment")+"?store_id="+str(account.pk)
    if request.method=="POST" and action in ("revoke_analytics","revoke_supplies"):
        with transaction.atomic():
            lock_customer(user.pk)
            Snapshot.objects.filter(account=account,kind=action.removeprefix("revoke_")).delete()
        if token_json_requested(request):
            return token_result(True,message="Отдельный доступ отключён.",state="revoked")
        return redirect(url)
    allowed=f.entitled(user)
    existing=Snapshot.objects.filter(account=account)
    if not allowed and (request.method!="GET" or not existing.exists()):
        return HttpResponseForbidden()
    if request.method=="POST":
        try:
            with transaction.atomic():
                lock_customer(user.pk)
                account=GuardAccount.objects.select_for_update().filter(pk=account.pk,user=user,marketplace="wb").first()
                if not account or not f.entitled(user):
                    raise Http404
                now=timezone.now()
                if action in ("connect_analytics","connect_supplies"):
                    if request.POST.get("consent")!="1":
                        raise f.FulfillmentError("Подтвердите отдельное согласие.")
                    kind=action.removeprefix("connect_")
                    source=None;cipher=""
                    if kind=="analytics":
                        source=_source(account)
                        if not source:
                            raise f.FulfillmentError("Сначала подключите токен в аналитике WB.")
                        f.check_token(account,decrypt_token(source.encrypted_token),kind)
                    else:
                        cipher=encrypt_token(f.check_token(account,request.POST.get("token","").strip(),kind))
                    Snapshot.objects.filter(account=account,kind=kind).delete()
                    Snapshot.objects.create(account=account,kind=kind,analytics_source=source,encrypted_token=cipher,
                                            identity=account.external_store_identity,consented_at=now)
                    if token_json_requested(request):
                        return token_result(True,message="Отдельный токен сохранён. Доступ проверяется при обновлении данных.")
                    return redirect(url)
                direction=None
                if action.startswith(("next_","prev_")):
                    direction,action=action.split("_",1)
                    if action not in f.PAGED:
                        raise f.FulfillmentError("Недопустимая страница.")
                kind=f.ACTIONS.get(action)
                if not kind:
                    raise f.FulfillmentError("Неизвестное действие.")
                snap=Snapshot.objects.select_for_update().filter(account=account,kind=kind,identity=account.external_store_identity).first()
                if not snap:
                    raise f.FulfillmentError("Подключите доступ.")
                if (snap.locked_until and snap.locked_until>now) or (snap.next_at and snap.next_at>now):
                    raise f.FulfillmentError("Дождитесь следующего разрешённого интервала.")
                nm=None
                prior=snap.reports.get(action,{})
                offset=0
                snapshot_time=None
                if direction:
                    old_offset=prior.get("offset",0)
                    if (not prior or type(old_offset) is not int or not 0<=old_offset<=f.MAX_OFFSET
                            or old_offset%f.LIMIT or not f.fresh(prior,action,prior.get("nm_id"),now)
                            or (direction=="next" and not prior.get("has_next"))
                            or (direction=="prev" and not old_offset)):
                        raise f.FulfillmentError("Страница недоступна или снимок устарел. Обновите отчёт.")
                    offset=old_offset+(f.LIMIT if direction=="next" else -f.LIMIT)
                    if action=="orders":
                        snapshot_time=prior.get("snapshot_time")
                        if not f._stamp(snapshot_time):
                            raise f.FulfillmentError("Снимок WB не подтверждён.")
                if kind=="analytics":
                    raw=str(prior.get("nm_id","")) if direction else request.POST.get("nm_id","")
                    if not raw.isascii() or not raw.isdecimal() or len(raw)>19:
                        raise f.FulfillmentError("Выберите активный товар.")
                    nm=int(raw)
                    if not f.analytics.id_ok(nm) or not Product.objects.filter(account=account,active=True,nm_id=nm).exists():
                        raise f.FulfillmentError("Товар не относится к выбранному магазину.")
                token=_token(account,snap)
                if not direction and not prior.get("offset") and not snap.last_error and not snap.locked_until and f.fresh(prior,action,nm,now):
                    messages.info(request,"Показан свежий сохранённый отчёт; запрос WB не выполнен.")
                    return redirect(url)
                lease=now+timedelta(minutes=2)
                snap.locked_until=lease;snap.next_at=now+timedelta(seconds=75)
                snap.save(update_fields=["locked_until","next_at"])
            current=Snapshot.objects.filter(pk=snap.pk,revision=snap.revision,locked_until=lease,
                account__user=user,account__external_store_identity=snap.identity,account__token_ciphertext=account.token_ciphertext)
            if kind=="analytics":
                current=current.filter(analytics_source_id=snap.analytics_source_id,
                                       analytics_source__identity=snap.identity)
            try:
                if not current.exists() or not f.entitled(user):
                    raise f.FulfillmentError("Доступ изменился.")
                with api_usage.use_scope(api_usage.scope_for(account)):
                    report=f.fetch(account,token,action,nm,offset=offset,snapshot_time=snapshot_time)
                if ((nm is not None and not Product.objects.filter(account=account,active=True,nm_id=nm).exists())
                        or not f.entitled(user) or not current.update(reports={**snap.reports,action:report},locked_until=None,last_error="")):
                    raise f.FulfillmentError("Доступ изменился. Ответ не сохранён.")
            except f.FulfillmentError as exc:
                current.update(locked_until=None,last_error=str(exc))
                raise
            messages.info(request,"Наблюдения WB сохранены.")
        except (f.FulfillmentError,ValueError) as exc:
            message=str(exc) if isinstance(exc,f.FulfillmentError) else "Данные недоступны."
            if token_json_requested(request) and action in ("connect_analytics","connect_supplies"):
                return token_result(False,message=message,status=400)
            messages.error(request,message)
        return redirect(url)
    connected={s.kind:s for s in existing}
    source=_source(account) if allowed and connected.get("analytics") else None
    active=list(Product.objects.filter(account=account,active=True).order_by("nm_id").values_list("nm_id",flat=True)[:f.CAP+1]) if allowed else []
    panels=[]
    if allowed:
        for action,kind in f.ACTIONS.items():
            snap=connected.get(kind)
            if not snap or not account.external_store_identity or snap.identity!=account.external_store_identity:
                continue
            if kind=="analytics" and (not source or snap.analytics_source_id!=source.pk):
                continue
            report=snap.reports.get(action,{})
            nm=report.get("nm_id")
            if nm is not None and not Product.objects.filter(account=account,active=True,nm_id=nm).exists():
                report={}
            fresh=bool(report and not snap.last_error and not snap.locked_until and f.fresh(report,action,nm))
            panels.append({"action":action,"kind":kind,"label":f.LABELS[action],"report":report,"fresh":fresh,
                           "paged":action in f.PAGED,"previous":fresh and bool(report.get("offset")),
                           "next":fresh and bool(report.get("has_next")),
                           "page_number":report.get("offset",0)//f.LIMIT+1,
                           "recommendation":f.recommendation(report,action) if fresh and not report.get("partial") else ""})
    return render(request,"guard/smart_fulfillment.html",{"account":account,"allowed":allowed,
        "analytics_connected":connected.get("analytics"),"supplies_connected":connected.get("supplies"),
        "products":active[:f.CAP],"truncated":len(active)>f.CAP,"panels":panels})
