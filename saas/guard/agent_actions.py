"""Model-independent first Smart action: proposal only.

This module is deliberately not exposed by HTTP, MCP or an LLM tool yet.
A trusted session/controller supplies the seller and store, never the model.
The existing manual price engine is the sole source of price/floor validation.
Preparation never creates a queue or makes a provider/AI call.
"""
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4
from django.core import signing
from django.utils.dateparse import parse_datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from billing.access import effective_plan, has_plan_capability
from billing.models import OwnerAISettings
from billing.marketplace_limits import lock_customer
from .manual_price_edits import (EditError, OBSERVATION_AGE, PREVIEW_SECONDS, SALT,
                                 prepare_preview, confirm_preview, cancel_edit, _check_local)
from .models import GuardAccount, GuardEvent, Product, SmartActionConsent, SmartActionProposal, WBManualPriceEdit
from .wb_price_edits import MAX_PRICE, MAX_ITEMS, normalize_upload_rows

PRICE_ACTION = "wb_price_discount"


class ActionUnavailable(PermissionError):
    pass


def action_definition():
    """Fresh, closed schema; IDs identify products, not authorization scopes."""
    return {
        "name": PRICE_ACTION,
        "description": "Prepare a price/discount proposal for the selected WB store; never execute it.",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["nm_ids"],
            "anyOf": [{"required": ["price"]}, {"required": ["discount"]}],
            "properties": {
                "nm_ids": {"type": "array", "minItems": 1, "maxItems": MAX_ITEMS,
                           "uniqueItems": True, "items": {"type": "integer", "minimum": 1,
                                                          "maximum": 2**63 - 1}},
                "price": {"type": "integer", "minimum": 1, "maximum": MAX_PRICE},
                "discount": {"type": "integer", "minimum": 0, "maximum": 99},
            },
        },
    }


@dataclass(frozen=True)
class PriceIntent:
    nm_ids: tuple
    price: int | None
    discount: int | None


def parse_action(name, arguments):
    if name != PRICE_ACTION or type(arguments) is not dict:
        raise EditError("Неизвестная команда агента.")
    if not set(arguments) <= {"nm_ids", "price", "discount"} or "nm_ids" not in arguments:
        raise EditError("Команда содержит недопустимые параметры.")
    ids = arguments["nm_ids"]
    if type(ids) is not list or not 1 <= len(ids) <= MAX_ITEMS:
        raise EditError("Выберите товары WB.")
    changes = {key: arguments[key] for key in ("price", "discount") if key in arguments}
    # Reuse the strict typed WB contract (reject bool, float, null, duplicates).
    try:
        normalize_upload_rows([{"nmID": nm, **changes} for nm in ids])
    except ValueError as exc:
        raise EditError(str(exc)) from exc
    return PriceIntent(tuple(ids), changes.get("price"), changes.get("discount"))


@dataclass(frozen=True)
class AgentPricePreview:
    # Private server-side approval material. Never put this in an LLM context
    # or generic dataclass serialization; expose only public_summary().
    approval_token: str = field(repr=False)
    rows: tuple
    observed_at: str
    store_id: int

    def public_summary(self):
        return {
            "action": PRICE_ACTION,
            "state": "proposal",
            "requires_confirmation": True,
            "expires_in_seconds": PREVIEW_SECONDS,
            "observed_at": self.observed_at,
            "store_id": self.store_id,
            "items": [dict(row) for row in self.rows],
        }


def _owner_policy(user_id):
    if not getattr(settings, "NOSALE_SMART_ACTION_PROPOSALS_READY", False):
        raise ActionUnavailable("Управляющий агент пока отключён.")
    if not get_user_model().objects.filter(pk=user_id, is_active=True).exists():
        raise ActionUnavailable("Доступ недоступен.")
    if effective_plan(user_id) != "smart" or not all(
            has_plan_capability(user_id, cap) for cap in ("store_advice", "discount_guard")):
        raise ActionUnavailable("Необходим действующий Smart с защитой скидок.")
    policy = OwnerAISettings.objects.filter(pk=1).first()
    if not policy or not policy.ready_for_gateway:
        raise ActionUnavailable("AI отключён владельцем.")
    return policy


def _account(user_id, store_id, *, locked=False):
    if type(user_id) is not int or type(store_id) is not int or min(user_id, store_id) < 1:
        raise ActionUnavailable("Недоступный магазин.")
    qs = GuardAccount.objects
    if locked:
        # Match the existing manual execution lock ordering.
        if not get_user_model().objects.filter(pk=user_id, is_active=True).exists():
            raise ActionUnavailable("Доступ недоступен.")
        lock_customer(user_id)
        qs = qs.select_for_update()
    account = qs.filter(pk=store_id, user_id=user_id, marketplace="wb").first()
    if account is None:
        raise ActionUnavailable("Недоступный магазин.")
    return account


def _consent(account):
    consent = SmartActionConsent.objects.filter(account=account, enabled=True).first()
    if not consent:
        raise ActionUnavailable("Разрешите агенту подготовку изменений в этом магазине.")
    return consent


