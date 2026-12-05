"""Smart ordinary-promotion proposals through the existing execution journal.

No network or LLM action from this module. Only the already established
manual promotion engine may submit the fixed approved rows to WB.
"""
from datetime import timedelta
from uuid import UUID
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from . import agent_actions as agent
from .manual_price_edits import EditError, SALT, PREVIEW_SECONDS
from .models import Product, PromotionSnapshot, SmartActionProposal
from .promo_economics import entitled, campaign_candidates, assess, inputs, safe_stamp
from .wb_promotion_edits import prepare_promotion_preview, profile_available
from .wb_price_floor import money

ACTION="wb_promotion_enroll"
MAX_SELECTION=25
MARKER="smart_promo_economics"


def _id(value):
    return type(value) is int and 0<value<2**63


def parse(promotion_id,ids):
    if (not _id(promotion_id) or type(ids) is not list or not 1<=len(ids)<=MAX_SELECTION
            or any(not _id(nm) for nm in ids) or len(set(ids))!=len(ids)):
        raise EditError("Выберите от 1 до 25 товаров одной обычной акции.")
    return {"promotion_id":promotion_id,"nm_ids":sorted(ids)}


def gate(account):
    if not getattr(settings,"NOSALE_SMART_PROMO_ACTION_READY",False) or not entitled(account.user):
        raise agent.ActionUnavailable("Действия Smart с акциями пока недоступны.")
    policy=agent._owner_policy(account.user_id)
    consent=agent._consent(account)
    return policy,consent


def available(account):
    try:
        gate(account)
        return profile_available(account)
    except agent.ActionUnavailable:
        return False


def _facts(account,args):
    """Rebuild only from the owned product, exact ordinary campaign and costs."""
    now=timezone.now()
    snapshot=PromotionSnapshot.objects.filter(account=account).first()
    campaign,evidence,complete=campaign_candidates(snapshot,args["promotion_id"])
    if not campaign or not complete or snapshot.partial or snapshot.locked_until:
        raise EditError("Список товаров акции не подтверждён полностью.")
    by_id={row["nm_id"]:row for row in evidence}
    ids=args["nm_ids"]
    products={p.nm_id:p for p in Product.objects.filter(account=account,active=True,nm_id__in=ids)
              .select_related("account","economics")}
    if not set(ids)<=set(by_id) or set(ids)!=set(products):
        raise EditError("Состав выбранных товаров изменился.")
    result={}
    for nm in ids:
        product=products[nm]
        ev=by_id[nm]
        record=getattr(product,"economics",None)
        assessment=assess(product,ev,record,campaign,snapshot,complete,now=now)
        if not assessment["recommended"] or not record:
            raise EditError(f"WB {nm}: условия или расходы не подходят. Проверьте расчёт.")
        before,after=assessment["before"],assessment["after"]
        result[nm]={
            "nmID":nm,"promotionID":args["promotion_id"],
            "before_price":int(product.price),"target_price":int(product.price),
            "before_discount":product.current_discount,"target_discount":ev["plan_discount"],
            "limit":product.allowed_discount,"floor":product.price_floor_rub,
            "promotion_current":format(before["price"],".2f"),"promotion_plan":format(after["price"],".2f"),
            "promotion_start":campaign["starts_at"],"promotion_end":campaign["ends_at"],
            "economics_revision":str(record.revision),
            "assumptions":{name:format(value,".2f") for name,value in inputs(record).items()},
            "before_contribution":format(before["contribution"],".2f"),
            "after_contribution":format(after["contribution"],".2f"),
            "after_margin":format(after["margin"],".2f"),
            "minimum":format(assessment["minimum"],".2f") if assessment["minimum"] is not None else None,
            MARKER:1,
        }
    return result,min(p.checked_at for p in products.values())


BOUND_KEYS=("nmID","promotionID","before_price","target_price","before_discount","target_discount",
            "limit","floor","promotion_current","promotion_plan","promotion_start","promotion_end")


def _match(row,fact):
    if row.get("edit_kind")!="promotion":
        return False
    for key in BOUND_KEYS:
        if key in ("promotion_current","promotion_plan"):
            if money(row.get(key))!=money(fact[key]):
                return False
        elif row.get(key)!=fact[key]:
            return False
    return True


def assert_current(account,proposal,job_rows=None):
    """Called under the shared account lock before approval and provider send.

    Exact snapshot terms plus input revision AND values, not just revision.
    A refresh with identical terms is allowed; stale or changed data fail.
    """
    gate(account)
    if proposal.action!=ACTION or not isinstance(proposal.arguments,dict) or set(proposal.arguments)!={"promotion_id","nm_ids"}:
        raise EditError("Неизвестное предложение акции.")
    args=parse(proposal.arguments["promotion_id"],proposal.arguments["nm_ids"])
    facts,_=_facts(account,args)
    rows=proposal.rows
    if (args!=proposal.arguments or not isinstance(rows,list) or len(rows)!=len(facts)
            or [row.get("nmID") for row in rows if isinstance(row,dict)]!=args["nm_ids"]):
        raise EditError("Состав предложения изменился.")
    for row in rows:
        fact=facts[row["nmID"]]
        if (not _match(row,fact) or any(row.get(k)!=v for k,v in fact.items() if k not in BOUND_KEYS)):
            raise EditError(f"WB {row['nmID']}: условия или расходы изменились. Подтвердите заново.")
    if job_rows is not None and job_rows!=rows:
        raise EditError("Состав задания отличается от подтверждения Smart.")


def create(*,user_id,store_id,request_id,promotion_id,ids):
    args=parse(promotion_id,ids)
    agent._uuid(request_id)
    with transaction.atomic():
        account=agent._account(user_id,store_id,locked=True)
        policy,consent=gate(account)
        existing=SmartActionProposal.objects.filter(account=account,request_id=request_id).first()
        if existing:
            if existing.action!=ACTION or existing.arguments!=args:
                raise EditError("Идентификатор уже использован для другой команды.")
            return agent._public(existing)
        facts,oldest=_facts(account,args)
        token,_=prepare_promotion_preview(account,promotion_id,args["nm_ids"])
        payload=signing.loads(token,salt=SALT,max_age=PREVIEW_SECONDS)
        for row in payload["rows"]:
            fact=facts[row["nmID"]]
            if not _match(row,fact):
                raise EditError("Условия акции изменились. Обновите расчёт.")
            row.update({k:v for k,v in fact.items() if k not in BOUND_KEYS})
        # Both signed envelope AND durable job rows carry source fence.
        # Even loss of the proposal must never downgrade it to a manual edit.
        payload["agent_action"]=ACTION
        signed=signing.dumps(payload,salt=SALT,compress=True)
        proposal=SmartActionProposal.objects.create(pk=UUID(payload["id"]),account=account,
            request_id=request_id,action=ACTION,arguments=args,rows=payload["rows"],preview_token=signed,
            consent_revision=consent.revision,policy_revision=policy.updated_at,observed_at=oldest,
            expires_at=timezone.now()+timedelta(seconds=PREVIEW_SECONDS))
        return agent._public(proposal)


def confirm(*,user_id,store_id,proposal_id,confirmed,schedule):
    return agent._confirm_proposal(user_id=user_id,store_id=store_id,proposal_id=proposal_id,
        confirmed=confirmed,schedule=schedule,expected_action=ACTION)


def cancel(*,user_id,store_id,proposal_id):
    return agent.cancel_price_proposal(user_id=user_id,store_id=store_id,
        proposal_id=proposal_id,expected_action=ACTION)
