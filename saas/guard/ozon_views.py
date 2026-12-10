"""Ozon seller onboarding, shared policy editor and isolated Guard."""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from urllib.parse import urlencode
import re

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.db import transaction, IntegrityError
from django.db.models import F, Q
from django.http import Http404, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from billing.access import has_active_access, feature_disabled_for_active_plan, capabilities_for_plan
from billing.models import AccessGrant
from billing.trial import access_snapshot, grant_trial_once
from .models import GuardAccount, GuardEvent, OzonProduct
from .forms import DefaultDiscountForm, ProductRuleForm
from .ozon import OzonAPIError, OzonClient, seal_ozon_credentials, open_ozon_credentials
from billing.api_usage import Scope
from billing.marketplace_limits import check_connection, lock_customer, TariffLimitReached, can_add_store, seller_limits
from .stores import SESSION_KEY
from .store_identity import ozon_identity
from .ozon_guard import guard_ready, guard_connection_ready


class OzonConnectForm(forms.Form):
    name = forms.CharField(max_length=90, min_length=2, label="Название магазина")
    client_id = forms.CharField(max_length=30, label="Client ID Ozon")
    api_key = forms.CharField(
        min_length=16, max_length=4096, label="API Key Ozon",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
    )
    store_id = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def clean_client_id(self):
        value = self.cleaned_data["client_id"].strip()
        if not re.fullmatch(r"[0-9]{1,30}", value):
            raise forms.ValidationError("Client ID должен состоять из цифр.")
        return str(int(value))

    def clean_api_key(self):
        key = self.cleaned_data["api_key"].strip()
        if not key or "\n" in key or "\r" in key:
            raise forms.ValidationError("Вставьте корректный API-ключ Ozon.")
        return key


def _selected_ozon(request):
    shops = GuardAccount.objects.filter(user=request.user, marketplace="ozon").order_by("id")
    selected = request.session.get(SESSION_KEY)
    try:
        account = shops.filter(pk=int(selected)).first()
    except (ValueError, TypeError):
        account = None
    if account is None:
        account = shops.first()
    if account is not None:
        request.session[SESSION_KEY] = account.pk
    return account


def _policy_account(request):
    """Policy POSTs must target exactly the store rendered in this tab."""
    if request.user.is_superuser:
        raise Http404
    selected = request.session.get(SESSION_KEY)
    posted = request.POST.get("store_id")
    if selected is None or str(selected) != posted:
        raise Http404("Выбранный магазин изменился")
    return get_object_or_404(GuardAccount, pk=selected, user=request.user, marketplace="ozon")


def _reference_snapshot(products):
    candidates = sorted((p.product_id, str(p.seller_price), p.currency)
                        for p in products if p.reference_price is None and p.seller_price is not None
                        and p.seller_price > 0)
    return sha256(repr(candidates).encode()).hexdigest(), len(candidates)


def _policy_redirect(request):
    if request.POST.get("return_to") == "settings" and request.POST.get("action") in ("toggle_autocontrol", "apply_all", "save_limit"):
        return redirect(reverse("settings") + "?section=settings")
    from .views import _dashboard_filter_name, _dashboard_sort_name
    params = {}
    if (f := _dashboard_filter_name(request)) != "all":
        params["filter"] = f
    if (sort := _dashboard_sort_name(request)) != "default":
        params["sort"] = sort
    return redirect(reverse("ozon_dashboard") + ("?" + urlencode(params) if params else ""))


def _first_setup(account):
    return bool(settings.SAAS_PIN_AUTH_ENABLED and settings.SAAS_ACCESS_ENFORCED
                and account.marketplace == "ozon" and account.token_ciphertext
                and account.initial_sync_completed_at is not None
                and not account.enabled
                and not AccessGrant.objects.filter(user_id=account.user_id).exists())


def _policy_access(account):
    return not settings.SAAS_ACCESS_ENFORCED or has_active_access(account.user_id)


def _local_rule_access(account):
    return _policy_access(account) or _first_setup(account)


