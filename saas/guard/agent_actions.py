"""Model-independent first Smart action: proposal only.

This module is deliberately not exposed by HTTP, MCP or an LLM tool yet.
A trusted session/controller supplies the seller and store, never the model.
The existing manual price engine is the sole source of price/floor validation.
No confirmation, queue creation, provider request or AI call occurs here.
"""
from dataclasses import dataclass, field

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from billing.access import effective_plan, has_plan_capability
from billing.models import OwnerAISettings
from .manual_price_edits import EditError, OBSERVATION_AGE, PREVIEW_SECONDS, prepare_preview
from .models import GuardAccount, Product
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


def prepare_agent_price_proposal(*, user_id, store_id, name, arguments):
    """Trusted backend boundary. Disabled until proposal/approval acceptance."""
    if not getattr(settings, "NOSALE_SMART_ACTION_PROPOSALS_READY", False):
        raise ActionUnavailable("Управляющий агент пока отключён.")
    if type(user_id) is not int or type(store_id) is not int or min(user_id, store_id) < 1:
        raise ActionUnavailable("Недоступный магазин.")
    intent = parse_action(name, arguments)
    with transaction.atomic():
        if not get_user_model().objects.filter(pk=user_id, is_active=True).exists():
            raise ActionUnavailable("Доступ недоступен.")
        if effective_plan(user_id) != "smart" or not all(
                has_plan_capability(user_id, cap) for cap in ("store_advice", "discount_guard")):
            raise ActionUnavailable("Необходим действующий Smart с защитой скидок.")
        policy = OwnerAISettings.objects.filter(pk=1).first()
        if not policy or not policy.ready_for_gateway:
            raise ActionUnavailable("AI отключён владельцем.")
        account = GuardAccount.objects.select_for_update().filter(
            pk=store_id, user_id=user_id, marketplace="wb").first()
        if account is None:
            raise ActionUnavailable("Недоступный магазин.")
        now = timezone.now()
        facts = list(Product.objects.filter(account=account, active=True, nm_id__in=intent.nm_ids)
                     .values_list("nm_id", "checked_at"))
        if len(facts) != len(intent.nm_ids):
            raise EditError("Некоторые выбранные товары недоступны.")
        oldest = min(stamp for _, stamp in facts)
        if oldest < now - OBSERVATION_AGE or any(stamp > now for _, stamp in facts):
            raise EditError("Данные устарели. Сначала синхронизируйте магазин.")
        token, rows = prepare_preview(account, list(intent.nm_ids), intent.price, intent.discount)
        # Expose only typed values. Titles are unnecessary for tool execution;
        # the authenticated UI can resolve them separately from its own store.
        safe_rows = tuple(tuple((key, row[key]) for key in (
            "nmID", "before_price", "before_discount", "target_price", "target_discount",
            "limit", "floor")) for row in rows)
        return AgentPricePreview(token, safe_rows, oldest.isoformat(), account.pk)
