"""Seller-owned promo scenarios and explicit local cost input. Never trade."""
from uuid import UUID, uuid4
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from billing.access import has_plan_capability
from billing.marketplace_limits import lock_customer
from .models import Product, ProductEconomics, PromotionSnapshot, FinanceSnapshot, SmartActionProposal
from .stores import owned_store, selected_store, SESSION_KEY
from .promo_economics import (FIELDS, PERCENT_FIELDS, entitled, campaign_candidates, assess)
from .promo_history import period_history, compare
from . import smart_promo_actions as promo_actions
from .agent_actions import ActionUnavailable, _public
from .manual_price_edits import EditError


LABELS={"cost_rub":"Себестоимость, ₽","commission_pct":"Комиссия, %",
        "logistics_rub":"Логистика, ₽","returns_rub":"Возвраты на продажу, ₽",
        "other_rub":"Прочие расходы, ₽","target_margin_pct":"Цель маржи, %"}


class EconomicsForm(forms.Form):
    revision=forms.CharField(max_length=36,widget=forms.HiddenInput)
    def __init__(self,*args,record=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["revision"].initial=str(record.revision) if record else "new"
        for name in FIELDS:
            is_pct=name in PERCENT_FIELDS
            self.fields[name]=forms.DecimalField(label=LABELS[name],required=False,min_value=0,
                max_value=100 if is_pct else 1000000000,max_digits=5 if is_pct else 12,
                decimal_places=2,initial=getattr(record,name,None),
                widget=forms.NumberInput(attrs={"step":"0.01","inputmode":"decimal","placeholder":"Неизвестно"}))


def _positive_id(raw):
    if not isinstance(raw,str) or not raw.isascii() or not raw.isdecimal() or len(raw)>19:
        raise Http404("Unknown product")
    value=int(raw)
    if not 0<value<2**63:
        raise Http404("Unknown product")
    return value


def _url(account,promotion_id,page=1):
    return reverse("promo_economics",args=[promotion_id])+"?"+urlencode({"store_id":account.pk,"page":page})


def _finance_evidence(account,user,ids,now):
    # Legacy rows provide count/date only. The new base period is compared
    # separately under its own provenance, freshness and completeness gates.
    if not has_plan_capability(user.pk,"finance_audit"):
        return {},None,{}
    snapshot=FinanceSnapshot.objects.filter(account=account,consented_at__isnull=False).exclude(
        encrypted_finance_token="").first()
    if not snapshot or not isinstance(snapshot.detail_rows,list):
        return {},None,{}
    if snapshot.mode=="base_period":
        from .finance_period import enabled
        if not enabled() or not account.external_store_identity or snapshot.period_identity!=account.external_store_identity:
            return {},None,{}
    counts={}
    for row in snapshot.detail_rows[:300]:
        if isinstance(row,dict) and type(row.get("nm_id")) is int and row["nm_id"] in ids:
            nm=row["nm_id"]
            counts[nm]=counts.get(nm,0)+1
    history=period_history(account,snapshot,ids,now=now) if snapshot.mode=="base_period" else {}
    return counts,snapshot.detail_fetched_at,history


@login_required
@never_cache
@require_http_methods(["GET","POST"])
def promo_economics(request,promotion_id):
    if not entitled(request.user):
        return HttpResponseForbidden("Расчёт доступен в Smart.")
    if not 0<promotion_id<2**63:
        raise Http404("Unknown promotion")
    raw=request.POST.get("store_id") if request.method=="POST" else request.GET.get("store_id")
    account=owned_store(request,raw,marketplace="wb") if raw is not None or request.method=="POST" else selected_store(request)
    if account.marketplace!="wb":
        raise Http404("Unknown promotion")
    request.session[SESSION_KEY]=account.pk
    snapshot=PromotionSnapshot.objects.filter(account=account).first()
    campaign,evidence,complete=campaign_candidates(snapshot,promotion_id)
    if campaign is None:
        raise Http404("Unknown ordinary promotion")
    page=Paginator(evidence,25).get_page(request.GET.get("page") if request.method=="GET" else request.POST.get("page"))
    if request.method=="POST" and request.POST.get("action") in ("prepare_promo","confirm_promo","cancel_promo"):
        try:
            scope={"user_id":request.user.pk,"store_id":account.pk}
            action=request.POST["action"]
            if action=="prepare_promo":
                raw_ids=request.POST.getlist("candidate")
                if not 1<=len(raw_ids)<=promo_actions.MAX_SELECTION:
                    raise EditError("Выберите от 1 до 25 товаров.")
                ids=[_positive_id(raw) for raw in raw_ids]
                # Only this visible page; no implicit selection of other pages.
                if not set(ids)<={row["nm_id"] for row in page.object_list}:
                    raise EditError("Выберите товары на текущей странице.")
                result=promo_actions.create(**scope,request_id=UUID(request.POST.get("request_id","")),
                    promotion_id=promotion_id,ids=ids)
                messages.info(request,"Предложение подготовлено. Проверьте условия и подтвердите отдельно.")
            else:
                pid=UUID(request.POST.get("proposal_id",""))
                proposal=SmartActionProposal.objects.filter(account=account,pk=pid,action=promo_actions.ACTION).first()
                if not proposal or proposal.arguments.get("promotion_id")!=promotion_id:
                    raise EditError("Предложение относится к другой акции.")
                if action=="confirm_promo":
                    from .views import _scheduled_wb_edit_due
                    promo_actions.confirm(**scope,proposal_id=pid,confirmed=request.POST.get("confirmed")=="1",
                        schedule=_scheduled_wb_edit_due)
                    messages.info(request,"Предложение передано в очередь. Участие ещё не подтверждено.")
                else:
                    promo_actions.cancel(**scope,proposal_id=pid)
                    messages.info(request,"Предложение отменено до отправки.")
        except (EditError,ActionUnavailable) as exc:
            messages.error(request,str(exc))
        except (ValueError,TypeError):
            messages.error(request,"Некорректный идентификатор предложения.")
        return redirect(_url(account,promotion_id,page.number)+"#promo-proposals")
    if request.method=="POST":
        nm=_positive_id(request.POST.get("nm_id"))
        if request.POST.get("action")!="save_costs" or not any(row["nm_id"]==nm for row in evidence):
            raise Http404("Unknown candidate")
        with transaction.atomic():
            lock_customer(request.user.pk)
            # Recheck plan and scoped store/candidate after the customer lock.
            if not entitled(request.user):
                return HttpResponseForbidden("Расчёт доступен в Smart.")
            from .models import GuardAccount
            account=GuardAccount.objects.select_for_update().filter(pk=account.pk,user=request.user,marketplace="wb").first()
            if account is None:
                raise Http404("Unknown store")
            locked=PromotionSnapshot.objects.filter(account=account).first()
            _,current,_=campaign_candidates(locked,promotion_id)
            if not any(row["nm_id"]==nm for row in current):
                raise Http404("Unknown candidate")
            product=Product.objects.select_for_update().filter(account=account,nm_id=nm,active=True).first()
            if product is None:
                raise Http404("Unknown product")
            record=ProductEconomics.objects.filter(product=product).first()
            form=EconomicsForm(request.POST,record=record)
            if not form.is_valid():
                messages.error(request,"Проверьте суммы и проценты: пустое поле означает неизвестное, не ноль.")
            elif form.cleaned_data["revision"]!=(str(record.revision) if record else "new"):
                messages.error(request,"Расходы уже изменились. Проверьте актуальные значения.")
            else:
                if record is None:
                    record=ProductEconomics(product=product)
                for name in FIELDS:
                    setattr(record,name,form.cleaned_data[name])
                record.revision=uuid4()
                record.save()
                messages.success(request,"Сценарные расходы сохранены. Цены WB не изменены.")
        return redirect(_url(account,promotion_id,page.number)+"#economics-"+str(nm))
    ids={row["nm_id"] for row in page.object_list}
    products={p.nm_id:p for p in Product.objects.filter(account=account,active=True,nm_id__in=ids).select_related("account","economics")}
    now=timezone.now()
    counts,finance_at,history=_finance_evidence(account,request.user,ids,now)
    rows=[]
    for ev in page.object_list:
        product=products.get(ev["nm_id"])
        if product is None:
            continue
        record=getattr(product,"economics",None)
        historical=history.get("products",{}).get(product.nm_id,{})
        rows.append({"history":historical,"comparison":compare(historical,record),"product":product,"evidence":ev,"record":record,
                     "form":EconomicsForm(record=record,prefix=None),
                     "assessment":assess(product,ev,record,campaign,snapshot,complete,now=now),
                     "finance_rows":counts.get(product.nm_id,0)})
    proposals=[_public(p) for p in SmartActionProposal.objects.filter(account=account,
        action=promo_actions.ACTION,arguments__promotion_id=promotion_id).select_related("account").order_by("-created_at")[:3]]
    return render(request,"guard/promo_economics.html",{
        "promo_actions_available":bool(complete and not snapshot.partial and not snapshot.locked_until
            and promo_actions.available(account)),
        "promo_proposals":proposals,"promo_request_id":uuid4(),
        "account":account,"campaign":campaign,"rows":rows,"page":page,"complete":complete,
        "history":history,"finance_at":finance_at,"finance_available":has_plan_capability(request.user.pk,"finance_audit"),
        "previous_url":_url(account,promotion_id,page.previous_page_number()) if page.has_previous() else None,
        "next_url":_url(account,promotion_id,page.next_page_number()) if page.has_next() else None,
        "candidate_count":len(evidence),
    })
