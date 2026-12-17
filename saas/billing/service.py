"""NoSale one-time subscription payments, with a server-authoritative AccessGrant ledger.

Access is granted ONLY from verified, matching bank events. Browser redirects
can never activate a payment. Repeat events and concurrent requests are safe.
"""
import calendar
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import AccessGrant, SubscriptionPayment, FormulaCheckoutConfirmation
from .formula_checkout import (FormulaQuoteUnavailable, prepare_standard_quote,
                               record_formula_snapshot, validate_snapshot)
from .trial import next_paid_period_start
from .standard_tiers import quote
from .tochka import (
    AcquiringUnavailable, InvalidWebhook, approved_price_kopeks,
    configured, create_tochka_link, normalize_bank_event, get_tochka_operation,
    validate_payment_url,
)


def _add_months(date, months):
    total = date.year * 12 + date.month - 1 + months
    year, month = divmod(total, 12)
    month += 1
    return date.replace(year=year, month=month, day=min(date.day, calendar.monthrange(year, month)[1]))


def create_checkout(user_id, *, plan="standard"):
    if not configured():
        raise AcquiringUnavailable("Оплата пока не подключена")
    payment_error = None
    with transaction.atomic():
        # Serialized per seller: repeated clicks reuse the same unexpired link.
        user = get_user_model().objects.select_for_update().get(pk=user_id)
        from .formula_confirmation import selected_policy
        # The existing offer row serializes first pilot selection with fixed checkout.
        if plan in ("standard", "standard_s", "standard_m", "standard_l"):
            from .models import OwnerTariffOffer
            OwnerTariffOffer.objects.select_for_update().filter(slug="standard").first()
        if plan in ("standard", "standard_s", "standard_m", "standard_l") and selected_policy() is not None:
            raise FormulaQuoteUnavailable("Подтвердите новый расчёт Standard.")
        selected = quote(plan, user_id)
        plan, amount = selected.plan, selected.amount
        now = timezone.now()
        if plan == "standard" and SubscriptionPayment.objects.filter(
                user=user, provider="tochka", plan="standard",
                status__in=("pending", "failed"), link_expires_at__gt=now,
                formula_snapshot__isnull=False).exists():
            raise FormulaQuoteUnavailable("Есть незавершённый платёж Standard.")
        existing = SubscriptionPayment.objects.filter(
            user=user, provider="tochka", status="pending", plan=plan,
            amount_kopeks=amount, period_months=1,
            standard_tier=selected.tier, standard_max_products=selected.max_products,
            link_expires_at__gt=now, formula_snapshot__isnull=True,
        ).exclude(payment_url="").order_by("-created_at").first()
        if existing:
            return existing
        payment = SubscriptionPayment.objects.create(
            user=user, provider="tochka", plan=plan, amount_kopeks=amount,
            currency="RUB", period_months=1,
            standard_tier=selected.tier, standard_max_products=selected.max_products,
            link_expires_at=now + timedelta(minutes=30),
        )
        # Keep a durable payment row even if Tochka times out. Never fabricate a
        # successful payment from a network error, local redirect, or test token.
        try:
            url, operation_id = create_tochka_link(payment)
        except AcquiringUnavailable as error:
            payment.status = "failed"
            payment.save(update_fields=["status"])
            payment_error = error
        else:
            payment.payment_url = url
            payment.operation_id = operation_id
            payment.save(update_fields=["payment_url", "operation_id"])
    if payment_error:
        raise payment_error
    return payment