def set_action_consent(*, user_id, store_id, enabled):
    """Trusted seller controller only; never in a model tool registry."""
    if type(enabled) is not bool:
        raise ActionUnavailable("Некорректное согласие.")
    with transaction.atomic():
        account = _account(user_id, store_id, locked=True)
        if enabled:
            _owner_policy(user_id)
        elif not get_user_model().objects.filter(pk=user_id, is_active=True).exists():
            raise ActionUnavailable("Доступ недоступен.")
        consent, _ = SmartActionConsent.objects.get_or_create(
            account=account, defaults={"enabled": False, "revision": uuid4()})
        if consent.enabled != enabled:
            consent.enabled = enabled
            consent.revision = uuid4()
            consent.save(update_fields=["enabled", "revision", "updated_at"])
            GuardEvent.objects.create(account=account, kind="rule",
                message="Согласие на действия Smart изменено.",
                details={"smart_action_consent": enabled, "revision": str(consent.revision)})
        return consent.enabled


def _fresh_facts(account, ids):
    now = timezone.now()
    facts = list(Product.objects.filter(account=account, active=True, nm_id__in=ids)
                 .values_list("nm_id", "checked_at"))
    if len(facts) != len(ids):
        raise EditError("Некоторые выбранные товары недоступны.")
    oldest = min(stamp for _, stamp in facts)
    if oldest < now - OBSERVATION_AGE or any(stamp > now for _, stamp in facts):
        raise EditError("Данные устарели. Сначала синхронизируйте магазин.")
    return oldest


def prepare_agent_price_proposal(*, user_id, store_id, name, arguments):
    """Pure preview; private approval material stays in the backend."""
    intent = parse_action(name, arguments)
    with transaction.atomic():
        account = _account(user_id, store_id, locked=True)
        _owner_policy(user_id)
        _consent(account)
        oldest = _fresh_facts(account, intent.nm_ids)
        token, rows = prepare_preview(account, list(intent.nm_ids), intent.price, intent.discount,
                                      agent_action=PRICE_ACTION)
        safe_rows = tuple(tuple((key, row[key]) for key in (
            "nmID", "before_price", "before_discount", "target_price", "target_discount",
            "limit", "floor")) for row in rows)
        return AgentPricePreview(token, safe_rows, oldest.isoformat(), account.pk)


def _uuid(value):
    if not isinstance(value, UUID):
        raise EditError("Некорректный идентификатор операции.")
    return value


def _proposal(account, proposal_id):
    proposal = SmartActionProposal.objects.filter(pk=_uuid(proposal_id), account=account).first()
    if proposal is None:
        raise ActionUnavailable("Операция недоступна.")
    return proposal


def _public(proposal):
    job = WBManualPriceEdit.objects.filter(pk=proposal.pk, account=proposal.account).first()
    state = job.state if job else ("cancelled" if proposal.cancelled_at else
            "unknown" if proposal.approved_at else
            "expired" if timezone.now() >= proposal.expires_at else "proposal")
    if state == "proposal":
        try:
            policy = _owner_policy(proposal.account.user_id)
            consent = _consent(proposal.account)
            if policy.updated_at != proposal.policy_revision or consent.revision != proposal.consent_revision:
                state = "stale"
            elif proposal.action=="wb_promotion_enroll":
                from .smart_promo_actions import assert_current
                assert_current(proposal.account,proposal)
        except (ActionUnavailable,EditError):
            state = "stale"
    return {"id": str(proposal.pk), "store_id": proposal.account_id, "action": proposal.action,
            "state": state, "requires_confirmation": state == "proposal",
            "observed_at": proposal.observed_at.isoformat(),
            "expires_at": proposal.expires_at.isoformat(), "items": proposal.rows,
            "results": job.results if job else [],
            "approved_at": proposal.approved_at.isoformat() if proposal.approved_at else None}


def create_price_proposal(*, user_id, store_id, request_id, name, arguments):
    """Persist once per trusted request UUID; never return a signed token."""
    _uuid(request_id)
    parse_action(name, arguments)
    with transaction.atomic():
        account = _account(user_id, store_id, locked=True)
        policy = _owner_policy(user_id)
        consent = _consent(account)
        existing = SmartActionProposal.objects.filter(account=account, request_id=request_id).first()
        if existing:
            if existing.action != name or existing.arguments != arguments:
                raise EditError("Идентификатор уже использован для другой команды.")
            return _public(existing)
        preview = prepare_agent_price_proposal(user_id=user_id, store_id=store_id,
                                               name=name, arguments=arguments)
        signed = signing.loads(preview.approval_token, salt=SALT, max_age=PREVIEW_SECONDS)
        proposal = SmartActionProposal.objects.create(
            pk=UUID(signed["id"]), account=account, request_id=request_id, action=name,
            arguments=arguments, rows=preview.public_summary()["items"], preview_token=preview.approval_token,
            consent_revision=consent.revision, policy_revision=policy.updated_at,
            observed_at=parse_datetime(preview.observed_at),
            expires_at=timezone.now()+timedelta(seconds=PREVIEW_SECONDS))
        return _public(proposal)


