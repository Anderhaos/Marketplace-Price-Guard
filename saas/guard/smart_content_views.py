"""Separate consent and encrypted local previews; no publication route."""
from datetime import timedelta
from uuid import uuid4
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
from .models import GuardAccount,Product,SmartContentSnapshot as Snapshot
from .stores import owned_store,selected_store
from .crypto import encrypt_token,decrypt_token
from .token_settings import requested as token_json_requested, result as token_result
from . import smart_content as c,smart_replies as replies,smart_card_edits as cards,agent_actions as agent

@sensitive_post_parameters()
@login_required
@never_cache
@require_http_methods(["GET","POST"])
@sensitive_variables()
def screen(request):
    user=request.user
    if not user.is_active or user.is_superuser: return HttpResponseForbidden()
    account=owned_store(request,request.POST.get("store_id"),marketplace="wb") if request.method=="POST" else (
        owned_store(request,request.GET.get("store_id"),marketplace="wb") if request.GET.get("store_id") else selected_store(request))
    if account.marketplace!="wb": raise Http404
    action=request.POST.get("action","")
    url=reverse("smart_content")+"?store_id="+str(account.pk)
    if request.method=="POST" and action in ("revoke_content","revoke_content_write","revoke_feedback","revoke_feedback_write"):
        with transaction.atomic():
            lock_customer(user.pk)
            kind=action.removeprefix("revoke_")
            if kind=="feedback":
                from .models import SmartActionProposal
                SmartActionProposal.objects.filter(account=account,action=replies.ACTION).delete()
                Snapshot.objects.filter(account=account,kind__in=("feedback","feedback_write")).delete()
            elif kind=="content":
                from .models import SmartActionProposal
                SmartActionProposal.objects.filter(account=account,action=cards.ACTION).delete()
                Snapshot.objects.filter(account=account,kind__in=("content","content_write")).delete()
            else:
                from .receipt_lifecycle import discard_unsent
                module=cards if kind=="content_write" else replies
                discard_unsent(account,module.ACTION,module.Receipt)
                Snapshot.objects.filter(account=account,kind=kind).delete()
        if token_json_requested(request):
            return token_result(True,message="Отдельный доступ отключён.",state="revoked")
        return redirect(url)
    allowed=c.entitled(user)
    existing=Snapshot.objects.filter(account=account)
    if not allowed and (request.method!="GET" or not existing.exists()): return HttpResponseForbidden()
    if request.method=="POST" and action.startswith("card_edit_"):
        from uuid import UUID
        try:
            scope={"user_id":user.pk,"store_id":account.pk}
            if action=="card_edit_connect":
                cards.connect(**scope,token=request.POST.get("token","").strip(),consent=request.POST.get("consent")=="1")
                if token_json_requested(request):
                    return token_result(True,message="Отдельный токен записи сохранён. Отправка требует явного подтверждения.")
                messages.info(request,"Доступ на изменение карточек подключён.")
            elif action=="card_edit_prepare":
                cards.prepare(**scope,revision=request.POST.get("revision"),request_id=UUID(request.POST.get("request_id","")))
                messages.info(request,"Предложение подготовлено. Проверьте карточку через WB.")
            elif action in ("card_edit_preflight","card_edit_confirm","card_edit_verify","card_edit_cancel"):
                pid=UUID(request.POST.get("proposal_id",""))
                if action=="card_edit_cancel":
                    cards.cancel(**scope,pid=pid);state="cancelled"
                elif action=="card_edit_confirm":
                    state=cards.confirm(**scope,pid=pid,confirmed=request.POST.get("confirmed")=="1")
                else:
                    state=(cards.preflight if action=="card_edit_preflight" else cards.verify)(**scope,pid=pid)
                messages.info(request,cards.LABELS.get(state,"Состояние неизвестно."))
            else: raise c.ContentError("Недопустимое действие.")
        except (c.ContentError,agent.ActionUnavailable,ValueError,TypeError) as exc:
            message=str(exc) if isinstance(exc,(c.ContentError,agent.ActionUnavailable)) else "Данные недоступны."
            if token_json_requested(request) and action=="card_edit_connect":
                return token_result(False,message=message,status=400)
            messages.error(request,message)
        return redirect(url)
    if request.method=="POST" and action.startswith("reply_"):
        from uuid import UUID
        try:
            scope={"user_id":user.pk,"store_id":account.pk}
            if action=="reply_connect":
                replies.connect(**scope,token=request.POST.get("token","").strip(),consent=request.POST.get("consent")=="1")
                if token_json_requested(request):
                    return token_result(True,message="Отдельный токен записи сохранён. Отправка требует явного подтверждения.")
                messages.info(request,"Доступ на отправку подключён.")
            elif action=="reply_prepare":
                replies.prepare(**scope,kind=request.POST.get("kind"),revision=request.POST.get("revision"),
                    request_id=UUID(request.POST.get("request_id","")))
                messages.info(request,"Предложение подготовлено. Проверьте обращение через WB.")
            elif action in ("reply_preflight","reply_confirm","reply_verify","reply_cancel"):
                pid=UUID(request.POST.get("proposal_id",""))
                if action=="reply_cancel":
                    replies.cancel(**scope,pid=pid);state="cancelled"
                elif action=="reply_confirm":
                    state=replies.confirm(**scope,pid=pid,confirmed=request.POST.get("confirmed")=="1")
                else:
                    state=(replies.preflight if action=="reply_preflight" else replies.verify)(**scope,pid=pid)
                messages.info(request,replies.LABELS.get(state,"Состояние неизвестно."))
            else: raise c.ContentError("Недопустимое действие.")
        except (c.ContentError,agent.ActionUnavailable,ValueError,TypeError) as exc:
            message=str(exc) if isinstance(exc,(c.ContentError,agent.ActionUnavailable)) else "Данные недоступны."
            if token_json_requested(request) and action=="reply_connect":
                return token_result(False,message=message,status=400)
            messages.error(request,message)
        return redirect(url)
    if request.method=="POST":
        try:
            with transaction.atomic():
                lock_customer(user.pk)
                account=GuardAccount.objects.select_for_update().filter(pk=account.pk,user=user,marketplace="wb").first()
                if not account or not c.entitled(user): raise Http404
                now=timezone.now()
                if action in ("connect_content","connect_feedback"):
                    kind=action.removeprefix("connect_")
                    if request.POST.get("consent")!="1": raise c.ContentError("Подтвердите отдельное согласие.")
                    token=c.check_token(account,request.POST.get("token","").strip(),kind)
                    from .receipt_lifecycle import discard_unsent
                    module=cards if kind=="content" else replies
                    discard_unsent(account,module.ACTION,module.Receipt)
                    Snapshot.objects.filter(account=account,kind=kind).delete()
                    Snapshot.objects.create(account=account,kind=kind,identity=account.external_store_identity,
                        encrypted_token=encrypt_token(token),consented_at=now)
                    if token_json_requested(request):
                        return token_result(True,message="Отдельный токен сохранён. Доступ проверяется при обновлении данных.")
                    return redirect(url)
                mode="read"
                if action.startswith(("next_","prev_","preview_","discard_")):
                    mode,action=action.split("_",1)
                kind=c.KINDS.get(action)
                if not kind or (action=="card" and mode in ("next","prev")): raise c.ContentError("Недопустимое действие.")
                snap=Snapshot.objects.select_for_update().filter(account=account,kind=kind,identity=account.external_store_identity).first()
                if not snap: raise c.ContentError("Подключите категорию.")
                if snap.locked_until and snap.locked_until>now: raise c.ContentError("Запрос уже выполняется.")
                reports=c.unpack(snap);prior=reports.get(action,{})
                token=c.check_token(account,decrypt_token(snap.encrypted_token),kind)
                if mode!="read":
                    if str(snap.revision)!=request.POST.get("revision") or not prior:
                        raise c.ContentError("Отчёт изменился; обновите страницу.")
                    nm=prior.get("nm_id")
                else:
                    raw=request.POST.get("nm_id","")
                    if not raw.isascii() or not raw.isdecimal() or len(raw)>19: raise c.ContentError("Выберите товар.")
                    nm=int(raw)
                if not c.id_ok(nm) or not Product.objects.filter(account=account,active=True,nm_id=nm).exists():
                    raise c.ContentError("Товар не относится к выбранному магазину.")
                if mode in ("preview","discard"):
                    if mode=="discard":
                        prior.pop("draft",None)
                    else:
                        if snap.last_error or snap.locked_until: raise c.ContentError("Обновите отчёт.")
                        if action=="card":
                            draft=c.card_preview(prior,request.POST.get("field",""),request.POST.get("value",""),request.POST.get("facts",""))
                        else:
                            idx=request.POST.get("index","")
                            if not idx.isascii() or not idx.isdecimal() or len(idx)>2: raise c.ContentError("Выберите обращение.")
                            draft=c.reply_preview(prior,int(idx),request.POST.get("value",""))
                        prior["draft"]=draft
                    snap.encrypted_reports=c.pack(reports);snap.revision=uuid4()
                    snap.save(update_fields=["encrypted_reports","revision"])
                    messages.info(request,"Локальный черновик сохранён." if mode=="preview" else "Черновик удалён.")
                    return redirect(url)
                if snap.next_at and snap.next_at>now: raise c.ContentError("Дождитесь следующего интервала.")
                offset=0;answered=request.POST.get("answered")=="1" if action!="card" else False
                if mode in ("next","prev"):
                    if not c.fresh(prior) or snap.last_error or (mode=="next" and not prior.get("has_next")) or (mode=="prev" and not prior.get("offset")):
                        raise c.ContentError("Страница недоступна; обновите отчёт.")
                    answered=prior["answered"]
                    offset=prior["offset"]+(c.TAKE if mode=="next" else -c.TAKE)
                if mode=="read" and not snap.last_error and not snap.locked_until and c.fresh(prior) and prior.get("nm_id")==nm and not prior.get("offset") and prior.get("answered",False)==answered:
                    messages.info(request,"Показан свежий сохранённый отчёт.")
                    return redirect(url)
                lease=now+timedelta(minutes=2)
                snap.locked_until=lease;snap.next_at=now+timedelta(seconds=5)
                snap.save(update_fields=["locked_until","next_at"])
            current=Snapshot.objects.filter(pk=snap.pk,revision=snap.revision,locked_until=lease,
                account__user=user,account__external_store_identity=snap.identity,account__token_ciphertext=account.token_ciphertext)
            try:
                if not current.exists() or not c.entitled(user): raise c.ContentError("Доступ изменился.")
                with api_usage.use_scope(api_usage.scope_for(account)):
                    report=c.fetch(account,token,action,nm,answered=answered,offset=offset)
                if (not c.entitled(user) or not Product.objects.filter(account=account,active=True,nm_id=nm).exists()
                        or not current.update(encrypted_reports=c.pack({**reports,action:report}),revision=uuid4(),locked_until=None,last_error="")):
                    raise c.ContentError("Доступ изменился; ответ не сохранён.")
            except c.ContentError as exc:
                current.update(locked_until=None,last_error=str(exc))
                raise
            messages.info(request,"Наблюдения WB сохранены.")
        except (c.ContentError,ValueError) as exc:
            message=str(exc) if isinstance(exc,c.ContentError) else "Данные недоступны."
            if token_json_requested(request) and action in ("connect_content","connect_feedback"):
                return token_result(False,message=message,status=400)
            messages.error(request,message)
        return redirect(url)
    connected={s.kind:s for s in existing}
    panels=[]
    reply_enabled=allowed and replies.enabled(account)
    card_edit_enabled=allowed and cards.enabled(account)
    if allowed:
        for kind,snap in connected.items():
            if not account.external_store_identity or snap.identity!=account.external_store_identity: continue
            try: reports=c.unpack(snap)
            except c.ContentError: reports={}
            for action,category in c.KINDS.items():
                if kind!=category: continue
                report=reports.get(action,{})
                if report and not Product.objects.filter(account=account,active=True,nm_id=report.get("nm_id")).exists():
                    report={}
                fresh=c.fresh(report) and not snap.last_error and not snap.locked_until
                rows=[{**row,"index":idx} for idx,row in enumerate(report.get("rows",[]))]
                panels.append({"action":action,"label":c.LABELS[action],"report":report,"rows":rows,
                    "fresh":fresh,"revision":snap.revision,"error":snap.last_error,
                    "next":fresh and report.get("has_next"),"previous":fresh and report.get("offset"),
                    "page":report.get("offset",0)//c.TAKE+1,"reply_request_id":uuid4()})
    products=list(Product.objects.filter(account=account,active=True).order_by("nm_id").values("nm_id","title")[:c.MAX_PRODUCTS]) if allowed else []
    return render(request,"guard/smart_content.html",{"account":account,"allowed":allowed,
        "content_connected":connected.get("content"),"feedback_connected":connected.get("feedback"),
        "panels":panels,"products":products,"reply_enabled":reply_enabled,
        "card_edit_enabled":card_edit_enabled,"card_writer_connected":connected.get("content_write"),
        "card_operations":cards.operations(account) if allowed and connected.get("content") and connected["content"].identity==account.external_store_identity else [],
        "writer_connected":connected.get("feedback_write"),"reply_operations":replies.operations(account) if allowed and connected.get("feedback") and connected["feedback"].identity==account.external_store_identity else []})
