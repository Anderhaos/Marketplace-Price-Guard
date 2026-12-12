import re
import json
from urllib.parse import urlencode
from datetime import timedelta
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.db import transaction
from django.core.paginator import Paginator
from django.db.models import Count, F, Q, Sum
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.utils import timezone
from django.db.models.functions import TruncDate
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.utils.encoding import force_bytes
from django.conf import settings

from billing.access import guard_is_permitted, has_smart_access, has_plan_capability, feature_disabled_for_active_plan
from .advisor import store_recommendations
from .assistant import basic_assistant_reply
from .ai_gateway import AIGatewayUnavailable
from .smart_assistant import smart_store_reply
from .ai_safety import contains_credential
from billing.trial import access_snapshot
from billing.models import OwnerAISettings, AccessGrant
from .integrations import connect_wb_token, ConnectError
from .token_settings import requested as token_json_requested, result as token_result, primary_state, additional_slots
from .crypto import decrypt_token, encrypt_token
from .forms import AccountSettingsForm, DefaultDiscountForm, ProductRuleForm, RegistrationForm, TokenForm, StoreCreateForm
from .models import AssistantMessage, GuardAccount, GuardEvent, Product, Upload, FinanceSnapshot, PromotionSnapshot, WBInventoryScan
from .stores import selected_store, owned_store, SESSION_KEY
from .grid_layout import _balanced_grid_spans
from push.models import NotificationPreference, PushMessage, PushSubscription
from push.service import SUPPORTED_TIMEZONES
from .monitor import check_account
from .wb import WBClient, WBApiError, WBBudgetDeferred, WBWriteUncertain, WBTokenExpired, get_token_permissions, get_token_type, get_token_expiry
from .wb_token_notices import expiry_for_account
from billing.wb_write_journal import has_hold, preserve_rate_pause
from billing.wb_rate_gate import signed_profile_ready
from billing.api_usage import scope_for
from billing.marketplace_limits import min_interval, seller_limits, TariffLimitReached, can_add_store, lock_customer, check_connection, remember_catalog_rejection


def health(request):
    return HttpResponse("ok", content_type="text/plain")


def favicon(request):
    response = FileResponse((settings.BASE_DIR / "portal" / "static" / "favicon.svg").open("rb"), content_type="image/svg+xml")
    response["Cache-Control"] = "public, max-age=86400"
    return response


def pwa_manifest(request):
    response = FileResponse(
        (settings.BASE_DIR / "portal" / "static" / "manifest.webmanifest").open("rb"),
        content_type="application/manifest+json",
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response


def pwa_service_worker(request):
    response = FileResponse(
        (settings.BASE_DIR / "portal" / "static" / "sw.js").open("rb"),
        content_type="application/javascript",
    )
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    return response


def register(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = RegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            user = form.save()
            from .legal_acceptance import record_signup_acceptances
            record_signup_acceptances(user, form)
            if settings.REQUIRE_EMAIL_VERIFICATION:
                uid = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)
                link = request.build_absolute_uri(f"/verify/{uid}/{token}/")
                send_mail("Подтвердите регистрацию MP No Sale", f"Перейдите по ссылке для активации аккаунта:\n{link}", settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)
            else:
                user.is_active = True
                user.save(update_fields=["is_active"])
        if settings.REQUIRE_EMAIL_VERIFICATION:
            return render(request, "guard/message.html", {"notice": "Проверьте почту и подтвердите регистрацию."})
        messages.success(request, "Аккаунт создан. Войдите, чтобы подключить Wildberries.")
        return redirect("login")
    return render(request, "guard/register.html", {"form": form, "email_verification_required": settings.REQUIRE_EMAIL_VERIFICATION})


def password_reset_unavailable(request):
    return render(request, "guard/message.html", {"notice": "Восстановление пароля через email временно недоступно. Обратитесь к администратору портала."}, status=503)


def verify(request, uidb64, token):
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)))
    except (ValueError, TypeError, OverflowError, User.DoesNotExist):
        user = None
    if user and default_token_generator.check_token(user, token):
        user.is_active = True
        user.save(update_fields=["is_active"])
        messages.success(request, "Аккаунт подтверждён. Теперь войдите.")
        return redirect("login")
    return render(request, "guard/message.html", {"notice": "Ссылка подтверждения недействительна."}, status=400)


def _account(request):
    return selected_store(request)


def _account_token_type(account):
    if not account.token_ciphertext:
        return None
    try:
        return get_token_type(decrypt_token(account.token_ciphertext))
    except (ValueError, TypeError):
        return None


def _account_can_write(account):
    if account.wb_reconnecting or not account.token_ciphertext:
        return False
    try:
        token=decrypt_token(account.token_ciphertext)
        expiry=get_token_expiry(token)
        if expiry is not None and expiry<=timezone.now():
            return False
        info = get_token_permissions(token)
    except (ValueError, TypeError):
        # Historical legacy portal tests and pre-SaaS deployments may store
        # opaque credentials; do not change their old non-PIN behavior.
        return not settings.SAAS_PIN_AUTH_ENABLED
    if info is None:
        return not settings.SAAS_PIN_AUTH_ENABLED
    return info["access"] == "Чтение и запись"


def _scheduled_wb_due(account, now, *, interactive=False):
    """Periodic reads obey tariff cadence; explicit targeted edits use the
    verified fast profile only. Existing provider pauses/queued work win."""
    due = now
    base = _account_token_type(account) == "base"
    fast = False
    if base and getattr(account,"user_id",None) and settings.SAAS_WB_SHARED_PRICE_GATE_READY and settings.SAAS_WB_SIGNED_PRICE_PROFILE_READY:
        try:
            fast = signed_profile_ready(decrypt_token(account.token_ciphertext),scope_for(account))
        except (ValueError,TypeError):
            pass
    interactive_fast = interactive and fast
    if (account.last_error or account.basic_staged_changes) and account.next_check_at > due:
        # Preserve a scheduled upload even if token inspection is temporarily
        # unavailable; neither Save nor Apply may pull a staged WB write earlier.
        due = account.next_check_at
    tariff_min = min_interval(account,"min_price_minutes",0) if getattr(account,"user_id",None) else 0
    if tariff_min and account.last_check_at and not interactive_fast:
        if not account.basic_staged_changes and not Upload.objects.filter(account=account,status="pending").exists():
            due = max(due, account.last_check_at + timedelta(minutes=tariff_min))
    if base:
        if account.last_check_at and not fast:
            due = max(due,account.last_check_at+timedelta(minutes=16))
        if (not interactive_fast or account.last_error or account.basic_staged_changes or
                Upload.objects.filter(account=account,status="pending").exists()):
            # Never accelerate legacy/paused work or pending acknowledgments.
            due = max(due,account.next_check_at)
        # Otherwise the verified shared gate (including durable 429/pending
        # response fences) is authoritative before every targeted request.
    return due


def _scheduled_wb_edit_due(account,now):
    return _scheduled_wb_due(account,now,interactive=True)