def _save_default_rule(request):
    account = _policy_account(request)
    action = request.POST.get("action")
    if action == "toggle_autocontrol":
        enabled = request.POST.get("enabled") == "on"
        with transaction.atomic():
            # Same lock order as WB setup and payment settlement: user, store.
            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            locked = GuardAccount.objects.select_for_update().get(pk=account.pk, user=request.user, marketplace="ozon")
            first = _first_setup(locked)
            products = list(OzonProduct.objects.select_for_update().filter(account=locked, active=True))
            valid = [p for p in products if p.reference_valid and p.protected_floor is None]
            may_start = (first and guard_connection_ready(locked)
                         and "discount_guard" in capabilities_for_plan("standard")
                         and bool(products) and len(valid) == len(products))
            if enabled and (not valid or not (guard_ready(locked) or may_start)):
                messages.error(request, "Для защиты подтвердите базовые цены и подключите ключ с правами записи. Для первого запуска подтвердите все товары.")
            elif enabled and locked.default_allowed_discount == 0 and request.POST.get("confirm_zero_discount") != "1":
                messages.error(request, "Подтвердите нулевой предел.")
            else:
                if enabled and first:
                    grant, created = grant_trial_once(request.user.pk)
                    if not created:
                        messages.error(request, "Пробный период уже был активирован.")
                        return _policy_redirect(request)
                GuardAccount.objects.filter(pk=locked.pk).update(enabled=enabled, apply_all_requested=False,
                    apply_requested_ids=[], check_requested=enabled, rules_version=F("rules_version") + 1)
                messages.success(request, "Защита Ozon включена. Три бесплатных дня начались." if enabled and first else
                    ("Защита Ozon включена." if enabled else "Защита Ozon выключена."))
        return _policy_redirect(request)
    if action not in ("save_limit", "apply_all"):
        return HttpResponseNotAllowed(["GET", "POST"])
    if not _local_rule_access(account):
        messages.error(request, "Для изменения правил требуется активный доступ.")
        return _policy_redirect(request)
    form = DefaultDiscountForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Введите скидку от 0 до 99%.")
        return _policy_redirect(request)
    limit = form.cleaned_data["default_allowed_discount"]
    if limit == 0 and request.POST.get("confirm_zero_discount") != "1":
        messages.error(request, "Подтвердите нулевой предел скидки.")
        return _policy_redirect(request)
    with transaction.atomic():
        locked = GuardAccount.objects.select_for_update().get(pk=account.pk, user=request.user, marketplace="ozon")
        if not _local_rule_access(locked):
            messages.error(request, "Для изменения правил требуется активный доступ.")
            return _policy_redirect(request)
        products = list(OzonProduct.objects.select_for_update().filter(account=locked, active=True))
        snapshot, count = _reference_snapshot(products)
        if count and (request.POST.get("confirm_reference") != "1"
                      or request.POST.get("reference_snapshot") != snapshot):
            messages.error(request, "Цены или состав каталога изменились. Проверьте и подтвердите базовые цены повторно.")
            return _policy_redirect(request)
        new_bases = []
        for p in products:
            if p.reference_price is None and p.seller_price is not None and p.seller_price > 0:
                p.reference_price, p.reference_currency = p.seller_price, p.currency
                new_bases.append(p)
        if new_bases:
            OzonProduct.objects.bulk_update(new_bases, ["reference_price", "reference_currency"], batch_size=500)
        queue = action == "apply_all" and guard_ready(locked)
        updates = {}
        if queue:
            updates.update(apply_all_requested=True, check_requested=True)
        if new_bases or locked.default_allowed_discount != limit:
            updates.update(default_allowed_discount=limit, rules_version=F("rules_version") + 1)
            GuardEvent.objects.create(account=locked, kind="rule",
                message=f"Предел скидки Ozon: {limit}%. Зафиксировано базовых цен: {len(new_bases)}.")
        if updates:
            GuardAccount.objects.filter(pk=locked.pk).update(**updates)
    messages.success(request, f"Предел {limit}% сохранён. " + ("Применение ожидает следующей проверки." if queue else "Цены Ozon не изменялись."))
    return _policy_redirect(request)


