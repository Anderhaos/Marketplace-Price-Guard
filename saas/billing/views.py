"""Subscription purchase screens and signed Tochka webhook entrypoint."""
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from .models import AccessGrant, SubscriptionPayment
from .plans import tariff_offers
from .service import apply_verified_event, create_checkout, create_formula_checkout
from .formula_confirmation import selected_policy, verify_confirmation
from .formula_checkout import FormulaQuoteUnavailable
from .tochka import (
    AcquiringUnavailable, InvalidWebhook,
    configured, validate_payment_url, verify_tochka_webhook,
)
from .trial import access_snapshot
from .standard_tiers import CatalogTooLarge, CatalogUnknown
from .marketplace_limits import seller_limits

_log = logging.getLogger(__name__)


@login_required
def subscription(request):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    from guard.models import GuardAccount
    if not request.user.is_superuser and GuardAccount.objects.filter(user=request.user).exists():
        from guard.views import settings_view
        return settings_view(request, billing_entry=True)
    return render(request, "billing/subscription.html", subscription_context(request.user))


def subscription_context(user):
    offers = tariff_offers(user.pk)
    state = access_snapshot(user.pk, include_payment=True)
    renewal = next((offer for offer in offers if offer["name"] == state["active_tariff_label"]), None)
    if renewal is None and len(offers) == 1:
        renewal = offers[0]
    return {
        "billing_enabled": configured(),
        "tariff_offers": offers,
        "renewal_offer": renewal,
        "marketplace_limits": seller_limits(user.pk),
        "subscription_state": state,
        "payments": SubscriptionPayment.objects.filter(user=user).order_by("-created_at")[:8],
    }


@login_required
@require_POST
@never_cache
def checkout(request):
    if not configured():
        messages.info(request, "Приём платежей пока не открыт.")
        return redirect("subscription")
    try:
        plan = request.POST.get("plan", "standard")
        policy = selected_policy()
        if plan in ("standard", "standard_s", "standard_m", "standard_l") and policy is not None:
            if plan != "standard":
                raise FormulaQuoteUnavailable("Выберите актуальный тариф Standard.")
            digest, confirmation_id = verify_confirmation(request.POST.get("formula_confirmation", ""),
                                         request.user.pk, policy)
            payment = create_formula_checkout(request.user.pk, policy=policy,
                expected_fingerprint=digest, require_selected=True, confirmation_id=confirmation_id)
        elif request.POST.get("formula_confirmation"):
            raise FormulaQuoteUnavailable("Версия тарифа изменилась. Получите новый расчёт.")
        else:
            payment = create_checkout(request.user.pk, plan=plan)
    except FormulaQuoteUnavailable as exc:
        messages.error(request, str(exc))
        return redirect("subscription")
    except (CatalogTooLarge, CatalogUnknown) as exc:
        messages.error(request, str(exc))
        return redirect("subscription")
    except AcquiringUnavailable:
        _log.warning("nosale_billing_link_unavailable")
        messages.error(request, "Платёжная ссылка временно недоступна. Проверьте статус платежа перед повторной оплатой.")
        return redirect("subscription")
    # Chromium applies form-action 'self' to the entire POST redirect chain.
    # End the form navigation at a same-origin GET document; the verified
    # bank URL is opened by a normal top-level navigation, not a form redirect.
    return redirect(f"{reverse('billing_return')}?payment={payment.pk}&checkout=1")


@login_required
@never_cache
def payment_return(request):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    payment_id = request.GET.get("payment", "")
    if not payment_id.isascii() or not payment_id.isdecimal() or len(payment_id) > 18:
        return redirect("subscription")
    payment = SubscriptionPayment.objects.filter(user=request.user, pk=int(payment_id)).first()
    if payment is None:
        return redirect("subscription")
    # Only an owned, pending, unexpired payment with a valid bank URL can
    # be opened. No new payment is created by a GET, and the URL is never
    # accepted from browser input.
    bank_url = None
    if (configured() and payment.status == "pending" and payment.operation_id
            and payment.link_expires_at and payment.link_expires_at > timezone.now()
            and payment.payment_url):
        try:
            bank_url = validate_payment_url(payment.payment_url)
        except AcquiringUnavailable:
            pass
    if request.GET.get("checkout") == "1" and bank_url:
        response = render(request, "billing/handoff.html", {
            "payment": payment, "bank_url": bank_url,
        })
        response["Referrer-Policy"] = "no-referrer"
        return response
    # A browser-controlled return URL never activates access.
    paid_grant = AccessGrant.objects.filter(
        source_ref=f"nosale:tochka:{payment.pk}", user=request.user,
        source="payment",
    ).first() if payment.status == "paid" else None
    return render(request, "billing/return.html", {
        "payment": payment, "paid_grant": paid_grant, "can_resume": bool(bank_url),
        "subscription_state": access_snapshot(request.user.pk),
    })


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def tochka_webhook(request):
    if request.method in ("GET", "HEAD"):
        # Needed for Tochka initial endpoint availability checks.
        return HttpResponse(status=200)
    if not configured():
        # Tochka sends a test POST while registering a webhook, and requires
        # HTTP 200. Acknowledge with NO JWT parse, DB write or grant while
        # acquiring is disabled. Disabled seller checkout remains blocked.
        return HttpResponse(status=200)
    if request.content_type != "text/plain":
        return HttpResponse(status=200)
    try:
        event = verify_tochka_webhook(request.body)
        outcome = apply_verified_event(event)
        _log.info("nosale_bank_event_processed outcome=%s", outcome)
    except InvalidWebhook:
        # Never log the JWT/token/body. Acknowledge rejected unsolicited events
        # to avoid excessive retries against a public endpoint.
        _log.warning("nosale_bank_event_rejected")
    except Exception:
        _log.exception("nosale_bank_event_processing_error")
        return HttpResponse(status=503)  # provider retries transient DB outages
    return HttpResponse(status=200)