def _check_now(account):
    """Never talk to WB without an active grant and explicit network approval."""
    account.refresh_from_db()
    if not guard_is_permitted(account):
        return "no_access"
    if not _account_can_write(account):
        return "read_only_token"
    # Basic tokens allow writes, but have much stricter WB API limits.
    # Queue corrections for the existing worker instead of issuing a burst
    # of price requests synchronously from the user's browser.
    from .manual_price_edits import active_edit
    if _account_token_type(account) == "base" or active_edit(account):
        now = timezone.now()
        GuardAccount.objects.filter(pk=account.pk).update(
            check_requested=True, next_check_at=_scheduled_wb_due(account, now),
        )
        return "queued_basic"
    now = timezone.now()
    if _scheduled_wb_due(account,now)>now:
        GuardAccount.objects.filter(pk=account.pk).update(check_requested=True,
            next_check_at=_scheduled_wb_due(account,now))
        return "queued_tariff"
    claimed = GuardAccount.objects.filter(pk=account.pk).filter(
        Q(lock_until__isnull=True) | Q(lock_until__lte=now),
    ).update(lock_until=now + timedelta(minutes=15), check_requested=True)
    if not claimed:
        return None
    account.refresh_from_db()
    rules_version = account.rules_version
    lease_until = now + timedelta(minutes=15)
    try:
        outcome = check_account(account)
    except (WBBudgetDeferred,TariffLimitReached,WBWriteUncertain) as error:
        with transaction.atomic():
            fresh = GuardAccount.objects.select_for_update().filter(
                pk=account.pk,lock_until=lease_until,rules_version=rules_version).first()
            if fresh:
                remember_catalog_rejection(fresh,error)
                stamp = timezone.now()
                fresh.last_error = preserve_rate_pause(fresh, str(error), stamp)
                fresh.next_check_at = max(fresh.next_check_at, stamp+timedelta(hours=1))
                fresh.lock_until = None
                fresh.check_requested = True
                fresh.save(update_fields=["lock_until","check_requested","last_error","next_check_at"])
        return False
    except Exception as error:
        delay = timedelta(minutes=account.interval_minutes)
        if isinstance(error,WBTokenExpired):
            delay=max(delay,timedelta(hours=24))
            message=str(error)
        elif isinstance(error, WBApiError) and error.status == 429:
            if error.retry_after:
                delay = max(delay, timedelta(seconds=error.retry_after + 5))
            message = "Wildberries ограничил частоту запросов (HTTP 429). Повтор после разрешённой паузы."
        else:
            message = f"Не удалось обновить данные WB: {type(error).__name__}."
        with transaction.atomic():
            fresh = GuardAccount.objects.select_for_update().filter(
                pk=account.pk,lock_until=lease_until,rules_version=rules_version).first()
            if fresh:
                stamp = timezone.now()
                fresh.last_error = preserve_rate_pause(fresh,message,stamp)
                fresh.next_check_at = max(fresh.next_check_at,stamp+delay)
                fresh.lock_until = None
                fresh.check_requested = True
                fresh.save(update_fields=["lock_until","check_requested","last_error","next_check_at"])
        return False
    updates = dict(lock_until=None, last_check_at=now, last_error="",
                   next_check_at=now + timedelta(minutes=min_interval(account,"min_price_minutes",account.interval_minutes)))
    if outcome is False:
        updates.pop("last_check_at",None)
    if outcome in (False,"prices_observed_pending"):
        updates.pop("last_error",None)
    if outcome in ("waiting_upload","write_recovered","manual_edit_pending","manual_edit_done"):
        updates.pop("last_check_at", None)
        if outcome == "write_recovered":
            updates["last_error"] = "Восстановлена загрузка WB; требуется проверка статуса."
        elif outcome == "waiting_upload":
            updates["last_error"] = "Ожидается подтверждение WB."
    if outcome in ("waiting_upload", "remaining", "write_recovered","manual_edit_pending","manual_edit_done"):
        updates["check_requested"] = True
    elif outcome not in (False,"prices_observed_pending"):
        updates.update(check_requested=False, apply_all_requested=False, apply_requested_ids=[])
    updated = GuardAccount.objects.filter(
        pk=account.pk, lock_until=lease_until, rules_version=rules_version,
    ).update(**updates)
    if not updated:
        GuardAccount.objects.filter(pk=account.pk, lock_until=lease_until).update(
            lock_until=None, next_check_at=timezone.now()
        )
    if not updated or outcome is False:
        return False
    if outcome in ("prices_observed","prices_observed_pending"):
        return outcome
    return "waiting_upload" if outcome == "write_recovered" else outcome if outcome in ("waiting_upload", "remaining") else True


_DASHBOARD_FILTERS = frozenset({
    "all", "attention", "over_limit", "corrected", "no_discount", "custom_limit", "pending", "quarantine", "stale",
})
_DASHBOARD_SORTS = frozenset({"default", "discount", "discount_asc", "price", "price_desc", "name", "name_desc", "floor", "floor_desc", "status", "status_desc"})


def _dashboard_filter_name(request):
    value = request.POST.get("dashboard_filter") or request.GET.get("filter", "all")
    return value if value in _DASHBOARD_FILTERS else "all"


def _dashboard_sort_name(request):
    value = request.POST.get("dashboard_sort") or request.GET.get("sort", "default")
    return value if value in _DASHBOARD_SORTS else "default"


def _inventory_query(request):
    return (request.POST.get("dashboard_query") or request.GET.get("q", "")).strip()[:80]


def _dashboard_redirect(request):
    if request.POST.get("return_to") == "settings" and request.POST.get("action") in ("toggle_autocontrol", "apply_all", "save_limit"):
        return redirect(reverse("settings") + "?section=settings")
    params = {}
    if query := _inventory_query(request):
        params["q"] = query
    filter_name = _dashboard_filter_name(request)
    sort_name = _dashboard_sort_name(request)
    if filter_name != "all":
        params["filter"] = filter_name
    if sort_name != "default":
        params["sort"] = sort_name
    # Preserve the campaign cohort when an individual rule is saved.
    promo = request.POST.get("promotion_id", "")
    scope = request.POST.get("promotion_scope", "")
    if promo.isascii() and promo.isdecimal() and len(promo) <= 18 and scope in ("candidates", "participants"):
        params.update(promotion=promo, scope=scope)
    base = reverse("dashboard")
    return redirect(base + ("?" + urlencode(params) if params else ""))


def _promotion_inventory_selection(account, request):
    """Only items in the selected seller's saved WB snapshot. No network reads."""
    promo, scope = request.GET.get("promotion"), request.GET.get("scope")
    if promo is None and scope is None:
        return None
    if (not promo or not promo.isascii() or not promo.isdecimal()
            or len(promo) > 18 or scope not in ("candidates", "participants")
            or account.marketplace != "wb"
            or not has_plan_capability(request.user.pk, "promotion_audit")):
        raise Http404("Акция недоступна")
    snapshot = PromotionSnapshot.objects.filter(account=account).first()
    rows = snapshot.promotions if snapshot and isinstance(snapshot.promotions, list) else []
    item = next((row for row in rows if isinstance(row, dict)
                 and str(row.get("id")) == str(int(promo))), None)
    if not item or (scope == "candidates" and item.get("type") != "regular"):
        raise Http404("Список товаров не подтверждён")
    evidence = item.get("candidates" if scope == "candidates" else "participation")
    matched = evidence.get("matched") if isinstance(evidence, dict) else None
    if not isinstance(matched, list):
        raise Http404("WB не предоставил артикулы")
    goods = {}
    for entry in matched[:20000]:
        if not isinstance(entry, dict):
            continue
        nm_id = entry.get("nm_id")
        if isinstance(nm_id, int) and not isinstance(nm_id, bool) and 0 < nm_id < 2**63:
            goods[nm_id] = entry
    if not goods:
        raise Http404("Нет сопоставленных товаров")
    return {
        "id": str(int(promo)), "scope": scope,
        "name": str(item.get("name") or "Акция WB")[:160],
        "goods": goods, "source_count": len(goods),
        "starts_at":item.get("starts_at"),"ends_at":item.get("ends_at"),
        "candidates_checked_at":item.get("candidates_checked_at"),
    }


def _corrected_nm_ids(account):
    ids = set()
    for upload in Upload.objects.filter(account=account, status="success").exclude(manual_price_edit=True):
        for nm_id in upload.product_ids or []:
            try:
                ids.add(int(nm_id))
            except (TypeError, ValueError):
                continue
    return ids


def _filter_active_products(active_products, filter_name, corrected_ids, pending_ids=None):
    pending_ids = pending_ids if pending_ids is not None else set()
    if filter_name == "attention":
        return [p for p in active_products if getattr(p, "quarantine_evidence", None)
                or p.nm_id in pending_ids or getattr(p, "price_freshness", None) in ("stale", "unknown")
                or getattr(p, "floor_state", None) == "unknown"
                or p.current_discount > p.effective_discount or p.floor_breached]
    if filter_name == "over_limit":
        return [p for p in active_products if p.current_discount > p.effective_discount or p.floor_breached]
    if filter_name == "corrected":
        return [p for p in active_products if p.nm_id in corrected_ids]
    if filter_name == "no_discount":
        return [p for p in active_products if p.allowed_discount_override == 0]
    if filter_name == "custom_limit":
        return [p for p in active_products
                if (p.allowed_discount_override is not None and p.allowed_discount_override > 0)
                or p.price_floor_rub is not None]
    if filter_name == "pending":
        return [p for p in active_products if p.nm_id in pending_ids]
    if filter_name == "quarantine":
        return [p for p in active_products if getattr(p,"quarantine_evidence",None)]
    if filter_name == "stale":
        return [p for p in active_products if getattr(p,"price_freshness",None) in ("stale","unknown")]
    return active_products