@login_required
def ozon_dashboard(request):
    if request.user.is_superuser:
        return redirect("/admin/")
    if request.method == "POST":
        return _save_default_rule(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    account = None if request.GET.get("connect") == "1" else _selected_ozon(request)
    if not account or not account.token_ciphertext or account.initial_sync_completed_at is None:
        if not (account and account.token_ciphertext) and not can_add_store(request.user.pk):
            messages.error(request,"Достигнут лимит подключённых магазинов по тарифу.")
            return redirect("settings")
        return render(request, "guard/ozon.html", {
            "account": account,
            "catalog_limit_blocked": bool(account and account.catalog_required_products is not None and (seller_limits(request.user.pk) or {}).get("over_products")),
            "ozon_connect_available": getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False),
            "new_form": OzonConnectForm(initial={"name": "Магазин Ozon"}),
        })
    # Same inventory UI and normalized product contract as WB; no API calls on GET.
    from .views import _dashboard_filter_name, _dashboard_sort_name, _filter_active_products, _sort_dashboard_products
    active = list(OzonProduct.objects.filter(account=account, active=True).select_related("account").order_by("offer_id", "product_id"))
    filter_name = _dashboard_filter_name(request)
    if filter_name in ("quarantine","stale"):
        filter_name = "all"
    # Backward compatibility with bookmarked monitoring filters.
    old_filter = request.GET.get("filter")
    if old_filter == "below":
        filter_name = "over_limit"
    elif old_filter == "unset":
        filter_name = "unset"
    sort_name = _dashboard_sort_name(request)
    corrected_ids = set(GuardEvent.objects.filter(account=account, kind="ozon_corrected").values_list("nm_id", flat=True))
    pending_ids = set(account.apply_requested_ids)
    if account.apply_all_requested:
        pending_ids.update(p.product_id for p in active if p.reference_valid)
    counts = {
        "all": len(active),
        "attention": sum(p.over_limit or not p.reference_valid or p.current_discount is None or p.product_id in pending_ids for p in active),
        "over_limit": sum(p.over_limit for p in active),
        "corrected": sum(p.product_id in corrected_ids for p in active),
        "no_discount": sum(p.allowed_discount_override == 0 for p in active),
        "custom_limit": sum(p.allowed_discount_override is not None and p.allowed_discount_override > 0 for p in active),
        "pending": sum(p.product_id in pending_ids for p in active),
        "unset": sum(p.effective_floor is None for p in active),
    }
    if filter_name == "attention":
        products = [p for p in active if p.over_limit or not p.reference_valid or p.current_discount is None or p.product_id in pending_ids]
    elif filter_name == "over_limit":
        products = [p for p in active if p.over_limit]
    elif filter_name == "unset":
        products = [p for p in active if p.effective_floor is None]
    else:
        products = _filter_active_products(active, filter_name, corrected_ids, pending_ids)
    if sort_name.startswith("status"):
        for product in products:
            product.v10_status_rank = (0 if product.product_id in pending_ids else
                1 if not product.reference_valid or product.current_discount is None else
                2 if product.over_limit else 3)
    products = _sort_dashboard_products(products, sort_name)
    labels = {"all": "Все", "attention": "Внимание", "over_limit": "Выше лимита", "corrected": "Исправлено",
              "no_discount": "Без скидки", "custom_limit": "Свой лимит", "pending": "В очереди", "unset": "Без правила"}
    snapshot, count = _reference_snapshot(active)
    trial_status = access_snapshot(request.user.pk)
    if not settings.SAAS_ACCESS_ENFORCED:
        trial_status = dict(trial_status, active=True)
    ready = guard_ready(account)
    setup = _first_setup(account)
    can_start_trial = (setup and guard_connection_ready(account)
                       and "discount_guard" in capabilities_for_plan("standard")
                       and bool(active) and all(p.reference_valid and p.protected_floor is None for p in active))
    return render(request, "guard/dashboard.html", {
        "ozon_first_setup": setup, "ozon_can_start_trial": can_start_trial,
        "ozon_market": True, "ozon_guard_ready": ready, "dashboard_route": "ozon_dashboard", "rule_route": "ozon_product_rule",
        "history_route": "ozon_product_history", "account": account, "products": products[:500],
        "count": len(active), "shown_count": len(products), "filter_name": filter_name,
        "filter_label": labels[filter_name], "sort_name": sort_name,
        "filter_chips": [{"key": k, "label": labels[k], "count": counts[k]}
                         for k in ("all", "attention", "corrected", "no_discount", "custom_limit", "pending", "unset")
                         if k in ("all", "attention") or
                         (k != "unset" and counts[k]) or filter_name == k],
        "corrected_card_count": counts["corrected"], "over_limit_count": counts["over_limit"], "pending_product_ids": pending_ids, "corrected_product_ids": corrected_ids,
        "data_checked_at": account.last_check_at, "wb_read_only": not ready, "token_readonly": not ready,
        "trial_status": trial_status, "reference_pending_count": count,
        "reference_snapshot": snapshot,
        "product_cards_missing": bool(active) and not any(p.photo_url for p in active),
    })


