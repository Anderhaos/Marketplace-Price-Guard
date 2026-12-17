"""Shared seller confirmation; no publication action or seeded selection."""
from decimal import Decimal
import re
from uuid import UUID, uuid4

from django.core import signing

from .formula_checkout import FormulaQuoteUnavailable, prepare_standard_quote
from .models import StandardFormulaSelection
from .tochka import configured

SALT = "nosale.standard.formula.confirmation.v2"
MAX_AGE = 600


def admitted(row, user_id):
    return bool(row.public or (
        type(user_id) is int and isinstance(row.pilot_user_ids, list)
        and all(type(pk) is int and pk > 0 for pk in row.pilot_user_ids)
        and user_id in row.pilot_user_ids))


def selected_policy(*, lock=False, buyer=None):
    qs = StandardFormulaSelection.objects.select_related("revision").filter(pk=1)
    if lock:
        qs = qs.select_for_update()
    row = qs.first()
    if row and buyer is not None and not admitted(row, buyer):
        raise FormulaQuoteUnavailable("Приём платежей по этому тарифу пока не открыт.")
    return row.revision if row else None


def confirmed_offer(offer, user_id, policy):
    result = {**offer, "formula_mode": True, "price_kopeks": None, "price_rub": None,
              "can_buy": False, "formula_confirmation": ""}
    row = StandardFormulaSelection.objects.filter(pk=1, revision=policy).first()
    if not row or not admitted(row, user_id):
        return result
    if user_id is None or offer["price_kopeks"] is None or not configured():
        return result
    try:
        q, digest = prepare_standard_quote(user_id, policy)
    except FormulaQuoteUnavailable:
        return result
    result.update(formula_products=q["products"],
                  formula_service=Decimal(q["service_kopecks"]) / 100,
                  formula_sync=Decimal(q["resource_charge_kopecks"]) / 100,
                  formula_tolerance=q["tolerance_percent"],
                  price_kopeks=q["amount_kopecks"],
                  price_rub=Decimal(q["amount_kopecks"])/100,
                  can_buy=True,
                  formula_confirmation=signing.dumps(
                      {"user": user_id, "policy": policy.pk, "digest": digest,
                       "intent": uuid4().hex}, salt=SALT))
    return result


def verify_confirmation(token, user_id, policy):
    invalid = FormulaQuoteUnavailable("Расчёт недействителен или устарел. Получите новую цену.")
    if not isinstance(token, str) or not token or len(token)>2048:
        raise invalid
    try:
        value = signing.loads(token, salt=SALT, max_age=MAX_AGE)
    except (signing.BadSignature, ValueError, TypeError):
        raise invalid
    if (not isinstance(value, dict) or set(value) != {"user","policy","digest","intent"}
            or value["user"] != user_id or value["policy"] != policy.pk
            or not isinstance(value["digest"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", value["digest"])
            or not isinstance(value["intent"], str)
            or not re.fullmatch(r"[a-f0-9]{32}", value["intent"])):
        raise invalid
    return value["digest"], UUID(hex=value["intent"])