def _sort_dashboard_products(products, sort_name):
    """Sort the complete filtered catalogue, not a single rendered page."""
    if sort_name == "default":
        return products
    def key(product):
        if sort_name.startswith("discount"):
            return product.current_discount
        if sort_name.startswith("price"):
            return product.discounted_price if product.discounted_price is not None else product.price
        if sort_name.startswith("name"):
            return (product.title or product.vendor_code or str(product.nm_id)).casefold()
        if sort_name.startswith("floor"):
            return getattr(product, "price_floor_rub", getattr(product, "effective_floor", None))
        if sort_name.startswith("status"):
            return getattr(product, "v10_status_rank", None)
        return None
    reverse = sort_name in ("discount", "price_desc", "name_desc", "floor_desc", "status_desc")
    values = [(key(p), p) for p in sorted(products, key=lambda p:p.nm_id)]
    known = [(value,p) for value,p in values if value is not None]
    unknown = [p for value,p in values if value is None]
    return [p for _,p in sorted(known, key=lambda pair:pair[0], reverse=reverse)] + unknown


@login_required
def stores(request):
    """Manage WB store slots. Ozon stays disabled until adapter and auth exist."""
    if request.method == "POST":
        form = StoreCreateForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    lock_customer(request.user.pk)
                    check_connection(request.user.pk)
                    account = GuardAccount.objects.create(
                        user=request.user, marketplace="wb", name=form.cleaned_data["name"], interval_minutes=60
                    )
            except TariffLimitReached as error:
                messages.error(request, str(error))
                return redirect("settings" if request.POST.get("return_to") == "settings" else "stores")
            request.session[SESSION_KEY] = account.pk
            messages.success(request, "Добавлен отдельный кабинет WB. Для загрузки товаров потребуется его собственный API-токен.")
            return redirect("settings" if request.POST.get("return_to") == "settings" else "stores")
    else:
        form = StoreCreateForm()
    return render(request, "guard/stores.html", {
        "form": form,
        "stores": GuardAccount.objects.filter(user=request.user).order_by("id"),
        "selected_store_id": selected_store(request).id,
        "can_add_store": can_add_store(request.user.pk),
    })