@login_required
@require_POST
def ozon_product_rule(request, product_id):
    account = _policy_account(request)
    if not _local_rule_access(account):
        messages.error(request, "Для изменения правил требуется активный доступ.")
        return _policy_redirect(request)
    if request.POST.get("no_discount") == "on":
        limit = 0
    else:
        form = ProductRuleForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Введите скидку от 0 до 99%.")
            return _policy_redirect(request)
        limit = form.cleaned_data["allowed_discount"]
    with transaction.atomic():
        locked = GuardAccount.objects.select_for_update().get(pk=account.pk, marketplace="ozon")
        if not _local_rule_access(locked):
            messages.error(request, "Для изменения правил требуется активный доступ.")
            return _policy_redirect(request)
        p = get_object_or_404(OzonProduct.objects.select_for_update(), account=locked, product_id=product_id, active=True)
        changed = []
        if p.reference_price is None:
            try:
                seen = Decimal(request.POST.get("reference_price_seen", ""))
            except (InvalidOperation, ValueError):
                seen = None
            if (request.POST.get("confirm_reference") != "1" or p.seller_price is None
                    or p.seller_price <= 0 or seen != p.seller_price or
                    request.POST.get("reference_currency_seen") != p.currency):
                messages.error(request, "Проверьте и подтвердите текущую базовую цену товара.")
                return _policy_redirect(request)
            p.reference_price, p.reference_currency = p.seller_price, p.currency
            changed.extend(["reference_price", "reference_currency"])
        if p.allowed_discount_override != limit:
            p.allowed_discount_override = limit
            changed.append("allowed_discount_override")
        queue = guard_ready(locked)
        updates = {}
        if queue:
            updates.update(apply_requested_ids=sorted(set(locked.apply_requested_ids) | {p.product_id}), check_requested=True)
        if changed:
            p.save(update_fields=changed)
            updates["rules_version"] = F("rules_version") + 1
            GuardEvent.objects.create(account=locked, kind="rule", nm_id=p.product_id,
                message=("Возвращён общий предел" if limit is None else f"Индивидуальный предел {limit}%") + ".")
        if updates:
            GuardAccount.objects.filter(pk=locked.pk).update(**updates)
    messages.success(request, "Правило сохранено. " + ("Применение ожидает следующей проверки." if queue else "Цены Ozon не изменялись."))
    return _policy_redirect(request)


@login_required
def ozon_product_history(request, product_id):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if request.user.is_superuser or feature_disabled_for_active_plan(request.user.pk, "activity_history"):
        return JsonResponse({"error": "История недоступна."}, status=403)
    account = get_object_or_404(GuardAccount, user=request.user, marketplace="ozon",
                                pk=request.session.get(SESSION_KEY))
    product = get_object_or_404(OzonProduct, account=account, product_id=product_id)
    events = GuardEvent.objects.filter(account=account, nm_id=product_id)[:100]
    return JsonResponse({"title": product.title or product.offer_id or f"Товар Ozon {product_id}",
        "subtitle": f"Артикул {product.offer_id or '—'} · Ozon {product_id}",
        "reference": {"url": reverse("ozon_rebase", args=[product.product_id]),
                      "current": str(product.seller_price), "currency": product.currency,
                      "base": str(product.reference_price) if product.reference_price is not None else "",
                      "legacy": product.protected_floor is not None}
                     if _policy_access(account) and product.active and product.seller_price and product.seller_price > 0 else None,
        "events": [{"time": timezone.localtime(e.created_at).strftime("%d.%m.%Y %H:%M:%S"),
                    "kind": e.kind, "message": e.message} for e in events]})