def create_formula_checkout(user_id, *, policy, expected_fingerprint, require_selected=False,
                            confirmation_id=None):
    """Server-owned checkout; seller actions require a verified signed intent.

    The caller must be a future approved formula rollout controller. A draft
    ID/fingerprint from a browser must never call this directly. Reuse an
    unexpired matching invoice; reject a different outstanding formula or
    legacy invoice, rather than issuing two concurrently payable links.
    """
    from django.core.exceptions import ValidationError
    from .formula_checkout import _digest
    if not configured():
        raise AcquiringUnavailable("Оплата пока не подключена")
    if (not _digest(expected_fingerprint)
            or require_selected and not isinstance(confirmation_id, uuid.UUID)
            or confirmation_id is not None and not isinstance(confirmation_id, uuid.UUID)):
        raise FormulaQuoteUnavailable("Подтвердите актуальный расчёт подписки.")
    with transaction.atomic():
        user = get_user_model().objects.select_for_update().get(pk=user_id, is_active=True)
        from .formula_confirmation import selected_policy
        current = selected_policy(lock=True, buyer=user_id)
        if require_selected or current:
            if not require_selected or current is None or current.pk != policy.pk:
                raise FormulaQuoteUnavailable("Версия тарифа изменилась. Получите новый расчёт.")
        if confirmation_id is not None:
            intent = FormulaCheckoutConfirmation.objects.select_related("payment").filter(
                pk=confirmation_id).first()
            if intent is not None:
                previous = intent.payment
                snapshot = getattr(previous, "formula_snapshot", None)
                if (previous.user_id != user.pk or snapshot is None
                        or snapshot.policy_id != policy.pk
                        or snapshot.fingerprint != expected_fingerprint):
                    raise FormulaQuoteUnavailable("Подтверждение уже использовано.")
                try:
                    validate_snapshot(snapshot)
                except ValidationError as exc:
                    raise FormulaQuoteUnavailable("Сохранённый расчёт требует проверки.") from exc
                # A terminal or expired invoice is a result, not a new order.
                # The existing return view decides whether it may be opened.
                return previous
        # Existing sale availability and fiscal checks remain mandatory.
        approved_price_kopeks("standard")
        now = timezone.now()
        q, digest = prepare_standard_quote(user.pk, policy, now=now)
        if digest != expected_fingerprint:
            raise FormulaQuoteUnavailable("Расчёт изменился. Получите новую цену.")
        outstanding = list(SubscriptionPayment.objects.filter(
            user=user, provider="tochka", plan="standard",
            status__in=("pending", "failed"), link_expires_at__gt=now,
        ).select_for_update().order_by("pk"))
        if outstanding:
            # Even a timed-out request may have been accepted by the bank.
            # Do not retry an uncertain create or replace a still-live link.
            if len(outstanding) == 1:
                previous = outstanding[0]
                snapshot = getattr(previous, "formula_snapshot", None)
                if snapshot is not None:
                    try:
                        validate_snapshot(snapshot)
                    except ValidationError as exc:
                        raise FormulaQuoteUnavailable("Сохранённый расчёт требует проверки.") from exc
                    if snapshot.fingerprint == digest and previous.status == "pending":
                        if previous.operation_id and previous.payment_url:
                            validate_payment_url(previous.payment_url)
                        elif confirmation_id is None:
                            raise FormulaQuoteUnavailable("Платёж ещё обрабатывается.")
                        if confirmation_id is not None:
                            FormulaCheckoutConfirmation.objects.create(
                                pk=confirmation_id, payment=previous)
                        return previous
            raise FormulaQuoteUnavailable("Есть незавершённый платёж. Проверьте его или дождитесь истечения ссылки.")
        payment = SubscriptionPayment.objects.create(
            user=user, provider="tochka", plan="standard",
            amount_kopeks=q["amount_kopecks"], currency="RUB", period_months=1,
            link_expires_at=now + timedelta(minutes=30),
        )
        # Commit the local payment and immutable quote before any bank call.
        # Another checkout sees the pending row even if transport is in flight.
        record_formula_snapshot(payment.pk, user.pk, policy, digest)
        if confirmation_id is not None:
            FormulaCheckoutConfirmation.objects.create(pk=confirmation_id, payment=payment)
    try:
        url, operation_id = create_tochka_link(payment)
    except AcquiringUnavailable:
        # A concurrent verified bank event may already have activated access.
        # Never overwrite paid/refunded state after an uncertain network reply.
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=user_id)
            SubscriptionPayment.objects.filter(pk=payment.pk,status="pending").update(status="failed")
        raise
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user_id)
        payment = SubscriptionPayment.objects.select_for_update().get(pk=payment.pk)
        if payment.operation_id and payment.operation_id != operation_id:
            raise AcquiringUnavailable("Получен другой идентификатор банковской операции.")
        if payment.status == "pending":
            payment.payment_url = url
            payment.operation_id = operation_id
            payment.save(update_fields=["payment_url", "operation_id"])
    return payment


def _money_to_kopeks(value):
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidWebhook("Invalid amount") from exc
    if not decimal.is_finite() or decimal < 0 or decimal.as_tuple().exponent < -2:
        raise InvalidWebhook("Invalid amount")
    return int(decimal * 100)