@login_required
def select_store(request, store_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    store = get_object_or_404(GuardAccount, user=request.user, pk=store_id)
    request.session[SESSION_KEY] = store.pk
    messages.success(request, f"Выбран магазин: {store.name}")
    if request.POST.get("return_to") == "settings":
        return redirect("settings")
    return redirect("ozon_dashboard" if store.marketplace == "ozon" else "dashboard")


@login_required
def onboarding_connect(request):
    """Allow token replacement only while the initial inventory is pending."""
    if request.user.is_active and request.user.is_superuser:
        return redirect("/admin/")
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    account = _account(request)
    if account.initial_sync_completed_at is not None or account.wb_reconnecting:
        return redirect("settings")
    return render(request, "guard/onboarding_start.html", {
        "onboarding_required": True,
        "trial_status": access_snapshot(request.user.pk),
        "wb_connect_available": bool(settings.SAAS_WB_NETWORK_ENABLED and settings.SAAS_WB_TOKEN_VALIDATION_ENABLED),
    })


@login_required
def connect_wb(request):
    """First-run popup and settings share the same secure token verifier."""
    if request.method != "POST":
        return redirect("dashboard")
    account = _account(request)
    if request.user.is_superuser or account.marketplace != "wb":
        raise Http404
    form = TokenForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Введите API-токен Wildberries.")
        return redirect("dashboard")
    try:
        permissions, grant, started = connect_wb_token(account, form.cleaned_data["token"])
    except ConnectError as error:
        messages.error(request, str(error))
        return redirect("dashboard")
    trial = access_snapshot(request.user.pk)
    if trial["trial_expired"]:
        messages.info(request, "Токен сохранён, но пробный период уже завершён. Для мониторинга нужен активный доступ.")
    elif not trial["trial_started"] and not trial["active"]:
        messages.success(request, "API проверен. Загружаем товары; 3 бесплатных дня начнутся после вашей настройки и включения защиты.")
    else:
        messages.success(request, "Токен проверен и сохранён. Повторное подключение не продлевает пробный период.")
    if permissions["token_type"] == "base":
        messages.info(request, "Базовый токен с правом записи подключён. Из-за лимитов WB проверка и исправление скидок будут выполняться реже. Для частой защиты нужен сервисный токен.")
    return redirect("dashboard")


@login_required
def dashboard(request):
    if request.user.is_active and request.user.is_superuser:
        # A platform owner must never enter the seller WB onboarding.
        return redirect("/admin/")
    account = _account(request)
    if request.method == "POST" and request.POST.get("return_to") == "settings":
        if request.POST.get("store_id") != str(account.pk):
            messages.error(request, "Выбранный магазин изменился. Откройте настройки заново.")
            return redirect(reverse("settings") + "?section=settings")
    if account.marketplace == "ozon":
        return redirect("ozon_dashboard")
    if settings.SAAS_PIN_AUTH_ENABLED:
        if not account.token_ciphertext:
            if request.method != "GET":
                return HttpResponseNotAllowed(["GET"])
            return render(request, "guard/onboarding_start.html", {
                "onboarding_required": True,
                "trial_status": access_snapshot(request.user.pk),
                "wb_connect_available": bool(settings.SAAS_WB_NETWORK_ENABLED and settings.SAAS_WB_TOKEN_VALIDATION_ENABLED),
            })
        if account.initial_sync_completed_at is None and not account.wb_reconnecting:
            if request.method == "POST":
                if request.POST.get("action") != "retry_initial_sync":
                    return HttpResponseNotAllowed(["GET"])
                if not settings.SAAS_WB_NETWORK_ENABLED:
                    messages.error(request, "В тестовой среде запросы WB отключены. Реальная синхронизация недоступна.")
                elif account.lock_until and account.lock_until > timezone.now():
                    messages.info(request, "Синхронизация уже выполняется.")
                elif account.next_check_at > timezone.now():
                    # HTTP 429 must never be bypassed just because an error was
                    # recorded. The WB token limit applies to the seller,
                    # including manual retries and concurrent sessions.
                    messages.info(request, "WB ограничил частоту запросов. Повторная загрузка уже запланирована.")
                else:
                    now = timezone.now()
                    # Atomic guard against two browser tabs racing to requeue.
                    queued = GuardAccount.objects.filter(
                        pk=account.pk, user_id=request.user.pk,
                        next_check_at__lte=now,
                    ).filter(
                        Q(lock_until__isnull=True) | Q(lock_until__lte=now)
                    ).update(
                        check_requested=True, last_error="",
                        next_check_at=now, lock_until=None,
                    )
                    messages.info(
                        request,
                        "Загрузка поставлена в очередь." if queued
                        else "Загрузка уже выполняется или ожидает разрешённого времени.",
                    )
                return redirect("dashboard")
            return render(request, "guard/onboarding_sync.html", {
                "account": account, "onboarding_required": True,
                "trial_status": access_snapshot(request.user.pk),
                "wb_sync_available": settings.SAAS_WB_NETWORK_ENABLED,
                "catalog_limit_blocked": bool(account.catalog_required_products is not None and (seller_limits(request.user.pk) or {}).get("over_products")),
                "retry_waiting": bool(
                    account.last_error and account.next_check_at > timezone.now()
                ),
                "rate_limited": (
                    "429" in account.last_error
                    and account.next_check_at > timezone.now()
                ),
                "wb_scan_progress": (WBInventoryScan.objects.filter(account=account,
                    rules_version=account.rules_version).values("next_offset", "complete").first()
                    if settings.SAAS_WB_SHARED_PRICE_GATE_READY else None),
            })
    # First-run settings are local-only. A successful import alone no longer
    # grants trial access: the seller must explicitly configure and start Guard.
    if (settings.SAAS_PIN_AUTH_ENABLED and settings.SAAS_ACCESS_ENFORCED
            and not AccessGrant.objects.filter(user_id=request.user.pk).exists()):
        from .onboarding_setup import render_or_process_setup
        return render_or_process_setup(request, account, _account_can_write(account),
                                       _scheduled_wb_due)
    token_readonly = not _account_can_write(account)
    # GET never performs network I/O: the dedicated worker refreshes WB data.
    if request.method == "POST":
        if account.wb_reconnecting:
            messages.info(request,"Новый токен проверяется. Изменения доступны после обновления каталога.")
            return redirect("settings")
        action = request.POST.get("action", "apply_all")
        if settings.SAAS_WB_READ_ONLY and action in ("toggle_autocontrol", "apply_all"):
            messages.error(request, "В тестовом режиме изменения цен и скидок Wildberries отключены.")
            return _dashboard_redirect(request)
        if action in ("save_wb_frequency","save_wb_priority"):
            return HttpResponseNotAllowed(["GET"])
        if action == "save_limit":
            # Local policy editing never queues WB writes.
            if settings.SAAS_PIN_AUTH_ENABLED and not guard_is_permitted(account):
                messages.error(request, "Для изменения правил требуется действующий доступ.")
                return _dashboard_redirect(request)
            form = DefaultDiscountForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Введите скидку от 0 до 99%.")
                return _dashboard_redirect(request)
            discount = form.cleaned_data["default_allowed_discount"]
            if discount == 0 and request.POST.get("confirm_zero_discount") != "1":
                messages.error(request, "Подтвердите нулевой предел скидки.")
                return _dashboard_redirect(request)
            # Re-saving the same value must not invalidate already staged
            # WB corrections; only a real policy change increments its version.
            with transaction.atomic():
                locked = GuardAccount.objects.select_for_update().get(
                    pk=account.pk, user_id=request.user.pk,
                )
                if locked.default_allowed_discount != discount:
                    GuardAccount.objects.filter(pk=locked.pk).update(
                        default_allowed_discount=discount,
                        rules_version=F("rules_version") + 1,
                    )
            messages.success(request, f"Предел {discount}% сохранён только в NoSale. Wildberries не изменялся.")
            return _dashboard_redirect(request)
        if action == "toggle_autocontrol":
            if not guard_is_permitted(account):
                messages.error(request, "Для запуска защиты нужна активная подписка и подключённый сервис.")
            elif not account.token_ciphertext:
                messages.error(request, "Сначала подключите токен Wildberries.")
            elif request.POST.get("enabled") == "on" and token_readonly:
                messages.error(request, "Для автоисправления скидок нужен токен с подходящими лимитами WB. Проверьте варианты подключения в настройках.")
            elif (request.POST.get("enabled") == "on" and account.default_allowed_discount == 0
                  and request.POST.get("confirm_zero_discount") != "1"):
                messages.error(request, "Подтвердите отключение всех скидок перед включением защиты.")
            else:
                enabled = request.POST.get("enabled") == "on"
                # A toggle must not bypass a seller-wide API cooldown.
                now = timezone.now()
                updated=GuardAccount.objects.filter(pk=account.pk,wb_reconnecting=False).update(
                    enabled=enabled, next_check_at=_scheduled_wb_due(account, now),
                )
                if not updated:
                    messages.info(request,"Сначала завершите повторную синхронизацию.")
                else:
                    messages.success(request, "Автоисправление включено." if enabled else "Автоисправление выключено.")
            return _dashboard_redirect(request)
        if action == "apply_all":
            if token_readonly:
                messages.error(request, "Для изменения скидок требуется токен с уровнем «Чтение и запись».")
                return _dashboard_redirect(request)
            form = DefaultDiscountForm(request.POST)
            if form.is_valid():
                discount = form.cleaned_data["default_allowed_discount"]
                if discount == 0 and request.POST.get("confirm_zero_discount") != "1":
                    messages.error(request, "Для ограничения скидок до 0% требуется подтверждение.")
                    return _dashboard_redirect(request)
                if settings.SAAS_PIN_AUTH_ENABLED and not guard_is_permitted(account):
                    messages.error(request, "Для применения правил требуется действующий пробный или оплаченный доступ.")
                    return _dashboard_redirect(request)
                if not account.token_ciphertext:
                    messages.error(request, "Сначала подключите токен Wildberries.")
                    return redirect("settings")
                with transaction.atomic():
                    locked = GuardAccount.objects.select_for_update().get(
                        pk=account.pk, user_id=request.user.pk,
                    )
                    if locked.wb_reconnecting:
                        messages.info(request,"Сначала завершите повторную синхронизацию.")
                        return redirect("settings")
                    updates = {
                        "default_allowed_discount": discount,
                        "apply_all_requested": True,
                        "next_check_at": _scheduled_wb_due(locked, timezone.now()),
                    }
                    if locked.default_allowed_discount != discount:
                        updates["rules_version"] = F("rules_version") + 1
                    GuardAccount.objects.filter(pk=locked.pk).update(**updates)
                result = _check_now(account)
                if result is True:
                    messages.success(request, f"Максимум {discount}% сохранён. Превышения отправлены в Wildberries.")
                elif result == "prices_observed":
                    messages.success(request, f"Максимум {discount}% сохранён. Цены WB проверены; новые исправления не отправлялись.")
                elif result == "prices_observed_pending":
                    messages.info(request, f"Максимум {discount}% сохранён. Для отправки изменений требуется повторная проверка.")
                elif result is False:
                    messages.error(request, f"Максимум {discount}% сохранён. WB пока не ответил; превышения будут проверены в следующий интервал.")
                elif result == "queued_basic":
                    messages.info(request, f"Максимум {discount}% сохранён. Изменения поставлены в очередь с учётом лимитов базового токена WB.")
                elif result == "read_only_token":
                    messages.error(request, "Для изменения скидок необходим токен с уровнем «Чтение и запись».")
                else:
                    messages.success(request, f"Максимальная скидка {discount}% сохранена; текущая проверка отправит её в Wildberries.")
            else:
                messages.error(request, "Введите скидку от 0 до 99%.")
            return _dashboard_redirect(request)
        return HttpResponseNotAllowed(["GET", "POST"])
    active_products = list(Product.objects.filter(account=account, active=True).select_related("account"))
    from .price_freshness import annotate_prices
    from .wb_priority import seller_context
    priority_context=seller_context(account,active_products) if guard_is_permitted(account) else None
    price_freshness=annotate_prices(account,active_products,priority_intervals=(priority_context or {}).get("effective"))
    # Store-wide loss of freshness is a store incident, not 41 individual
    # product failures. Keep the factual counts and stale filter intact.
    catalog_stale = bool(active_products and price_freshness["stale"] == len(active_products))
    from .price_freshness import periodic_minutes
    cadence_type, cadence_fast = None, False
    try:
        cadence_token = decrypt_token(account.token_ciphertext)
        cadence_type = get_token_type(cadence_token)
        cadence_fast = signed_profile_ready(cadence_token, scope_for(account))
    except (ValueError, TypeError):
        pass
    cadence_minutes = periodic_minutes(account, token_type=cadence_type, signed_fast=cadence_fast)
    data_checked_at = max((product.checked_at for product in active_products if product.checked_at), default=None)
    oldest_price_at = min((product.checked_at for product in active_products if product.checked_at), default=None)
    scan_progress = None
    if settings.SAAS_WB_SHARED_PRICE_GATE_READY:
        scan_progress = WBInventoryScan.objects.filter(account=account, complete=False,
            rules_version=account.rules_version).values("next_offset", "started_at").first()
    corrected_ids = _corrected_nm_ids(account)
    pending_product_ids = {int(value) for value in account.apply_requested_ids}
    for upload in Upload.objects.filter(account=account, status="pending"):
        pending_product_ids.update(int(value) for value in upload.product_ids)
    # Basic token: WB accepts the queued reduction in a later API window.
    pending_product_ids.update(
        int(pair[0]) for pair in (account.basic_staged_changes or [])
        if isinstance(pair, list) and len(pair) == 2
    )

    from .manual_price_edits import active_edit, can_edit
    from .models import WBManualPriceEdit
    manual_open = active_edit(account)
    manual_latest = manual_open or WBManualPriceEdit.objects.filter(account=account).order_by("-created_at").first()
    manual_pending_ids = {row["nmID"] for row in manual_open.rows} if manual_open else set()
    pending_product_ids.update(manual_pending_ids)
    manual_allowed = can_edit(account) and not manual_open and not has_hold(scope_for(account))
    conflict_items = []
    if manual_open and manual_open.state=="conflict" and manual_open.conflicts:
        names={p.nm_id:(p.title or p.vendor_code or str(p.nm_id)) for p in active_products}
        conflict_items=[dict(item,title=names.get(item["nm_id"],str(item["nm_id"])))
                        for item in manual_open.conflicts["items"]]
    from .wb_quarantine import visible_snapshot
    from billing.access import has_active_access
    quarantine=visible_snapshot(account) if has_active_access(request.user.pk) else None
    quarantine_by_id={row["nm_id"]:row for row in quarantine.rows} if quarantine and quarantine.fetched_at else {}
    for product in active_products:
        product.quarantine_evidence=quarantine_by_id.get(product.nm_id)
    quarantine_unmatched=len(set(quarantine_by_id)-{p.nm_id for p in active_products})
    filter_name = _dashboard_filter_name(request)
    sort_name = _dashboard_sort_name(request)
    filter_counts = {
        key: len(_filter_active_products(active_products, key, corrected_ids, pending_product_ids))
        for key in _DASHBOARD_FILTERS
    }
    fresh_violations = sum(p.price_freshness == "fresh" and
                           (p.current_discount > p.effective_discount or p.floor_breached)
                           for p in active_products)
    promotion_selection = _promotion_inventory_selection(account, request)
    promotion_enroll=False
    if promotion_selection and promotion_selection["scope"]=="candidates" and manual_allowed:
        from .wb_promotion_edits import profile_available
        from .promotion_sync import _stamp
        start,end=_stamp(promotion_selection["starts_at"]),_stamp(promotion_selection["ends_at"])
        checked=_stamp(promotion_selection["candidates_checked_at"])
        now=timezone.now()
        promotion_enroll=bool(start and end and start<=now<end and checked and now-checked<timedelta(days=1)
                              and profile_available(account))
    if promotion_selection:
        filtered_products = [product for product in active_products
                             if product.nm_id in promotion_selection["goods"]]
        from .promotion_sync import policy_assessment
        for product in filtered_products:
            product.promo_evidence = promotion_selection["goods"][product.nm_id]
            product.promo_policy=policy_assessment(product,product.promo_evidence)
        promotion_selection["missing_count"] = promotion_selection["source_count"] - len(filtered_products)
    else:
        filtered_products = _filter_active_products(
            active_products, filter_name, corrected_ids, pending_product_ids,
        )
    inventory_query = _inventory_query(request)
    if inventory_query:
        needle = inventory_query.casefold()
        filtered_products = [p for p in filtered_products if
                             any(needle in str(value or "").casefold()
                                 for value in (p.title, p.vendor_code, p.nm_id))]
    for product in filtered_products:
        product.v10_status_rank = (
            0 if product.quarantine_evidence else
            1 if product.nm_id in pending_product_ids else
            2 if product.price_freshness != "fresh" or product.floor_state == "unknown" else
            3 if product.current_discount > product.effective_discount or product.floor_breached else 4
        )
    catalog_page=Paginator(_sort_dashboard_products(filtered_products,sort_name),500).get_page(request.GET.get("page"))
    products=catalog_page.object_list
    page_params=request.GET.copy()
    page_params.pop("page",None)
    expiry=expiry_for_account(account)
    now=timezone.now()
    price_stale=bool(price_freshness["attention"] or (account.enabled and not active_products))
    corrected_count = Upload.objects.filter(account=account, status="success").aggregate(total=Sum("corrected_count"))["total"] or 0
    over_limit_count = filter_counts["over_limit"]
    filter_labels = {
        "all": "Все активные товары",
        "attention": "Нарушения, карантин, очередь и непроверенные цены",
        "over_limit": "Выше установленного предела",
        "corrected": "Товары с подтверждёнными исправлениями WB",
        "no_discount": "Товары с запретом скидок (0%)",
        "custom_limit": "Товары с индивидуальным пределом",
        "pending": "Правила в очереди или ожидающие ответа WB",
        "quarantine": "Последний подтверждённый список карантина WB",
        "stale": "Цены старше целевого интервала или без подтверждённых данных",
    }
    filter_chips = [
        {"key": key, "label": label, "count": filter_counts[key]}
        for key, label in (
            ("all", "Все"), ("attention", "Внимание"),
            ("corrected", "Исправлено"), ("no_discount", "Без скидки"),
            ("custom_limit", "Лимит"), ("pending", "В очереди"), ("quarantine","Карантин"), ("stale","Нужна проверка"),
        )
        if key in ("all", "attention") or filter_counts[key] or filter_name == key
    ]
    if filter_name == "over_limit":
        filter_chips.append({"key":"over_limit","label":"Выше лимита","count":filter_counts["over_limit"]})
    from .market_price import enabled as market_price_enabled, attach_assessments
    market_visible = market_price_enabled(request.user)
    if market_visible:
        products = attach_assessments(products)
    from .seller_ux import protection_state
    from billing.models import OwnerOperationsSettings, OwnerAPIBudgetPolicy
    operation_policy = OwnerOperationsSettings.runtime()
    write_hold = has_hold(scope_for(account))
    guard_state = protection_state(
        enabled=account.enabled, read_only=settings.SAAS_WB_READ_ONLY,
        token_readonly=token_readonly, reconnecting=account.wb_reconnecting,
        expired=bool(expiry and expiry<=now), permitted=guard_is_permitted(account),
        checks_enabled=bool(settings.SAAS_WB_NETWORK_ENABLED and operation_policy and operation_policy.guard_checks_enabled),
        emergency_stop=OwnerAPIBudgetPolicy.objects.filter(pk=1,emergency_stop=True).exists(),
        write_hold=write_hold, error=bool(account.last_error), stale=price_stale,
    )
    return render(request, "guard/dashboard.html", {
        "wb_guard_state": guard_state, "inventory_query": inventory_query,
        "fresh_violations": fresh_violations,
        "market_price_enabled": market_visible,
        "account": account, "products": products, "count": len(active_products),
        "has_other_stores": GuardAccount.objects.filter(user=request.user).exclude(pk=account.pk).exists(),
        "data_checked_at": data_checked_at, "token_readonly": token_readonly,
        "wb_oldest_price_at": oldest_price_at, "wb_scan_progress": scan_progress,
        "wb_price_stale":price_stale, "wb_price_freshness":price_freshness,
        "wb_catalog_stale":catalog_stale, "wb_cadence_minutes":cadence_minutes,
        "wb_priority":priority_context,
        "wb_expiry":expiry,"wb_token_expired":bool(expiry and expiry<=now),
        "wb_token_soon":bool(expiry and now<expiry<=now+timedelta(days=7)),
        "wb_catalog_page":catalog_page,"wb_page_params":page_params.urlencode(),
        "wb_write_hold": write_hold,
        "wb_quarantine":quarantine,"wb_quarantine_unmatched":quarantine_unmatched,
        "wb_manual_price_edit": manual_latest,
        "wb_manual_price_open": manual_open,
        "wb_manual_price_allowed": manual_allowed,
        "wb_promotion_enroll":promotion_enroll,
        "wb_conflict_items":conflict_items,
        "wb_floor_allowed": guard_is_permitted(account) and account.initial_sync_completed_at is not None
                            and (settings.SAAS_WB_READ_ONLY or not token_readonly),
        "wb_manual_pending_ids": manual_pending_ids,
        "shown_count": len(filtered_products), "filter_name": filter_name, "filter_label": filter_labels[filter_name],
        "sort_name": sort_name, "filter_chips": filter_chips, "promotion_selection": promotion_selection,
        "corrected_count": corrected_count, "corrected_card_count": filter_counts["corrected"],
        "over_limit_count": over_limit_count,
        "pending_product_ids": pending_product_ids, "corrected_product_ids": corrected_ids,
        "product_cards_missing": bool(active_products) and not any(product.title or product.photo_url for product in active_products),
        "refresh_error": "",
        "onboarding_required": settings.SAAS_PIN_AUTH_ENABLED and not bool(account.token_ciphertext),
        "wb_read_only": settings.SAAS_WB_READ_ONLY,
        "wb_token_form": TokenForm(),
        "trial_status": access_snapshot(request.user.pk),
    })


def _web_assistant_policy():
    """Web chat policy: owner-configurable, independent of AI availability."""
    owner = OwnerAISettings.objects.filter(pk=1).values(
        "web_assistant_enabled", "web_messages_per_day",
    ).first()
    if owner is None:
        return True, 80  # preserve pre-owner configuration behavior
    return bool(owner["web_assistant_enabled"]), max(1, min(1000, owner["web_messages_per_day"]))


def _assistant_message_limit_reached(user_id, now, *, daily_limit):
    """One bounded message quota shared by Standard and Smart/fallback modes."""
    messages = AssistantMessage.objects.filter(user_id=user_id)
    recent = messages.filter(created_at__gte=now - timedelta(minutes=1)).count()
    daily = messages.filter(created_at__gte=now - timedelta(hours=24)).count()
    return recent >= 8 or daily >= daily_limit


@login_required
def assistant_chat(request):
    """Legacy link redirects to scheduled messages. No seller-triggered calls."""
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    return redirect("notifications")

@login_required
def store_advisor(request):
    """Smart-only, read-only recommendations from the selected user's WB store."""
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if not has_smart_access(request.user.pk):
        return render(request, "guard/assistant_access.html", {
            "access_title": "Рекомендации не включены в ваш тариф",
            "access_explanation": "Владелец сервиса управляет доступом к рекомендациям отдельно для Standard и Smart."
        }, status=403)
    account = _account(request)
    return render(request, "guard/advisor.html", {
        "account": account,
        "advice": store_recommendations(account),
    })


@login_required
@never_cache
@sensitive_post_parameters("token")
def settings_view(request, *, billing_entry=False):
    if request.user.is_superuser:
        return redirect("/admin/")
    if request.method=="GET" and request.GET.get("token_status")=="1":
        account=owned_store(request,request.GET.get("store_id"),marketplace="wb")
        return token_result(True,**primary_state(account))
    selected = _account(request)
    account = selected
    open_id = request.session.pop("settings_open_store_id", None)
    token_errors = None
    invalid_settings = None
    if request.method == "POST":
        action = request.POST.get("action")
        expected_marketplace = "ozon" if action == "ozon_settings" else "wb"
        explicit = "store_id" in request.POST
        if explicit:
            account = owned_store(request, request.POST.get("store_id"), marketplace=expected_marketplace)
        elif account.marketplace != expected_marketplace or action == "ozon_settings":
            return HttpResponseNotAllowed(["GET"])
        open_id = account.pk
        request.session["settings_open_store_id"] = open_id
        if action in ("save_wb_frequency","save_wb_priority"):
            from .wb_priority import base_choices,configure,rescheduled_base_due
            if not explicit or not guard_is_permitted(account) or account.wb_reconnecting or not account.initial_sync_completed_at:
                messages.error(request,"Кабинет изменился или доступ завершён. Откройте настройки заново.")
                return redirect(f"{reverse('settings')}#subscription-settings")
            try:
                raw=request.POST.get("frequency_minutes","")
                minutes=None if raw=="inherit" else int(raw)
                if action=="save_wb_frequency":
                    if minutes not in base_choices(account):
                        raise ValueError("Интервал недоступен по тарифу.")
                    with transaction.atomic():
                        current=GuardAccount.objects.select_for_update().get(pk=account.pk,user_id=request.user.pk,marketplace="wb")
                        if not guard_is_permitted(current) or current.wb_reconnecting or not current.initial_sync_completed_at or minutes not in base_choices(current):
                            raise ValueError("Кабинет изменился или доступ завершён.")
                        if minutes!=current.interval_minutes:
                            current.next_check_at=rescheduled_base_due(current,minutes)
                            current.interval_minutes=minutes
                            current.save(update_fields=["interval_minutes","next_check_at"])
                else:
                    values=request.POST.getlist("priority_ids")
                    if not values or len(values)>1000 or any(not x.isascii() or not x.isdecimal() or len(x)>19 or not 0<int(x)<2**63 for x in values):
                        raise ValueError("Выберите товары текущего магазина.")
                    configure(account,ids=[int(x) for x in values],minutes=minutes)
                messages.success(request,"Частота сохранена. Изменения действуют с разрешённого окна API; списаний нет.")
            except ValueError as exc:
                messages.error(request,str(exc))
            return redirect(f"{reverse('settings')}#subscription-settings")
        if action == "ozon_settings":
            try:
                interval = int(request.POST.get("interval_minutes", ""))
            except (TypeError, ValueError):
                interval = 0
            minimum = min_interval(account,"min_price_minutes",30)
            if not minimum <= interval <= 1440:
                messages.error(request, f"Интервал должен быть от {minimum} до 1440 минут.")
            else:
                GuardAccount.objects.filter(pk=account.pk, user=request.user, marketplace="ozon").update(interval_minutes=interval)
                messages.success(request, "Интервал мониторинга сохранён.")
            return redirect("settings")
        if action == "token":
            token_form = TokenForm(request.POST)
            if token_form.is_valid():
                try:
                    connect_wb_token(account, token_form.cleaned_data["token"])
                    if token_json_requested(request):
                        account.refresh_from_db()
                        return token_result(True,**primary_state(account))
                    messages.success(request, "Токен проверен и сохранён.")
                    if not access_snapshot(request.user.pk)["trial_started"]:
                        messages.info(request, "3 бесплатных дня начнутся после настройки товаров и включения защиты.")
                    return redirect("settings")
                except ConnectError as error:
                    if token_json_requested(request):
                        return token_result(False,message=str(error),status=400)
                    token_form.add_error("token", str(error))
            if token_json_requested(request):
                return token_result(False,message="Вставьте полный API-токен Wildberries.",status=400)
            token_errors = token_form.errors
        elif action == "settings":
            data = request.POST.copy()
            if "max_fixes" not in data:
                data["max_fixes"] = account.max_fixes
            settings_form = AccountSettingsForm(data, instance=account, auto_id=f"shop-{account.pk}-%s")
            if settings_form.is_valid():
                from .wb_priority import base_choices
                interval=settings_form.cleaned_data["interval_minutes"]
                if interval!=account.interval_minutes and interval not in base_choices(account):
                    settings_form.add_error("interval_minutes","Выберите доступную общую частоту. Для ускорения товаров используется отдельное расширение.")
                elif interval<min_interval(account,"min_price_minutes",5):
                    settings_form.add_error("interval_minutes","Интервал меньше разрешённого тарифом.")
            if settings_form.is_valid():
                with transaction.atomic():
                    locked = GuardAccount.objects.select_for_update().get(
                        pk=account.pk, user_id=request.user.pk, marketplace="wb",
                    )
                    from .wb_priority import rescheduled_base_due
                    minutes=settings_form.cleaned_data["interval_minutes"]
                    updates = {
                        "interval_minutes": minutes,
                        "next_check_at": rescheduled_base_due(locked,minutes),
                    }
                    # Keep compatibility with legacy requests. The new form
                    # does not edit the technical correction batch size.
                    if "max_fixes" in request.POST:
                        updates["max_fixes"] = settings_form.cleaned_data["max_fixes"]
                    GuardAccount.objects.filter(pk=locked.pk).update(**updates)
                messages.success(request, "Настройки сохранены.")
                return redirect("settings")
            invalid_settings = settings_form
        elif action == "check":
            if not account.token_ciphertext:
                messages.error(request, "Сначала подключите токен Wildberries.")
                return redirect("settings")
            result = _check_now(account)
            if result is True or result in ("prices_observed","prices_observed_pending"):
                messages.success(request, "Данные Wildberries обновлены.")
            elif result is False:
                messages.error(request, "Wildberries пока не ответил. Проверка поставлена в очередь до следующего интервала.")
            elif result == "base_token":
                messages.error(request, "Базовый токен WB не подходит для автоисправления с текущей частотой. Проверьте варианты подключения в настройках.")
            else:
                messages.success(request, "Проверка уже выполняется.")
            return redirect("dashboard")
        else:
            return HttpResponseNotAllowed(["GET"])
    finance_ui_enabled = (
        has_plan_capability(request.user.pk, "finance_audit")
        and settings.SAAS_WB_NETWORK_ENABLED and settings.NOSALE_WB_FINANCE_ENABLED
    )
    shops = list(GuardAccount.objects.filter(user=request.user).order_by("-marketplace", "id"))
    wb_ids = [shop.pk for shop in shops if shop.marketplace == "wb"]
    finances = {row.account_id: row for row in FinanceSnapshot.objects.filter(account_id__in=wb_ids)}
    campaigns = dict(PromotionSnapshot.objects.filter(account_id__in=wb_ids, fetched_at__isnull=False).values_list("account_id", "promotions"))
    extra_tokens=additional_slots(request.user,shops,finances,finance_ui_enabled)
    from .wb_priority import seller_context, interval_label
    panels = []
    frequency_panels = []
    for shop in shops:
        if shop.marketplace == "wb":
            # Only assigned products are needed for the count; priority list
            # is paginated below and remains scoped to the explicit shop.
            assigned = list(Product.objects.filter(account=shop,active=True,
                priority_interval_minutes__isnull=False).only("priority_interval_minutes"))
            priority = seller_context(shop, assigned)
            products_page = None
            if priority["enabled"] or priority["assigned"]:
                candidates = Product.objects.filter(account=shop,active=True).order_by(
                    F("priority_interval_minutes").asc(nulls_last=True),"nm_id")
                products_page = Paginator(candidates,100).get_page(request.GET.get(f"priority_page_{shop.pk}"))
            frequency_panels.append(dict(shop=shop,priority=priority,products_page=products_page,
                can_edit=guard_is_permitted(shop) and not shop.wb_reconnecting and bool(shop.initial_sync_completed_at),
                current_label=interval_label(shop.interval_minutes)))
        else:
            frequency_panels.append(dict(shop=shop,current_label=interval_label(shop.interval_minutes)))
        permissions = None
        if shop.marketplace == "wb" and shop.token_ciphertext:
            try:
                permissions = get_token_permissions(decrypt_token(shop.token_ciphertext))
            except (ValueError, TypeError):
                pass
        finance = finances.get(shop.pk)
        panels.append({
            "shop": shop,
            "open": shop.pk == open_id,
            "token_permissions": permissions,
            "token_expiry":expiry_for_account(shop),
            "token_errors": token_errors if shop.pk == account.pk else None,
            "token_status":primary_state(shop) if shop.marketplace=="wb" else None,
            "additional_tokens":extra_tokens.get(shop.pk,[]),
            "settings_form": invalid_settings if invalid_settings is not None and shop.pk == account.pk else AccountSettingsForm(instance=shop, auto_id=f"shop-{shop.pk}-%s"),
            "finance_connected": bool(finance and finance.encrypted_finance_token),
            "finance_snapshot": finance,
            "finance_ui_enabled": finance_ui_enabled,
            "has_promotions": bool(campaigns.get(shop.pk)),
        })
    # Reuse the catalogue policy actions. No provider calls on settings GET.
    v10_guard = {"route": "dashboard", "can_limit": False, "can_toggle": False,
                 "checked": False, "local_only": True, "reference_count": 0}
    connected = bool(selected.token_ciphertext and selected.initial_sync_completed_at)
    if selected.marketplace == "wb":
        expiry = expiry_for_account(selected)
        writable = not settings.SAAS_WB_READ_ONLY and _account_can_write(selected)
        permitted = guard_is_permitted(selected)
        v10_guard.update(can_limit=connected and permitted and not selected.wb_reconnecting,
            can_toggle=connected and permitted and writable and not selected.wb_reconnecting
                       and not (expiry and expiry <= timezone.now()),
            checked=bool(selected.enabled and writable and not selected.wb_reconnecting
                         and not (expiry and expiry <= timezone.now())),
            local_only=not writable)
    else:
        from .ozon_views import _reference_snapshot, _local_rule_access, guard_ready
        from .models import OzonProduct
        snapshot, pending = _reference_snapshot(list(OzonProduct.objects.filter(account=selected, active=True)))
        ready = guard_ready(selected)
        v10_guard.update(route="ozon_dashboard", can_limit=connected and _local_rule_access(selected),
            can_toggle=connected and (ready or selected.enabled), checked=selected.enabled,
            local_only=not ready, reference_count=pending, reference_snapshot=snapshot)
    from billing.views import subscription_context
    return render(request, "guard/settings.html", {
        "v10_guard": v10_guard,
        "v10_service_store_status": {"checked": v10_guard["checked"], "last_check": selected.last_check_at,
            "total": (Product.objects.filter(account=selected, active=True).count() if selected.marketplace=="wb" else OzonProduct.objects.filter(account=selected, active=True).count())},
        **subscription_context(request.user),
        "billing_entry": billing_entry,
        "account": selected,
        "store_panels": panels, "frequency_panels": frequency_panels,
        "can_add_store": can_add_store(request.user.pk),
        "preferences": NotificationPreference.objects.get_or_create(user=request.user)[0],
        "smart_access": has_smart_access(request.user.pk),
        "push_public_key": settings.PUSH_VAPID_PUBLIC_KEY,
        "push_ready": bool(settings.PUSH_VAPID_PUBLIC_KEY and settings.PUSH_VAPID_PRIVATE_KEY),
        "push_devices": PushSubscription.objects.filter(user=request.user, active=True).count(),
        "push_session_active": PushSubscription.objects.filter(user=request.user, active=True, endpoint=request.session.get("mpno_push_endpoint","")).exists(),
        "timezones": sorted(SUPPORTED_TIMEZONES),
    })


@login_required
def product_rule(request, nm_id):
    account = _account(request)
    product = get_object_or_404(Product, account=account, nm_id=nm_id, active=True)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if account.wb_reconnecting:
        messages.info(request,"Сначала завершите повторную синхронизацию.")
        return redirect("settings")
    if settings.SAAS_WB_READ_ONLY:
        # Save a local product policy. Never enqueue, submit or unlock WB writes.
        if settings.SAAS_PIN_AUTH_ENABLED and not guard_is_permitted(account):
            messages.error(request, "Для изменения правил требуется действующий доступ.")
            return _dashboard_redirect(request)
        if request.POST.get("no_discount") == "on":
            allowed = 0
        else:
            form = ProductRuleForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Скидка должна быть от 0 до 99%.")
                return _dashboard_redirect(request)
            allowed = form.cleaned_data["allowed_discount"]
        with transaction.atomic():
            locked = GuardAccount.objects.select_for_update().get(
                pk=account.pk, user_id=request.user.pk,
            )
            if product.allowed_discount_override != allowed:
                Product.objects.filter(pk=product.pk, account_id=account.pk).update(
                    allowed_discount_override=allowed,
                )
                GuardAccount.objects.filter(pk=locked.pk).update(
                    rules_version=F("rules_version") + 1,
                )
        GuardEvent.objects.create(
            account=account, kind="rule", nm_id=nm_id,
            message="Локальный предел скидки сохранён. Запросов на изменение WB нет.",
        )
        messages.success(request, "Правило сохранено в NoSale. Wildberries не изменялся.")
        return _dashboard_redirect(request)
    if not _account_can_write(account):
        messages.error(request, "Для изменения скидки необходим токен с правами «Чтение и запись».")
        return _dashboard_redirect(request)
    if settings.SAAS_PIN_AUTH_ENABLED and not guard_is_permitted(account):
        messages.error(request, "Пробный период закончился или защита WB временно недоступна.")
        return _dashboard_redirect(request)
    if request.POST.get("no_discount") == "on":
        product.allowed_discount_override = 0
        product.save(update_fields=["allowed_discount_override"])
        message = "Для товара включён режим «Без скидки»: гвард будет возвращать скидку к 0%."
    else:
        form = ProductRuleForm(request.POST)
        if form.is_valid():
            product.allowed_discount_override = form.cleaned_data["allowed_discount"]
            product.save(update_fields=["allowed_discount_override"])
            if product.allowed_discount_override is None:
                message = "Индивидуальный предел удалён; действует общий предел скидки."
            else:
                message = f"Максимальная скидка для товара: {product.allowed_discount_override}%."
        else:
            messages.error(request, "Скидка должна быть от 0 до 99%.")
            return _dashboard_redirect(request)
    with transaction.atomic():
        locked = GuardAccount.objects.select_for_update().get(pk=account.pk)
        if locked.wb_reconnecting:
            messages.info(request,"Правило сохранено локально. Отправка после повторной синхронизации требует нового действия.")
            return redirect("settings")
        requested_ids = {int(value) for value in locked.apply_requested_ids}
        requested_ids.add(product.nm_id)
        locked.apply_requested_ids = sorted(requested_ids)
        # A manual apply intent is not a rule change: don't throw away a
        # staged, still-valid upload for other products.
        locked.next_check_at = _scheduled_wb_due(locked, timezone.now())
        locked.save(update_fields=["apply_requested_ids", "next_check_at"])
    GuardEvent.objects.create(account=account, kind="rule", nm_id=nm_id, message=message)
    if account.token_ciphertext:
        result = _check_now(account)
        if result is True:
            messages.success(request, f"{message} Изменение отправлено в Wildberries.")
        elif result == "prices_observed":
            messages.success(request, f"{message} Цены WB проверены; новые исправления не отправлялись.")
        elif result == "prices_observed_pending":
            messages.info(request, f"{message} Для отправки изменений требуется повторная проверка.")
        elif result is False:
            messages.error(request, f"{message} Wildberries пока не ответил; изменение поставлено в очередь до следующего интервала.")
        elif result == "queued_basic":
            messages.info(request, f"{message} Изменение поставлено в очередь с учётом лимитов базового токена WB.")
        elif result == "read_only_token":
            messages.error(request, f"{message} Для изменения скидки нужен токен с правами «Чтение и запись».")
        else:
            messages.success(request, f"{message} Проверка уже выполняется; правило будет применено в её ходе.")
    else:
        messages.success(request, f"{message} Подключите токен, чтобы отправить изменение в Wildberries.")
    return _dashboard_redirect(request)


@login_required
def product_history_data(request, nm_id):
    if feature_disabled_for_active_plan(request.user.pk, "activity_history"):
        return JsonResponse({"error": "История не включена в тариф."}, status=403)
    account = _account(request)
    product = get_object_or_404(Product, account=account, nm_id=nm_id)
    events = GuardEvent.objects.filter(account=account, nm_id=nm_id)[:100]
    return JsonResponse({
        "title": product.title or product.vendor_code or f"Товар WB {product.nm_id}",
        "subtitle": f"Артикул {product.vendor_code or '—'} · WB {product.nm_id}",
        "events": [{
            "time": event.created_at.strftime("%d.%m.%Y %H:%M:%S"),
            "kind": event.kind,
            "message": event.message,
        } for event in events],
    })


from .notifications_feed import IMPORTANT_EVENT_KINDS, notification_page, unread_notification_groups


@login_required
@never_cache
def notifications(request):
    if (feature_disabled_for_active_plan(request.user.pk, "notifications")
            and feature_disabled_for_active_plan(request.user.pk, "store_advice")):
        return HttpResponseForbidden("Сводки и уведомления не включены в тариф.")
    context = notification_page(
        request.user,
        category=request.GET.get("type", "all"),
        page=request.GET.get("page", "1"),
        popup=request.GET.get("popup") == "1",
    )
    if request.GET.get("popup") == "1":
        count = unread_notification_groups(request.user)
        context.update(unread_notification_count=count, notification_popup=True)
        return JsonResponse({
            "html": render_to_string("guard/notification_feed.html", context, request=request),
            "unread": count,
        })
    return render(request, "guard/notifications.html", context)


@login_required
def mark_notifications_viewed(request):
    """Read receipts for notifications actually displayed in the viewport.

    POST-only and CSRF-protected. An event ID represents the exact visible
    group snapshot, so only earlier matching records of that user's store
    can be marked read. Later events remain unread.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if (feature_disabled_for_active_plan(request.user.pk, "notifications")
            and feature_disabled_for_active_plan(request.user.pk, "store_advice")):
        return HttpResponseForbidden("Уведомления не включены в тариф.")
    if len(request.body) > 4096:
        return JsonResponse({"error": "too_large"}, status=400)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        ids = {}
        for field in ("events", "reports"):
            raw = data.get(field, [])
            if (not isinstance(raw, list) or len(raw) > 24
                    or any(type(pk) is not int or pk < 1 or pk > 9223372036854775807 for pk in raw)):
                raise ValueError("invalid ids")
            ids[field] = set(raw)
    except (ValueError, TypeError, AssertionError):
        return JsonResponse({"error": "invalid_ids"}, status=400)

    when = timezone.now()
    with transaction.atomic():
        # Check ownership before deriving a group; never trust the browser's
        # store ID/message, and do not acknowledge newer queued events.
        snapshots = list(GuardEvent.objects.filter(
            pk__in=ids["events"], account__user=request.user,
            kind__in=IMPORTANT_EVENT_KINDS,
        ).values("pk", "account_id", "kind", "message", "created_at"))
        for event in snapshots:
            GuardEvent.objects.filter(
                account_id=event["account_id"],
                kind=event["kind"],
                message=event["message"],
                pk__lte=event["pk"],
                created_at__lte=event["created_at"],
                read_at__isnull=True,
            ).update(read_at=when)
        PushMessage.objects.filter(
            pk__in=ids["reports"], user=request.user,
            kind__in=("digest", "smart", "budget", "volume"), read_at__isnull=True,
        ).update(read_at=when)
    return JsonResponse({"unread": unread_notification_groups(request.user)})


@login_required
def mark_notifications_read(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    GuardEvent.objects.filter(
        account__user=request.user,
        kind__in=IMPORTANT_EVENT_KINDS,
        read_at__isnull=True,
    ).update(read_at=timezone.now())
    PushMessage.objects.filter(
        user=request.user, kind__in=("digest", "smart", "budget", "volume"), read_at__isnull=True,
    ).update(read_at=timezone.now())
    if request.POST.get("popup") == "1":
        return JsonResponse({"unread": unread_notification_groups(request.user)})
    return redirect("notifications")


@login_required
def history(request):
    if feature_disabled_for_active_plan(request.user.pk, "activity_history"):
        return HttpResponseForbidden("История не включена в тариф.")
    account = _account(request)
    nm_id = request.GET.get("product")
    events = GuardEvent.objects.filter(account=account)
    product = None
    if nm_id:
        try:
            product = Product.objects.get(account=account, nm_id=int(nm_id))
        except (Product.DoesNotExist, ValueError):
            product = None
        else:
            events = events.filter(nm_id=product.nm_id)

    history_query = request.GET.get("q", "").strip()[:80]
    history_period = request.GET.get("period", "all")
    if history_period not in ("all", "week"):
        history_period = "all"
    history_kind = request.GET.get("filter", request.GET.get("kind", "all"))
    history_kinds = {
        "corrected": ("confirmed", "ozon_corrected"),
        "error": ("error", "upload_error", "ozon_error"),
        "rule": ("rule", "price_changed", "discount_changed", "submitted"),
        "check": ("check",),
    }
    if history_kind not in ("all", *history_kinds):
        history_kind = "all"
    if history_period == "week":
        events = events.filter(created_at__gte=timezone.now()-timedelta(days=7))
    if history_kind != "all":
        events = events.filter(kind__in=history_kinds[history_kind])
    if history_query:
        matching = Product.objects.filter(account=account).filter(
            Q(title__icontains=history_query)|Q(vendor_code__icontains=history_query))
        condition = Q(message__icontains=history_query)|Q(nm_id__in=matching.values("nm_id"))
        if history_query.isascii() and history_query.isdecimal() and len(history_query)<=18:
            condition |= Q(nm_id=int(history_query))
        events = events.filter(condition)
    days = {}
    def ensure_day(day):
        if day not in days:
            days[day] = {"date": day, "checks": 0, "events": [], "confirmed": 0, "errors": 0}
        return days[day]

    # Aggregate routine checks in SQL instead of loading every technical entry.
    recent = timezone.now() - timedelta(days=30)
    checks = events.filter(kind="check", created_at__gte=recent).annotate(
        day=TruncDate("created_at")
    ).values("day").annotate(count=Count("id")).order_by("-day")[:31]
    for row in checks:
        ensure_day(row["day"])["checks"] = row["count"]

    for event in events.exclude(kind="check").order_by("-created_at", "-id")[:250]:
        day = timezone.localtime(event.created_at).date()
        entry = ensure_day(day)
        entry["events"].append(event)
        if event.kind == "confirmed":
            entry["confirmed"] += len(event.details.get("changes", [])) or 1
        elif event.kind in ("error", "upload_error"):
            entry["errors"] += 1
    ordered_days = sorted(days.values(), key=lambda day: day["date"], reverse=True)
    return render(request, "guard/history.html", {"days": ordered_days, "product": product,
        "history_query":history_query,"history_period":history_period,"history_kind":history_kind,
        "history_marketplace": "Ozon" if getattr(account, "marketplace", "wb") == "ozon" else "Wildberries",
        "history_filters": (("all", "Все"), ("corrected", "Исправления"), ("error", "Ошибки"), ("rule", "Изменения"), ("check", "Проверки"))})