def assert_agent_job_allowed(account, job_id, *, rows=None, agent_origin=False):
    """Worker fence for agent-originated jobs; ordinary manual edits unaffected."""
    proposal = SmartActionProposal.objects.filter(pk=job_id, account=account).first()
    promo_marked=bool(rows and any(isinstance(row,dict) and "smart_promo_economics" in row for row in rows))
    if proposal is None:
        if agent_origin or promo_marked:
            raise EditError("Нет действующего подтверждения Smart.")
        return
    try:
        if promo_marked or proposal.action=="wb_promotion_enroll":
            from .smart_promo_actions import ACTION,assert_current
            if proposal.action!=ACTION or not promo_marked:
                raise EditError("Источник предложения акции изменился.")
            assert_current(account,proposal,job_rows=rows)
        elif proposal.action!=PRICE_ACTION:
            raise EditError("Неизвестный тип предложения Smart.")
        policy = _owner_policy(account.user_id)
        consent = _consent(account)
        if (proposal.approved_at is None or proposal.cancelled_at is not None
                or consent.revision != proposal.consent_revision
                or policy.updated_at != proposal.policy_revision):
            raise ActionUnavailable("Подтверждение или настройки агента изменились.")
    except ActionUnavailable as exc:
        raise EditError(str(exc)) from exc


def confirm_price_proposal(*, user_id, store_id, proposal_id, confirmed, schedule):
    return _confirm_proposal(user_id=user_id,store_id=store_id,proposal_id=proposal_id,
        confirmed=confirmed,schedule=schedule,expected_action=PRICE_ACTION)


def _confirm_proposal(*,user_id,store_id,proposal_id,confirmed,schedule,expected_action):
    """Only trusted explicit seller approval; never advertised to the model."""
    if confirmed is not True:
        raise EditError("Подтвердите изменения.")
    with transaction.atomic():
        account = _account(user_id, store_id, locked=True)
        policy = _owner_policy(user_id)
        consent = _consent(account)
        proposal = _proposal(account, proposal_id)
        if proposal.action!=expected_action:
            raise EditError("Предложение другого типа.")
        if proposal.approved_at is not None:
            return _public(proposal)
        if (proposal.cancelled_at or timezone.now() >= proposal.expires_at
                or consent.revision != proposal.consent_revision
                or policy.updated_at != proposal.policy_revision):
            raise EditError("Предложение устарело. Создайте новое.")
        _fresh_facts(account, [row["nmID"] for row in proposal.rows])
        try:
            signed = signing.loads(proposal.preview_token, salt=SALT, max_age=PREVIEW_SECONDS)
        except signing.BadSignature as exc:
            raise EditError("Предложение устарело. Создайте новое.") from exc
        if expected_action=="wb_promotion_enroll":
            from .smart_promo_actions import assert_current
            if signed.get("agent_action")!=expected_action or signed["rows"]!=proposal.rows:
                raise EditError("Состав предложения изменился.")
            assert_current(account,proposal)
        _check_local(account, signed["rows"], check_baseline=True)
        # Mark inside the same transaction before creating the job; failure rolls back both.
        proposal.approved_at = timezone.now()
        proposal.save(update_fields=["approved_at"])
        job, _ = confirm_preview(account, proposal.preview_token, schedule,
                                 agent_proposal_id=proposal.pk)
        if job.pk != proposal.pk:
            raise EditError("Некорректное подтверждение.")
        proposal.preview_token = ""
        proposal.save(update_fields=["preview_token"])
        GuardEvent.objects.create(account=account, kind="rule",
            message="Продавец подтвердил предложение Smart.",
            details={"smart_proposal_id": str(proposal.pk), "action": proposal.action})
        return _public(proposal)


def cancel_price_proposal(*, user_id, store_id, proposal_id, expected_action=PRICE_ACTION):
    """Cancellation remains available after AI disable/consent revocation."""
    with transaction.atomic():
        account = _account(user_id, store_id, locked=True)
        if not get_user_model().objects.filter(pk=user_id, is_active=True).exists():
            raise ActionUnavailable("Доступ недоступен.")
        proposal = _proposal(account, proposal_id)
        if proposal.action!=expected_action:
            raise EditError("Предложение другого типа.")
        if proposal.cancelled_at is not None:
            return _public(proposal)
        if proposal.approved_at is not None:
            job = WBManualPriceEdit.objects.filter(pk=proposal.pk, account=account).first()
            if job is None or job.state != "cancelled":
                cancel_edit(account, proposal.pk)
        proposal.cancelled_at = timezone.now()
        proposal.preview_token = ""
        proposal.save(update_fields=["cancelled_at", "preview_token"])
        GuardEvent.objects.create(account=account, kind="rule",
            message="Продавец отменил предложение Smart.",
            details={"smart_proposal_id": str(proposal.pk)})
        return _public(proposal)


def price_proposal_status(*, user_id, store_id, proposal_id):
    if (not get_user_model().objects.filter(pk=user_id, is_active=True).exists()
            or effective_plan(user_id) is None):
        raise ActionUnavailable("Доступ недоступен.")
    return _public(_proposal(_account(user_id, store_id), proposal_id))
