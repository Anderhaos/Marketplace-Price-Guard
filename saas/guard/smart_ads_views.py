"""Manual bounded Smart advertising snapshot; revoke works even when disabled."""
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4,UUID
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
from .models import GuardAccount,SmartAdvertisingSnapshot as Snapshot
from .stores import owned_store,selected_store
from .crypto import encrypt_token,decrypt_token
from .token_settings import requested as token_json_requested, result as token_result
from . import smart_ads as ads, smart_ad_pause as pause
from . import agent_actions as agent
from .models import SmartAdPauseReceipt, SmartActionProposal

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
    url=reverse("smart_ads")+"?store_id="+str(account.pk)
    if request.method=="POST" and action=="revoke":
        with transaction.atomic():
            lock_customer(user.pk)
            Snapshot.objects.filter(account=account).delete()
            # Unsent proposals cannot survive a consent revoke; retain sent receipts.
            pending=SmartAdPauseReceipt.objects.filter(proposal__account=account,state__in=("prepared","ready"))
            SmartActionProposal.objects.filter(pk__in=pending.values("proposal_id")).update(cancelled_at=timezone.now())
            pending.update(state="cancelled")
        if token_json_requested(request):
            return token_result(True,message="Отдельный доступ отключён.",state="revoked")
        return redirect(url)
    allowed=ads.entitled(user)
    existing=Snapshot.objects.filter(account=account).first()
    if not allowed:
        if request.method=="GET" and existing:
            return render(request,"guard/smart_ads.html",{"account":account,"connected":True,"allowed":False})
        return HttpResponseForbidden()
    if request.method=="POST" and action in ("pause_prepare","pause_preflight","pause_confirm","pause_verify","pause_cancel"):
        try:
            scope={"user_id":user.pk,"store_id":account.pk}
            if action=="pause_prepare":
                raw=request.POST.get("campaign","")
                if not raw.isascii() or not raw.isdecimal() or len(raw)>19: raise ads.AdsError("Неизвестная кампания.")
                pause.prepare(**scope,campaign=int(raw),request_id=UUID(request.POST.get("request_id","")))
            else:
                pid=UUID(request.POST.get("proposal_id",""))
                if action=="pause_preflight": pause.preflight(**scope,pid=pid)
                elif action=="pause_confirm": pause.confirm(**scope,pid=pid,confirmed=request.POST.get("confirmed")=="1")
                elif action=="pause_verify": pause.verify(**scope,pid=pid)
                else: pause.cancel(**scope,pid=pid)
        except (ads.AdsError,agent.ActionUnavailable,ValueError,TypeError) as exc:
            messages.error(request,str(exc) if isinstance(exc,(ads.AdsError,agent.ActionUnavailable)) else "Некорректное предложение.")
        return redirect(url+"#ad-pauses")
    if request.method=="POST":
        try:
            with transaction.atomic():
                lock_customer(user.pk)
                account=GuardAccount.objects.select_for_update().filter(pk=account.pk,user=user,marketplace="wb").first()
                if not account or not ads.entitled(user): raise Http404
                snap=Snapshot.objects.select_for_update().filter(account=account).first()
                now=timezone.now()
                if action=="connect":
                    if request.POST.get("consent")!="1": raise ads.AdsError("Подтвердите отдельное согласие.")
                    token=ads.check_token(account,request.POST.get("token","").strip())
                    if snap:
                        pending=SmartAdPauseReceipt.objects.filter(proposal__account=account,state__in=("prepared","ready"))
                        SmartActionProposal.objects.filter(pk__in=pending.values("proposal_id")).update(cancelled_at=now)
                        pending.update(state="cancelled")
                        snap.delete()
                    Snapshot.objects.create(account=account,identity=account.external_store_identity,
                        encrypted_token=encrypt_token(token),consented_at=now)
                    if token_json_requested(request):
                        return token_result(True,message="Отдельный токен сохранён. Доступ проверяется при обновлении данных.")
                    return redirect(url)
                if not snap or snap.identity!=account.external_store_identity: raise ads.AdsError("Подключите токен магазина.")
                if (snap.locked_until and snap.locked_until>now) or (snap.next_at and snap.next_at>now):
                    raise ads.AdsError("Дождитесь следующего разрешённого интервала.")
                if action not in ("refresh","more","stats","budget"): raise ads.AdsError("Недопустимое действие.")
                campaign=None; cursor=""
                if action=="more":
                    if snap.complete or not snap.cursor or len(snap.campaigns)+ads.PAGE>ads.MAX_CAMPAIGNS:
                        raise ads.AdsError("Продолжение списка недоступно.")
                    cursor=snap.cursor
                if action in ("stats","budget"):
                    raw=request.POST.get("campaign","")
                    if not raw.isascii() or not raw.isdecimal() or len(raw)>19: raise ads.AdsError("Неизвестная кампания.")
                    campaign=int(raw)
                    valid=(7,9,11) if action=="stats" else (4,9,11)
                    if not any(row["id"]==campaign and row["status"] in valid for row in snap.campaigns):
                        raise ads.AdsError("Кампания недоступна для выбранного отчёта.")
                token=ads.check_token(account,decrypt_token(snap.encrypted_token))
                lease=now+timedelta(minutes=2)
                snap.locked_until=lease; snap.next_at=now+timedelta(seconds=75)
                snap.save(update_fields=["locked_until","next_at"])
            current=Snapshot.objects.filter(pk=snap.pk,revision=snap.revision,locked_until=lease,
                account__user=user,account__external_store_identity=snap.identity,account__token_ciphertext=account.token_ciphertext)
            try:
                with api_usage.use_scope(api_usage.scope_for(account)):
                    data=ads.fetch(account,token,"catalog" if action in ("refresh","more") else action,cursor=cursor,campaign=campaign)
                now=timezone.now(); updates={}
                if action in ("refresh","more"):
                    rows,nxt=data
                    old=snap.campaigns if action=="more" else []
                    hashes=snap.cursor_hashes if action=="more" else []
                    digest=sha256(nxt.encode()).hexdigest() if nxt else ""
                    if set(x["id"] for x in old)&set(x["id"] for x in rows) or digest and digest in hashes or len(old+rows)>ads.MAX_CAMPAIGNS:
                        raise ads.AdsError("Список изменился; обновите с начала.")
                    updates=dict(campaigns=old+rows,cursor=nxt,cursor_hashes=hashes+[digest] if digest else hashes,
                        complete=not nxt,fetched_at=now,stats={},budget={})
                else:
                    updates[action]={**data,"fetched_at":now.isoformat()}
                if not ads.entitled(user) or not current.update(**updates,locked_until=None,last_error=""):
                    raise ads.AdsError("Доступ или магазин изменились. Ответ не сохранён.")
            except ads.AdsError as exc:
                current.update(locked_until=None,last_error=str(exc))
                raise
            messages.info(request,"Наблюдения WB обновлены. Кампании не изменены.")
        except (ads.AdsError,ValueError) as exc:
            message=str(exc) if isinstance(exc,ads.AdsError) else "Данные недоступны."
            if token_json_requested(request) and action=="connect":
                return token_result(False,message=message,status=400)
            messages.error(request,message)
        return redirect(url)
    visible=existing if existing and account.external_store_identity and existing.identity==account.external_store_identity else None
    page=Paginator(visible.campaigns if visible else [],25).get_page(request.GET.get("page"))
    page.object_list=[{**row,"pause_request_id":uuid4()} for row in page.object_list]
    pauses=[]
    if visible:
        receipts=SmartAdPauseReceipt.objects.filter(proposal__account=account,identity=account.external_store_identity).select_related("proposal").order_by("-proposal__created_at")
        pauses=list(receipts.filter(state__in=pause.ACTIVE)[:10])
        if len(pauses)<10: pauses+=list(receipts.exclude(state__in=pause.ACTIVE)[:10-len(pauses)])
    return render(request,"guard/smart_ads.html",{"account":account,"allowed":True,"connected":bool(existing),
        "snapshot":visible,"page":page,"pause_enabled":bool(visible and pause.enabled(account)),
        "pauses":pauses,"stale":bool(visible and (not visible.fetched_at or timezone.now()-visible.fetched_at>timedelta(days=1) or visible.last_error)),
        "metrics":ads.metrics(visible.stats.get("rows",[])) if visible else [],
        "can_more":bool(visible and visible.cursor and not visible.complete and len(visible.campaigns)+ads.PAGE<=ads.MAX_CAMPAIGNS)})
