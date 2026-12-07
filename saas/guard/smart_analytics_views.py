"""Manual analytics refresh, independent of price Guard cadence."""
from datetime import timedelta
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404,HttpResponseForbidden
from django.shortcuts import render,redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django.core.paginator import Paginator
from billing import api_usage
from billing.marketplace_limits import lock_customer
from .models import GuardAccount,Product,FinanceSnapshot,SmartAnalyticsSnapshot as Snapshot
from billing.access import has_plan_capability
from .promo_history import period_history
from .stores import owned_store,selected_store
from .crypto import encrypt_token,decrypt_token
from .token_settings import requested as token_json_requested, result as token_result
from . import smart_analytics as analytics

@sensitive_post_parameters("token")
@login_required
@never_cache
@require_http_methods(["GET","POST"])
def screen(request):
    user=request.user
    if not user.is_active or user.is_superuser: return HttpResponseForbidden()
    account=owned_store(request,request.POST.get("store_id"),marketplace="wb") if request.method=="POST" else (
        owned_store(request,request.GET.get("store_id"),marketplace="wb") if request.GET.get("store_id") else selected_store(request))
    if account.marketplace!="wb": raise Http404
    action=request.POST.get("action")
    url=reverse("smart_analytics")+"?store_id="+str(account.pk)
    if request.method=="POST" and action=="revoke":
        with transaction.atomic():
            lock_customer(user.pk)
            Snapshot.objects.filter(account=account).delete()
        if token_json_requested(request):
            return token_result(True,message="Отдельный доступ отключён.",state="revoked")
        return redirect(url)
    allowed=analytics.entitled(user)
    existing=Snapshot.objects.filter(account=account).first()
    if not allowed:
        if request.method=="GET" and existing:
            return render(request,"guard/smart_analytics.html",{"account":account,"connected":True,"allowed":False})
        return HttpResponseForbidden()
    if request.method=="POST":
        try:
            with transaction.atomic():
                lock_customer(user.pk)
                account=GuardAccount.objects.select_for_update().filter(pk=account.pk,user=user,marketplace="wb").first()
                if not account or not analytics.entitled(user): raise Http404
                snap=Snapshot.objects.select_for_update().filter(account=account).first()
                now=timezone.now()
                if action=="connect":
                    if request.POST.get("consent")!="1": raise analytics.AnalyticsError("Подтвердите отдельное согласие.")
                    token=analytics.check_token(account,request.POST.get("token","").strip())
                    if snap: snap.delete()
                    Snapshot.objects.create(account=account,identity=account.external_store_identity,
                        encrypted_token=encrypt_token(token),consented_at=now)
                    if token_json_requested(request):
                        return token_result(True,message="Отдельный токен сохранён. Доступ проверяется при обновлении данных.")
                    return redirect(url)
                if not snap or snap.identity!=account.external_store_identity: raise analytics.AnalyticsError("Подключите токен магазина.")
                if (snap.locked_until and snap.locked_until>now) or (snap.next_at and snap.next_at>now):
                    raise analytics.AnalyticsError("Дождитесь следующего разрешённого интервала.")
                if action not in ("refresh","more","search","history"): raise analytics.AnalyticsError("Недопустимое действие.")
                if action=="refresh":
                    ids=list(Product.objects.filter(account=account,active=True).order_by("nm_id").values_list("nm_id",flat=True)[:analytics.CAP+1])
                    cohort=ids[:analytics.CAP];truncated=len(ids)>analytics.CAP
                    if not cohort: raise analytics.AnalyticsError("Нет синхронизированных товаров.")
                    period=analytics.periods(now); offset=0
                else:
                    cohort=snap.cohort;truncated=snap.truncated;period=snap.period;offset=snap.offset
                    if not analytics.valid_periods(period,now): raise analytics.AnalyticsError("Обновите устаревший период.")
                if action=="more" and (offset>=len(cohort) or not snap.fetched_at or not timedelta(0)<=now-snap.fetched_at<=analytics.AGE):
                    raise analytics.AnalyticsError("Все страницы выборки уже запрошены или снимок устарел. Обновите воронку.")
                if action in ("search","history"):
                    raw=request.POST.get("nm_id","")
                    if action=="search" and request.POST.get("jam")!="1":
                        raise analytics.AnalyticsError("Подтвердите наличие подписки «Джем».")
                    if action=="history" and period!=analytics.periods(now):
                        raise analytics.AnalyticsError("Для истории по дням обновите текущий период.")
                    if not raw.isascii() or not raw.isdecimal() or len(raw)>19:
                        raise analytics.AnalyticsError("Подтвердите наличие подписки «Джем» и выберите товар.")
                    ids=[int(raw)]
                    if ids[0] not in cohort or not Product.objects.filter(account=account,active=True,nm_id=ids[0]).exists():
                        raise analytics.AnalyticsError("Товар не относится к выбранному магазину.")
                else:
                    ids=cohort[offset:offset+analytics.PAGE]
                    if set(ids)!=set(Product.objects.filter(account=account,active=True,nm_id__in=ids).values_list("nm_id",flat=True)):
                        raise analytics.AnalyticsError("Ассортимент изменился, обновите выборку.")
                token=analytics.check_token(account,decrypt_token(snap.encrypted_token))
                if not snap.last_error and not snap.locked_until:
                    if (action=="refresh" and snap.complete and snap.cohort==cohort and snap.period==period
                            and snap.fetched_at and timedelta(0)<=now-snap.fetched_at<=analytics.AGE):
                        messages.info(request,"Показана свежая сохранённая воронка; запрос WB не выполнен.")
                        return redirect(url)
                    if action in ("history","search") and analytics.detail_fresh(getattr(snap,action),ids[0],period,now):
                        messages.info(request,"Показан свежий сохранённый отчёт; запрос WB не выполнен.")
                        return redirect(url)
                lease=now+timedelta(minutes=2)
                snap.locked_until=lease;snap.next_at=now+timedelta(seconds=75)
                snap.save(update_fields=["locked_until","next_at"])
            current=Snapshot.objects.filter(pk=snap.pk,revision=snap.revision,locked_until=lease,
                account__user=user,account__external_store_identity=snap.identity,account__token_ciphertext=account.token_ciphertext)
            try:
                with api_usage.use_scope(api_usage.scope_for(account)):
                    rows=analytics.fetch(account,token,action if action in ("search","history") else "funnel",ids,period)
                now=timezone.now()
                if action in ("search","history"):
                    updates={action:{"nm_id":ids[0],"rows":rows,"period":period,"fetched_at":now.isoformat()}}
                else:
                    combined=(snap.rows if action=="more" else [])+rows
                    progress=offset+len(ids)
                    updates=dict(cohort=cohort,truncated=truncated,period=period,offset=progress,rows=combined,
                        complete=progress==len(cohort) and len(combined)==len(cohort) and not truncated,
                        fetched_at=snap.fetched_at if action=="more" else now,search={},history={})
                # A page may be read while products are removed. Do not publish
                # observations for a changed owned cohort.
                if (set(ids)!=set(Product.objects.filter(account=account,active=True,nm_id__in=ids).values_list("nm_id",flat=True))
                        or not analytics.entitled(user) or not current.update(**updates,locked_until=None,last_error="")):
                    raise analytics.AnalyticsError("Доступ изменился. Ответ не сохранён.")
            except analytics.AnalyticsError as exc:
                current.update(locked_until=None,last_error=str(exc))
                raise
            messages.info(request,"Наблюдения WB сохранены.")
        except (analytics.AnalyticsError,ValueError) as exc:
            message=str(exc) if isinstance(exc,analytics.AnalyticsError) else "Данные недоступны."
            if token_json_requested(request) and action=="connect":
                return token_result(False,message=message,status=400)
            messages.error(request,message)
        return redirect(url)
    visible=existing if existing and account.external_store_identity and existing.identity==account.external_store_identity else None
    stale=bool(visible and (not visible.fetched_at or not timedelta(0)<=timezone.now()-visible.fetched_at<=analytics.AGE or visible.last_error or visible.locked_until or not analytics.valid_periods(visible.period)))
    # Recheck current local ownership/activity on presentation too.
    active=set(Product.objects.filter(account=account,active=True,nm_id__in=visible.cohort).values_list("nm_id",flat=True)) if visible else set()
    changed=bool(visible and set(visible.cohort)!=active)
    stale=stale or changed
    rows=[{**row,"recommendation":analytics.recommendation(row) if not stale and visible.complete else ""} for row in visible.rows if row["nm_id"] in active] if visible else []
    page=Paginator(rows,25).get_page(request.GET.get("page"))
    finance={}
    if visible and has_plan_capability(user.pk,"finance_audit"):
        finance=period_history(account,FinanceSnapshot.objects.filter(account=account).first(),
            [row["nm_id"] for row in page.object_list],now=timezone.now())
    page.object_list=[{**row,"finance":finance.get("products",{}).get(row["nm_id"],{})} for row in page.object_list]
    return render(request,"guard/smart_analytics.html",{"account":account,"allowed":True,"connected":bool(existing),
        "snapshot":visible,"page":page,"stale":stale,"finance":finance,
        "history_fresh":bool(visible and not visible.last_error and not visible.locked_until and analytics.detail_fresh(visible.history,visible.history.get("nm_id"),visible.period,timezone.now()) and analytics.valid_periods(visible.period)),
        "search_fresh":bool(visible and not visible.last_error and not visible.locked_until and analytics.detail_fresh(visible.search,visible.search.get("nm_id"),visible.period,timezone.now()) and analytics.valid_periods(visible.period)),"can_more":bool(visible and visible.offset<len(visible.cohort) and analytics.valid_periods(visible.period))})
