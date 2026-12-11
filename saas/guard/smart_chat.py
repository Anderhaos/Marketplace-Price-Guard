"""Bounded model tool selection for seller-owned WB stores.

The model cannot confirm, cancel, queue, impersonate, or send writes.
Read results and proposal cards are deterministic; no generated claim of success.
"""
from datetime import timedelta
import re
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.contrib.auth import get_user_model

from billing.ai_platform_connection import is_verified_tool_model
from billing.models import OwnerAISettings, OwnerMCPSettings
from nosale_mcp.client import definitions, call_owned_tool
from .agent_actions import (PRICE_ACTION, ActionUnavailable, action_definition,
                            create_price_proposal, _account, _consent, _owner_policy)
from .ai_gateway import AIGatewayUnavailable, gateway_choose_tool, is_gateway_configured
from .ai_safety import contains_credential
from .manual_price_edits import EditError
from .models import AssistantAIRequest, AssistantMessage, Product

FIND = "wb_find_product"
READ_TOOLS = {"wb_overview", "wb_events", "wb_promotions", "wb_analytics"}


def _gate(user_id, store_id, *, locked=False):
    if not getattr(settings, "NOSALE_SMART_CHAT_READY", False):
        raise ActionUnavailable("Чат Smart пока недоступен.")
    account = _account(user_id, store_id, locked=locked)
    policy = _owner_policy(user_id)
    if not policy.ai_platform_cost_cap_confirmed:
        raise ActionUnavailable("Лимит расходов AI не подтверждён.")
    return account, policy, _consent(account)