@login_required
@require_POST
def ozon_rebase(request, product_id):
    account = _policy_account(request)
    if not _policy_access(account):
        raise Http404
    with transaction.atomic():
        locked = GuardAccount.objects.select_for_update().get(pk=account.pk)
        p = get_object_or_404(OzonProduct.objects.select_for_update(), account=locked,
                              product_id=product_id, active=True)
        try:
            seen = Decimal(request.POST.get("reference_price_seen", ""))
        except (InvalidOperation, ValueError):
            seen = None
        if (request.POST.get("confirm_reference") != "1" or not p.seller_price or p.seller_price <= 0
                or seen != p.seller_price or request.POST.get("reference_currency_seen") != p.currency):
            messages.error(request, "Цена изменилась. Откройте историю и подтвердите актуальную цену.")
            return _policy_redirect(request)
        p.reference_price, p.reference_currency = p.seller_price, p.currency
        fields = ["reference_price", "reference_currency", "guard_verified_until"]
        p.guard_verified_until = None
        if request.POST.get("clear_legacy") == "on":
            p.protected_floor = None
            fields.append("protected_floor")
        p.save(update_fields=fields)
        GuardAccount.objects.filter(pk=locked.pk).update(rules_version=F("rules_version") + 1)
        GuardEvent.objects.create(account=locked, kind="rule", nm_id=p.product_id,
            message=f"Подтверждена новая базовая цена: {p.reference_price} {p.reference_currency}.")
    messages.success(request, "Базовая цена сохранена. Цены Ozon не изменялись.")
    return _policy_redirect(request)


@login_required
@sensitive_post_parameters("api_key")
@require_POST
def connect_ozon(request):
    if request.user.is_superuser:
        return redirect("/admin/")
    failure_target = "settings" if request.POST.get("return_to") == "settings" else ("ozon_dashboard" if request.POST.get("store_id") else "/ozon/?connect=1")
    if not getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False):
        messages.error(request, "Подключение Ozon временно отключено.")
        return redirect(failure_target)
    form = OzonConnectForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Проверьте название, Client ID и API-ключ.")
        return redirect(failure_target)
    fields = form.cleaned_data
    account = None
    if fields["store_id"]:
        account = get_object_or_404(
            GuardAccount, pk=fields["store_id"], user=request.user, marketplace="ozon",
        )
    if not (account and account.token_ciphertext) and not can_add_store(request.user.pk):
        messages.error(request,"Достигнут лимит подключённых магазинов по тарифу.")
        return redirect(failure_target)
    # Probe is read-only. Never store an unverified key or alter a seller's data.
    try:
        client = OzonClient(fields["client_id"], fields["api_key"])
        # Before the first successful connect, no verified store row exists.
        client._api_scope = Scope(request.user.pk, account.pk if account else None)
        client.validate()
    except (OzonAPIError, ValueError) as error:
        # Never output provider raw responses or API keys to the browser.
        messages.error(request, "Ozon не подтвердил ключ. Проверьте Client ID и права чтения товаров.")
        return redirect(failure_target)
    try:
        write_capable = client.supports_guard() is True
    except (OzonAPIError, ValueError):
        messages.error(request, "Не удалось проверить разрешения ключа Ozon. Повторите проверку. Прежний ключ не изменён.")
        return redirect(failure_target)
    if not write_capable:
        messages.error(request, "Ключ не имеет всех прав для защиты. В Ozon Seller выберите Product и Actions без read-only. Ключ не сохранён.")
        return redirect(failure_target)
    ciphertext = seal_ozon_credentials(fields["client_id"], fields["api_key"])
    identity = ozon_identity(fields["client_id"])
    try:
        with transaction.atomic():
            lock_customer(request.user.pk)
            if account is None:
                check_connection(request.user.pk)
                account = GuardAccount.objects.create(
                    user=request.user, marketplace="ozon", name=fields["name"],
                    external_store_identity=identity,
                )
            account = GuardAccount.objects.select_for_update().get(
                pk=account.pk, user=request.user, marketplace="ozon",
            )
            check_connection(request.user.pk,account)
            if account.lock_until and account.lock_until > timezone.now():
                messages.error(request, "Проверка Ozon выполняется. Повторите замену ключа после её завершения.")
                return redirect(failure_target)
            if account.token_ciphertext:
                try:
                    previous_id, _ = open_ozon_credentials(account.token_ciphertext)
                    previous = account.external_store_identity or ozon_identity(previous_id)
                except (OzonAPIError, ValueError):
                    messages.error(request, "Не удалось подтвердить прежний Client ID. Обратитесь в поддержку.")
                    return redirect(failure_target)
                if previous != identity:
                    messages.error(request, "Для другого Client ID подключите отдельный магазин. Правила не переносятся.")
                    return redirect(failure_target)
            account.external_store_identity = identity
            account.name = fields["name"]
            account.token_ciphertext = ciphertext
            account.token_hint = "подключён"
            account.enabled = False  # Rotation never arms protection.
            account.ozon_write_capable = write_capable
            account.apply_all_requested = False
            account.apply_requested_ids = []
            account.basic_staged_changes = []
            account.check_requested = True
            account.lock_until = None
            account.initial_sync_completed_at = None
            account.last_error = ""
            account.next_check_at = timezone.now()
            account.rules_version += 1
            account.save()
    except TariffLimitReached as error:
        messages.error(request,str(error))
        return redirect(failure_target)
    except IntegrityError:
        messages.error(request, "Этот магазин уже подключён к NoSale. Используйте существующее подключение или обратитесь в поддержку.")
        return redirect(failure_target)
    if fields["store_id"] and request.POST.get("return_to") == "settings":
        request.session["settings_open_store_id"] = account.pk
    else:
        request.session[SESSION_KEY] = account.pk
    messages.success(request, "Ozon подключён. Первую загрузку товаров поставили в очередь. Цены не изменяются.")
    return redirect("settings" if fields["store_id"] and request.POST.get("return_to") == "settings" else "ozon_dashboard")