@transaction.atomic
def apply_verified_event(payload):
    event = normalize_bank_event(payload)
    operation = event["operation_id"]
    link_id = event["payment_link_id"]
    if not isinstance(operation, str) or not operation or len(operation) > 128:
        raise InvalidWebhook("Missing operation identifier")
    # link id is a NoSale DB pk, unique only inside this application.
    # The NoSale prefix prevents collision with other services at the same
    # merchant. Keep historical numeric references for already issued links.
    if isinstance(link_id, str) and link_id.startswith("nosale-"):
        link_id = link_id[len("nosale-"):]
    if not isinstance(link_id, str) or not link_id.isdecimal() or len(link_id) > 18:
        raise InvalidWebhook("Missing independent payment link ID")
    candidate = SubscriptionPayment.objects.filter(pk=int(link_id), provider="tochka").first()
    if candidate is None:
        raise InvalidWebhook("Unknown payment")
    # Serialize all payments for the same account so concurrent bank events
    # cannot create overlapping monthly grants.
    get_user_model().objects.select_for_update().get(pk=candidate.user_id)
    payment = SubscriptionPayment.objects.select_for_update().get(pk=candidate.pk)
    if payment is None:
        raise InvalidWebhook("Unknown payment")
    if payment.plan not in ("standard", "smart"):
        raise InvalidWebhook("Unsupported stored plan")
    if payment.operation_id and payment.operation_id != operation:
        raise InvalidWebhook("Wrong operation ID")
    if (str(event["merchant_id"]) != settings.TOCHKA_MERCHANT_ID
            or str(event["customer_code"]) != settings.TOCHKA_CUSTOMER_CODE):
        raise InvalidWebhook("Foreign merchant")
    if event["amount"] is None or _money_to_kopeks(event["amount"]) != payment.amount_kopeks:
        raise InvalidWebhook("Amount mismatch")
    status = event["status"]
    if status == "REFUNDED":
        if payment.status == "refunded":
            return "duplicate_refund"
        # A verified refund can arrive before an approval; it must be terminal
        # so a delayed APPROVED event cannot grant access after money returned.
        payment.status = "refunded"
        payment.save(update_fields=["status"])
        AccessGrant.objects.filter(
            user_id=payment.user_id, source="payment",
            source_ref=f"nosale:tochka:{payment.pk}",
        ).update(revoked_at=timezone.now())
        return "refunded"
    # Pre-authorization is not money captured; do not grant access.
    if status != "APPROVED":
        return "ignored"
    if payment.status == "paid":
        return "duplicate"
    # A bank may have accepted the link but its HTTP response was lost.
    # A matching signed bank APPROVED event is stronger evidence than the
    # local failed link request, and must recover the paid entitlement.
    if payment.status not in ("pending", "failed"):
        return "ignored"
    # Legacy invoices have no formula snapshot. If one exists, its immutable
    # quote must match the verified payment before granting access.
    from django.core.exceptions import ValidationError
    from .formula_checkout import validate_snapshot
    snapshot = getattr(payment, "formula_snapshot", None)
    if snapshot is not None:
        try:
            validate_snapshot(snapshot)
        except ValidationError as exc:
            raise InvalidWebhook("Invalid stored formula quote") from exc
    if not payment.operation_id:
        payment.operation_id = operation
    now = timezone.now()
    start = next_paid_period_start(payment.user_id, at=now)
    AccessGrant.objects.create(
        user_id=payment.user_id,
        source="payment", plan=payment.plan,
        standard_tier=payment.standard_tier, standard_max_products=payment.standard_max_products,
        source_ref=f"nosale:tochka:{payment.pk}",
        starts_at=start,
        ends_at=_add_months(start, payment.period_months),
    )
    payment.status = "paid"
    payment.paid_at = now
    payment.save(update_fields=["operation_id", "status", "paid_at"])
    return "activated"

def reconcile_payment(payment):
    """Fail-closed status reconciliation using Tochka's authenticated GET.

    All monetary/merchant/order checks are reused from apply_verified_event.
    """
    if not payment.operation_id:
        return "missing_bank_operation"
    operation = get_tochka_operation(payment.operation_id)
    if operation.get("status") == "REFUNDED_PARTIALLY":
        # Partial refunds need a separately approved entitlement policy.
        from .refunds import reconcile_refund_attempt
        reconcile_refund_attempt(payment, "REFUNDED_PARTIALLY")
        return "partial_refund_manual_review"
    event = {"data": {
        "webhookType": "acquiringInternetPayment",
        "operationId": operation.get("operationId"),
        "paymentLinkId": operation.get("paymentLinkId"),
        "merchantId": operation.get("merchantId"),
        "customerCode": operation.get("customerCode"),
        "status": operation.get("status"),
        "amount": operation.get("amount"),
    }}
    result = apply_verified_event(event)
    from .refunds import reconcile_refund_attempt
    payment.refresh_from_db()
    reconcile_refund_attempt(payment, operation.get("status"))
    return result