def _tools():
    policy = OwnerMCPSettings.runtime()
    if not policy or not policy.enabled or not policy.wb_enabled:
        raise ActionUnavailable("Инструменты Smart отключены.")
    result = [item for item in definitions("wb", policy=policy)
              if item["function"]["name"] in READ_TOOLS]
    if policy.allows("wb_products"):
        result.append({"type": "function", "function": {
            "name": FIND, "description": "Find cached products by exact WB article, seller SKU or title fragment; return candidates, never modify.",
            "parameters": {"type": "object", "additionalProperties": False, "required": ["query"],
                           "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 120}}}}})
        fn = action_definition()
        # The gateway has a bounded argument body; cap a chat batch at 20.
        fn["parameters"]["properties"]["nm_ids"]["maxItems"] = 20
        result.append({"type": "function", "function": fn})
    if not result:
        raise ActionUnavailable("Нет доступных инструментов Smart.")
    return result


def _find(account, arguments):
    if (type(arguments) is not dict or set(arguments) != {"query"}
            or type(arguments["query"]) is not str):
        raise EditError("Укажите артикул или название товара.")
    query = arguments["query"].strip()
    if not 1 <= len(query) <= 120 or contains_credential(query):
        raise EditError("Некорректный поиск товара.")
    policy = OwnerMCPSettings.runtime()
    if not policy or not policy.allows("wb_products"):
        raise ActionUnavailable("Поиск товаров отключён.")
    qs = Product.objects.filter(account=account, active=True)
    by_article = (Q(nm_id=int(query)) if query.isascii() and query.isdecimal()
                  and len(query) <= 19 and 0 < int(query) < 2**63 else Q(pk__in=[]))
    exact = qs.filter(by_article | Q(vendor_code__iexact=query))
    matches = exact if exact.exists() else qs.filter(title__icontains=query)
    count = matches.count()
    limit = min(5, policy.max_products)
    lines = [f"Найдено товаров: {count}. Сохранённые данные NoSale, не запрос к WB."]
    for item in matches.order_by("nm_id")[:limit]:
        title = item.title[:100]
        if contains_credential(title):
            title = "Товар"
        lines.append(f"{item.nm_id} · {title} · цена {item.price if item.price is not None else 'нет данных'} {item.currency}, скидка {item.current_discount}% · {item.checked_at:%d.%m %H:%M} UTC")
    if count > 1:
        lines.append("Для изменения укажите точный артикул.")
    if count > limit:
        lines.append("Показана часть результатов.")
    return "\n".join(lines)


def _read_answer(name, result):
    if name == "wb_overview":
        metrics = result.get("metrics", {})
        lines = [f"Товаров: {metrics.get('active_products', 'нет данных')}; выше лимита: {metrics.get('over_limit', 'нет данных')}; изменений цен за сутки: {metrics.get('price_changes_24h', 'нет данных')}.",
                 f"Последний снимок: {result.get('last_observed_at') or 'нет данных'}.",
                 "Данные могут быть устаревшими." if result.get("data_stale") else "Сохранённые наблюдения NoSale."]
    elif name == "wb_analytics":
        p=result.get("period") or {}
        current=p.get("selected") or {}
        lines=[f"Сохранённая воронка WB: {current.get('start', '—')} — {current.get('end', '—')}; снимок {result.get('fetched_at') or 'отсутствует'}.",
               "Выборка неполная." if result.get("partial") else "Выборка завершена."]
        if result.get("stale"): lines.append("Данные устарели или не подтверждены.")
        for row in result.get("items",[])[:5]:
            a,b=row.get("selected",{}),row.get("past",{})
            lines.append(f"WB {row.get('nm_id')}: заказы {a.get('orders')} / {b.get('orders')}, выкупы {a.get('buyouts')}, отмены {a.get('cancels')}; None = неизвестно.")
        lines.append("Не финансовая выручка или прибыль.")
    elif name == "wb_events":
        labels = {"price_changed": "Цена / скидка изменилась", "confirmed": "Подтверждено", "submitted": "Отправлено", "upload_error": "Ошибка загрузки"}
        lines = ["Последние события по сохранённому журналу:"] + [
            f"{labels.get(row.get('kind'), 'Событие')} · WB {row.get('nm_id') or 'магазин'} · {row.get('observed_at')}"
            for row in result.get("events", [])[:10]]
        if len(lines) == 1:
            lines.append("Нет событий.")
    else:
        lines = [f"Сохранённые акции WB · снимок {result.get('fetched_at') or 'отсутствует'}.",
                 "Покрытие неполное." if result.get("partial") else "Сохранённый календарь."]
        for row in result.get("items", [])[:5]:
            title = str(row.get("name") or "")[:100]
            if contains_credential(title):
                title = "Акция"
            lines.append(f"{row.get('id')} · {title} · {'автоакция' if row.get('type') == 'auto' else 'обычная' if row.get('type') == 'regular' else 'тип неизвестен'}")
        lines.append("Финансирование и прибыль не подтверждены.")
    return "\n".join(lines)[:1800]


def run_chat_turn(*, user_id, store_id, request_id, question):
    if (not isinstance(request_id, UUID) or type(question) is not str
            or not 1 <= len(question.strip()) <= 400 or contains_credential(question)):
        raise EditError("Введите команду до 400 символов, без токенов и паролей.")
    question = question.strip()
    with transaction.atomic():
        account, _, consent = _gate(user_id, store_id, locked=True)
        existing = AssistantAIRequest.objects.filter(account=account, user_id=user_id,
                                                      request_id=request_id, source="chat").first()
        if existing:
            return existing.status
        # Same user -> owner setting lock ordering as scheduled AI. One shared budget.
        policy = OwnerAISettings.objects.select_for_update().get(pk=1)
        if not policy.ready_for_gateway or not policy.ai_platform_cost_cap_confirmed:
            raise ActionUnavailable("AI отключён.")
        model_id = policy.gateway_model_id
        if not is_gateway_configured(model_id=model_id) or not is_verified_tool_model(model_id):
            raise ActionUnavailable("Модель с инструментами не подтверждена.")
        tools = _tools()
        now = timezone.now()
        recent = AssistantAIRequest.objects.filter(user_id=user_id, source="chat")
        if (recent.filter(created_at__gte=now-timedelta(days=1)).count() >= policy.smart_questions_per_day
                or recent.filter(created_at__gte=now-timedelta(minutes=1)).count() >= 8):
            raise ActionUnavailable("Лимит команд Smart исчерпан.")
        reserve = policy.smart_reserve_kopeks
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        spent = AssistantAIRequest.objects.filter(created_at__gte=month).aggregate(total=Sum("reserved_kopeks"))["total"] or 0
        if type(reserve) is not int or reserve < 1 or spent+reserve > policy.monthly_budget_kopeks:
            raise ActionUnavailable("Бюджет AI исчерпан.")
        call = AssistantAIRequest.objects.create(user_id=user_id, account=account, request_id=request_id,
            source="chat", model_id=model_id, reserved_kopeks=reserve)
        consent_revision, policy_revision = consent.revision, policy.updated_at
        timeout = policy.timeout_seconds

    try:
        # Send only the seller's explicitly submitted command. Stored seller data
        # stays in deterministic tools/UI, never sent back to the model here.
        selection, _, usage = gateway_choose_tool(model_id=model_id, timeout_seconds=timeout, tools=tools,
            messages=[{"role": "system", "content": (
                "Ты выбираешь один инструмент NoSale для команды продавца. "
                "Выбирай изменение цены/скидки только если явно указаны артикул WB и целевые значения. "
                "По названию товара сначала используй поиск. Не придумывай артикулы, не вычисляй цены из неизвестных фактов. "
                "Предложение не является подтверждением. Не запрашивай секреты. "
                "Не выбирай инструмент для недоступных действий.")},
                {"role": "user", "content": question}])
        with transaction.atomic():
            account, policy, consent = _gate(user_id, store_id, locked=True)
            if policy.updated_at != policy_revision or consent.revision != consent_revision:
                raise ActionUnavailable("Согласие или настройки изменились.")
            allowed = {item["function"]["name"] for item in _tools()}
            if selection is None:
                answer = "Уточните команду: артикул WB, новую цену или скидку. Можно запросить поиск товара, сводку, события или акции."
            else:
                name, arguments = selection["name"], selection["arguments"]
                if name not in allowed:
                    raise ActionUnavailable("Инструмент отключён.")
                if name == PRICE_ACTION:
                    if type(arguments.get("nm_ids")) is not list or len(arguments["nm_ids"]) > 20:
                        raise EditError("До 20 товаров за команду.")
                    # Explicit articles must appear as whole numeric tokens in the
                    # human command; a model may not invent target IDs.
                    numeric = set(re.findall(r"(?<!\d)\d+(?!\d)", question))
                    if any(str(nm) not in numeric for nm in arguments["nm_ids"]):
                        raise EditError("Укажите точные артикулы WB в команде.")
                    if any(str(arguments[key]) not in numeric for key in ("price", "discount") if key in arguments):
                        raise EditError("Укажите точную новую цену или скидку цифрами.")
                    proposal = create_price_proposal(user_id=user_id, store_id=store_id,
                        request_id=request_id, name=name, arguments=arguments)
                    answer = f"Подготовлено предложение для {len(proposal['items'])} товаров. Проверьте значения и подтвердите отдельно. Ничего не отправлено в WB."
                elif name == FIND:
                    answer = _find(account, arguments)
                else:
                    # Internal MCP call, never WB/provider network. Read only.
                    result = call_owned_tool(get_user_model().objects.get(pk=user_id), account, name, arguments)
                    answer = _read_answer(name, result)
                _, after_policy, after_consent = _gate(user_id, store_id)
                if after_policy.updated_at != policy_revision or after_consent.revision != consent_revision:
                    raise ActionUnavailable("Согласие или настройки изменились.")
            AssistantMessage.objects.create(user_id=user_id, account=account, ai_request=call,
                                            question=question, answer=answer[:2000], mode="smart")
            call.status = "success"
            call.input_tokens = min(1000000, max(0, usage.get("input_tokens", 0)))
            call.output_tokens = min(1000000, max(0, usage.get("output_tokens", 0)))
            call.save(update_fields=["status", "input_tokens", "output_tokens"])
        return "success"
    except (EditError, ActionUnavailable):
        AssistantAIRequest.objects.filter(pk=call.pk).update(status="failed")
        raise
    except Exception as exc:
        AssistantAIRequest.objects.filter(pk=call.pk).update(status="failed")
        raise AIGatewayUnavailable("Не удалось обработать команду. Изменения не подтверждены.") from exc