@login_required
@require_POST
def refresh_ozon(request):
    account = _selected_ozon(request)
    if account is None or not account.token_ciphertext:
        return redirect("ozon_dashboard")
    if account.initial_sync_completed_at is not None and not has_active_access(request.user.pk):
        messages.info(request, "Для регулярного мониторинга нужна активная подписка.")
    elif account.next_check_at > timezone.now() or (
        account.lock_until and account.lock_until > timezone.now()
    ):
        messages.info(request, "Обновление уже выполняется или ожидает разрешённого времени.")
    else:
        GuardAccount.objects.filter(
            pk=account.pk, marketplace="ozon", next_check_at__lte=timezone.now()
        ).update(check_requested=True, next_check_at=timezone.now())
        messages.success(request, "Обновление Ozon поставлено в очередь.")
    return redirect("ozon_dashboard")


@login_required
@require_POST
def set_ozon_floor(request, product_id):
    account = _selected_ozon(request)
    if account is None:
        return redirect("ozon_dashboard")
    item = get_object_or_404(OzonProduct, account=account, product_id=product_id)
    value = request.POST.get("protected_floor", "").strip()
    if not value:
        floor = None
    else:
        try:
            floor = Decimal(value)
        except Exception:
            floor = None
        if floor is None or not floor.is_finite() or not (Decimal("0") <= floor <= Decimal("999999999999")):
            messages.error(request, "Некорректная минимальная цена.")
            return redirect("ozon_dashboard")
    with transaction.atomic():
        locked = GuardAccount.objects.select_for_update().get(pk=account.pk, marketplace="ozon")
        item = get_object_or_404(OzonProduct.objects.select_for_update(), account=locked, product_id=product_id)
        item.protected_floor = floor
        item.save(update_fields=["protected_floor"])
        GuardAccount.objects.filter(pk=locked.pk).update(rules_version=F("rules_version") + 1)
    messages.success(request, "Порог сохранён локально. Цены на Ozon не изменялись.")
    return redirect("ozon_dashboard")
