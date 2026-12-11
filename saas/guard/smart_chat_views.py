"""Authenticated, same-origin Smart controller; no model-supplied approvals."""
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from billing.access import effective_plan, has_plan_capability
from .agent_actions import (PRICE_ACTION, ActionUnavailable, set_action_consent, confirm_price_proposal,
                            cancel_price_proposal, price_proposal_status)
from .ai_gateway import AIGatewayUnavailable
from .manual_price_edits import EditError
from .models import AssistantMessage, SmartActionConsent, SmartActionProposal
from .smart_chat import run_chat_turn
from .smart_voice import voice_configured
from .stores import owned_store, selected_store
from .views import _scheduled_wb_edit_due


def _id(value):
    try:
        return UUID(value)
    except (TypeError, ValueError, AttributeError) as exc:
        raise EditError("Некорректный идентификатор.") from exc


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def smart_chat(request):
    if not (settings.NOSALE_SMART_CHAT_READY and settings.NOSALE_SMART_ACTION_PROPOSALS_READY):
        raise Http404
    user = request.user
    if not user.is_active or user.is_superuser:
        return HttpResponseForbidden("Только кабинет продавца")
    if effective_plan(user.pk) != "smart" or not all(
            has_plan_capability(user.pk, cap) for cap in ("store_advice", "discount_guard")):
        return HttpResponseForbidden("Необходим Smart")
    if request.method == "POST":
        account = owned_store(request, request.POST.get("store_id"), marketplace="wb")
    elif request.GET.get("store_id"):
        account = owned_store(request, request.GET.get("store_id"), marketplace="wb")
    else:
        account = selected_store(request)
        if account.marketplace != "wb":
            return HttpResponseForbidden("Smart пока поддерживает WB")
    scope = {"user_id": user.pk, "store_id": account.pk}
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "consent":
                if request.POST.get("enabled") not in ("0", "1"):
                    raise EditError("Некорректное согласие.")
                if request.POST["enabled"] == "1" and request.POST.get("ai_consent") != "1":
                    raise EditError("Подтвердите согласие на обработку команд.")
                set_action_consent(**scope, enabled=request.POST["enabled"] == "1")
            elif action == "send":
                state = run_chat_turn(**scope, request_id=_id(request.POST.get("request_id")),
                                      question=request.POST.get("question", ""))
                if state != "success":
                    messages.info(request, "Команда уже зарегистрирована. Проверьте историю или отправьте новую.")
            elif action == "confirm":
                confirm_price_proposal(**scope, proposal_id=_id(request.POST.get("proposal_id")),
                    confirmed=request.POST.get("confirmed") == "1", schedule=_scheduled_wb_edit_due)
            elif action == "cancel":
                cancel_price_proposal(**scope, proposal_id=_id(request.POST.get("proposal_id")))
            else:
                raise EditError("Неизвестное действие.")
        except (EditError, ActionUnavailable, AIGatewayUnavailable) as exc:
            messages.error(request, str(exc))
        return redirect(reverse("smart_chat") + f"?store_id={account.pk}")
    consent = SmartActionConsent.objects.filter(account=account, enabled=True).exists()
    history = list(AssistantMessage.objects.filter(user=user, account=account,
                    ai_request__source="chat").order_by("-created_at", "-pk")[:30])
    proposals = [price_proposal_status(**scope, proposal_id=pk) for pk in
                 SmartActionProposal.objects.filter(account=account,action=PRICE_ACTION).order_by("-created_at").values_list("pk", flat=True)[:10]]
    return render(request, "guard/smart_chat.html", {"account": account, "consent": consent,
        "history": list(reversed(history)), "proposals": proposals, "request_id": uuid4(),
        "ads_available": settings.NOSALE_SMART_ADS_READY,
        "analytics_available": settings.NOSALE_SMART_ANALYTICS_READY,
        "fulfillment_available": settings.NOSALE_SMART_FULFILLMENT_READY,
        "content_available": settings.NOSALE_SMART_CONTENT_READY,
        "voice_available": bool(consent and voice_configured())})
