"""Seller-owned, explicit-consent, manually refreshed read-only WB Finance."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseNotAllowed, HttpResponseForbidden, Http404
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.core.paginator import Paginator
from django.utils import timezone

from billing.access import has_plan_capability
from .crypto import decrypt_token, encrypt_token
from .token_settings import requested as token_json_requested, result as token_result
from .finance import (
    FinanceUnavailable, MAX_DETAIL_ROWS, MAX_DETAIL_STORED_ROWS,
    fetch_reports_list, fetch_report_detail_page, require_finance_service_token,
)
from .models import FinanceSnapshot, FinanceRateGate, GuardAccount
from .finance_period import (MODE, enabled as period_enabled, require_base_finance_token,
                             period_bounds, fetch_period_page)
from .wb import get_token_type
from .stores import selected_store, owned_store, SESSION_KEY


@sensitive_post_parameters("finance_token")
@login_required
@never_cache
def finance_audit(request):
    if not request.user.is_active or request.user.is_superuser:
        return HttpResponseForbidden("Только кабинет продавца")
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    target = request.POST.get("store_id") if request.method == "POST" else request.GET.get("store_id")
    store = owned_store(request, target, marketplace="wb") if target is not None else selected_store(request)
    if target is not None:
        request.session[SESSION_KEY] = store.pk
    entitled = has_plan_capability(request.user.pk, "finance_audit")
    existing = FinanceSnapshot.objects.filter(account=store).first()
    can_revoke = request.method == "POST" and request.POST.get("action") == "revoke"
    if store.marketplace != "wb" or (not entitled and not (can_revoke or (
        request.method == "GET" and existing and existing.encrypted_finance_token
    ))):
        return render(request, "guard/assistant_access.html", {
            "access_title": "Финансовые отчёты доступны с активным доступом",
            "access_explanation": "Выберите принадлежащий вам магазин WB и действующий доступ.",
        }, status=403)
    if request.method == "GET" and not entitled:
        # Privacy: after the tariff expires, show only self-service data removal.
        return render(request, "guard/finance.html", {
            "account": store, "finance_enabled": False,
            "connected": bool(existing and existing.encrypted_finance_token),
            "snapshot": None, "reports": [], "can_refresh": False,
            "access_expired": True,
        })
    enabled = bool(settings.SAAS_WB_NETWORK_ENABLED and settings.NOSALE_WB_FINANCE_ENABLED)
    if existing and existing.mode==MODE and (not period_enabled() or existing.period_identity!=store.external_store_identity):
        enabled=False
    if request.method == "POST":
        action = request.POST.get("action")
        # Revocation is always available, even during an operator shutdown or
        # an expired subscription. A network kill switch must never trap data.
        if action == "revoke":
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=request.user.pk)
                FinanceSnapshot.objects.filter(account=store).delete()
            if token_json_requested(request):
                return token_result(True,message="Финансовый доступ отключён.",state="revoked")
            messages.success(request, "Финансовый доступ и сохранённые сведения удалены.")
            return redirect("finance_audit")
        if not enabled:
            if token_json_requested(request) and action=="connect":
                return token_result(False,message="Финансовый API WB отключён оператором NoSale.",status=403)
            messages.info(request, "Финансовый API WB отключён оператором NoSale.")
            return redirect("finance_audit")
        if action == "connect":
            if request.POST.get("finance_consent") != "yes":
                if token_json_requested(request):
                    return token_result(False,message="Нужно отдельно подтвердить доступ к финансовым данным.",status=400)
                messages.error(request, "Нужно отдельно подтвердить доступ к финансовым данным.")
                return redirect("finance_audit")
            try:
                raw=request.POST.get("finance_token","")
                if len(raw)>4096:
                    raise FinanceUnavailable("Некорректный финансовый токен.")
                is_period=get_token_type(raw.strip())=="base"
                token=require_base_finance_token(raw,store) if is_period else require_finance_service_token(raw)
            except FinanceUnavailable as exc:
                if token_json_requested(request):
                    return token_result(False,message=str(exc),status=400)
                messages.error(request, str(exc))
                return redirect("finance_audit")
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=request.user.pk)
                # Match the connected store under the same customer lock.
                store=GuardAccount.objects.select_for_update().filter(pk=store.pk,user=request.user,marketplace="wb").first()
                if store is None:
                    raise Http404("Unknown store")
                if not has_plan_capability(request.user.pk,"finance_audit"):
                    return HttpResponseForbidden("Нет доступа к финансам")
                if is_period:
                    try:
                        require_base_finance_token(token,store)
                    except FinanceUnavailable as exc:
                        if token_json_requested(request) and action=="connect":
                            return token_result(False,message=str(exc),status=400)
                        messages.error(request,str(exc))
                        return redirect("finance_audit")
                snapshot, _ = FinanceSnapshot.objects.select_for_update().get_or_create(account=store)
                snapshot.encrypted_finance_token = encrypt_token(token)
                snapshot.token_hint = "базовый · Финансы" if is_period else "сервисный · Финансы"
                snapshot.mode=MODE if is_period else "service"
                snapshot.period_identity=store.external_store_identity if is_period else ""
                snapshot.period_start=snapshot.period_end=None
                snapshot.consented_at = timezone.now()
                snapshot.reports = []
                snapshot.partial = True
                snapshot.fetched_at = None
                snapshot.detail_report_id = None
                snapshot.detail_rows = []
                snapshot.detail_fetched_at = None
                snapshot.detail_partial = True
                # WB's quota belongs to the seller, not the credential. A
                # rotated token must never reset a running rate cooldown.
                previous_cooldown = snapshot.next_refresh_at
                snapshot.next_refresh_at = previous_cooldown if previous_cooldown and previous_cooldown > timezone.now() else None
                snapshot.locked_until = None
                snapshot.last_error = ""
                snapshot.save()
            if token_json_requested(request):
                return token_result(True,message="Отдельный финансовый токен сохранён. Доступ проверяется при обновлении данных.")
            messages.info(request, "Отдельный финансовый токен сохранён зашифрованным. Проверка доступа произойдёт при обновлении.")
        elif action in ("refresh", "detail", "detail_more", "period_refresh", "period_more"):
            now = timezone.now()
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=request.user.pk)
                store=GuardAccount.objects.select_for_update().filter(pk=store.pk,user=request.user,marketplace="wb").first()
                if store is None:
                    raise Http404("Unknown store")
                if not has_plan_capability(request.user.pk,"finance_audit"):
                    return HttpResponseForbidden("Нет доступа к финансам")
                snapshot = FinanceSnapshot.objects.select_for_update().filter(account=store).first()
                if not snapshot or not snapshot.encrypted_finance_token or not snapshot.consented_at:
                    messages.error(request, "Сначала подключите отдельный сервисный токен категории «Финансы».")
                    return redirect("finance_audit")
                is_period=action in ("period_refresh","period_more")
                if is_period != (snapshot.mode==MODE) or (is_period and (not period_enabled() or snapshot.period_identity!=store.external_store_identity)):
                    messages.error(request,"Метод недоступен для подключённого типа токена.")
                    return redirect("finance_audit")
                selected_report_id = None
                period_start=period_end=None
                if action=="period_refresh":
                    try:
                        period_start,period_end=period_bounds(request.POST.get("date_from"),request.POST.get("date_to"))
                    except FinanceUnavailable as exc:
                        messages.error(request,str(exc))
                        return redirect("finance_audit")
                if action == "detail":
                    raw_id = request.POST.get("report_id", "")
                    if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 19:
                        messages.error(request, "Неизвестный финансовый отчёт.")
                        return redirect("finance_audit")
                    selected_report_id = int(raw_id)
                    if not 0 < selected_report_id < 2**63 or not snapshot.fetched_at or not any(
                        item.get("report_id") == selected_report_id for item in snapshot.reports
                    ):
                        messages.error(request, "Выберите отчёт из сохранённого списка.")
                        return redirect("finance_audit")
                cursor = 0
                if action=="period_more":
                    prior=snapshot.detail_rows
                    if (not snapshot.period_start or not snapshot.period_end or not snapshot.detail_fetched_at
                            or not snapshot.detail_partial or not isinstance(prior,list) or not prior
                            or len(prior)+MAX_DETAIL_ROWS>MAX_DETAIL_STORED_ROWS
                            or not isinstance(prior[-1],dict) or type(prior[-1].get("rrd_id")) is not int
                            or not 0<prior[-1]["rrd_id"]<2**63):
                        messages.info(request,"Догрузка недоступна: период завершён или достигнут предел.")
                        return redirect("finance_audit")
                    period_start,period_end=snapshot.period_start,snapshot.period_end
                    cursor=prior[-1]["rrd_id"]
                if action == "detail_more":
                    # The server, NOT the browser, selects the report and cursor.
                    selected_report_id = snapshot.detail_report_id
                    prior = snapshot.detail_rows
                    if (not snapshot.fetched_at or not snapshot.detail_fetched_at
                            or not snapshot.detail_partial
                            or type(selected_report_id) is not int or not 0 < selected_report_id < 2**63
                            or not any(r.get("report_id") == selected_report_id for r in snapshot.reports)
                            or not isinstance(prior, list) or not prior
                            or len(prior) + MAX_DETAIL_ROWS > MAX_DETAIL_STORED_ROWS
                            or not isinstance(prior[-1], dict)
                            or type(prior[-1].get("rrd_id")) is not int
                            or not 0 < prior[-1]["rrd_id"] < 2**63):
                        messages.info(request, "Догрузка недоступна: отчёт завершён или достигнут безопасный предел.")
                        return redirect("finance_audit")
                    cursor = prior[-1]["rrd_id"]
                # WB imposes a limit per seller, not per store or token alias.
                gate, _ = FinanceRateGate.objects.select_for_update().get_or_create(
                    user=request.user,
                )
                # Keep compatibility with a previously scheduled store
                # cooldown as well as the durable per-user Finance gate.
                if ((gate.next_allowed_at and gate.next_allowed_at > now)
                        or FinanceSnapshot.objects.filter(
                            account__user_id=request.user.pk, next_refresh_at__gt=now
                        ).exists()):
                    messages.info(request, "Лимит WB Finance: повторите проверку позже.")
                    return redirect("finance_audit")
                if snapshot.locked_until and snapshot.locked_until > now:
                    messages.info(request, "Финансовая проверка уже выполняется.")
                    return redirect("finance_audit")
                gate.next_allowed_at = now + timedelta(seconds=75)
                gate.save(update_fields=["next_allowed_at"])
                snapshot.locked_until = now + timedelta(minutes=2)
                snapshot.next_refresh_at = gate.next_allowed_at
                snapshot.save(update_fields=["locked_until", "next_refresh_at"])
            try:
                token = decrypt_token(snapshot.encrypted_finance_token)
                from billing.api_usage import scope_for, use_scope
                with use_scope(scope_for(store)):
                    if is_period:
                        summaries,partial=fetch_period_page(store,token,period_start.isoformat(),period_end.isoformat(),cursor)
                    elif action == "detail":
                        summaries, partial = fetch_report_detail_page(token, selected_report_id)
                    elif action == "detail_more":
                        summaries, partial = fetch_report_detail_page(token, selected_report_id, cursor)
                    else:
                        end = now.date()
                        start = end - timedelta(days=30)
                        summaries, partial = fetch_reports_list(
                            token, start.isoformat(), end.isoformat()
                        )
            except (ValueError, FinanceUnavailable):
                FinanceSnapshot.objects.filter(
                    pk=snapshot.pk, encrypted_finance_token=snapshot.encrypted_finance_token,
                    consented_at=snapshot.consented_at, locked_until=snapshot.locked_until,
                ).update(
                    locked_until=None,
                    last_error="WB не предоставил финансовый отчёт. Проверьте токен и попробуйте позже.",
                )
                messages.error(request, "Финансовую сверку не удалось обновить; старые подтверждённые данные не изменены.")
            else:
                # Token rotation/revocation during a slow upstream request must
                # never publish evidence produced under the former consent.
                current = FinanceSnapshot.objects.filter(
                    pk=snapshot.pk, encrypted_finance_token=snapshot.encrypted_finance_token,
                    consented_at=snapshot.consented_at,locked_until=snapshot.locked_until,
                )
                if is_period:
                    # Exact previous version + credential and store identity.
                    # Never publish after account replacement, consent revoke,
                    # token rotation or a superseding lease.
                    current=current.filter(mode=MODE,period_identity=store.external_store_identity,detail_fetched_at=snapshot.detail_fetched_at,
                        account__user=request.user,account__marketplace="wb",
                        account__external_store_identity=store.external_store_identity,
                        account__token_ciphertext=store.token_ciphertext)
                    combined=(snapshot.detail_rows+summaries) if action=="period_more" else summaries
                    if len(combined)<=MAX_DETAIL_STORED_ROWS and has_plan_capability(request.user.pk,"finance_audit") and period_enabled():
                        published=current.update(period_start=period_start,period_end=period_end,
                            detail_rows=combined,detail_partial=partial,detail_fetched_at=timezone.now(),
                            detail_report_id=None,last_error="",locked_until=None)
                        if published:
                            messages.info(request,"Страница сохранена. Полнота только после 204; прибыль не подтверждена.")
                elif action in ("detail", "detail_more"):
                    current = current.filter(fetched_at=snapshot.fetched_at)
                    if action == "detail_more":
                        # Also require the exact previous evidence version.
                        current = current.filter(
                            detail_report_id=selected_report_id,
                            detail_fetched_at=snapshot.detail_fetched_at,
                        )
                        combined = snapshot.detail_rows + summaries
                        if len(combined) > MAX_DETAIL_STORED_ROWS:
                            messages.error(request, "Превышен предел сохранённых строк WB.")
                        else:
                            published = current.update(
                                detail_rows=combined, detail_partial=partial,
                                detail_fetched_at=timezone.now(), last_error="",
                                locked_until=None,
                            )
                            if published:
                                messages.info(request, "Догружена страница. Полнота доказана только ответом WB 204; финансирование скидок и прибыль неизвестны.")
                    else:
                        published = current.update(
                            detail_report_id=selected_report_id, detail_rows=summaries,
                            detail_partial=partial, detail_fetched_at=timezone.now(),
                            last_error="", locked_until=None,
                        )
                        if published:
                            messages.info(request, "Загружена только первая страница детализации. Вывод о финансировании скидки и прибыли не подтверждён.")
                else:
                    current.update(
                        reports=summaries, partial=partial, fetched_at=timezone.now(),
                        detail_report_id=None, detail_rows=[], detail_fetched_at=None,
                        detail_partial=True, last_error="", locked_until=None,
                    )
                    messages.success(request, "Получен список отчётов WB. Источник финансирования конкретной акции по нему не определяется.")
        else:
            return HttpResponseNotAllowed(["GET"])
        return redirect("finance_audit")

    snapshot = FinanceSnapshot.objects.filter(account=store).first()
    end=timezone.now().astimezone(ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)
    period_mode=bool(snapshot and snapshot.mode==MODE)
    period_visible=bool(period_mode and enabled and snapshot.period_identity==store.external_store_identity)
    page=Paginator(snapshot.detail_rows if period_visible and isinstance(snapshot.detail_rows,list) else [],25).get_page(request.GET.get("page"))
    ready=bool(enabled and snapshot and snapshot.encrypted_finance_token
        and (not snapshot.next_refresh_at or snapshot.next_refresh_at<=timezone.now())
        and (not snapshot.locked_until or snapshot.locked_until<=timezone.now()))
    return render(request, "guard/finance.html", {
        "account": store,
        "finance_enabled": enabled,
        "period_available":period_enabled(),"period_mode":period_mode,
        "period_page":page,"period_default_start":end-timedelta(days=6),"period_default_end":end,
        "can_period_continue":bool(ready and period_mode and snapshot.detail_partial and snapshot.period_start
            and snapshot.period_end and snapshot.detail_rows and len(snapshot.detail_rows)+MAX_DETAIL_ROWS<=MAX_DETAIL_STORED_ROWS),
        "connected": bool(snapshot and snapshot.encrypted_finance_token),
        "snapshot": snapshot if not period_mode or period_visible else None,
        "reports": snapshot.reports if snapshot and not period_mode else [],
        "detail_rows": snapshot.detail_rows if snapshot and (not period_mode or period_visible) else [],
        "can_refresh": bool(enabled and snapshot and snapshot.encrypted_finance_token
                            and (not snapshot.next_refresh_at or snapshot.next_refresh_at <= timezone.now())
                            and (not snapshot.locked_until or snapshot.locked_until <= timezone.now())),
        "can_continue": bool(
            enabled and snapshot and snapshot.encrypted_finance_token
            and snapshot.detail_fetched_at and snapshot.detail_partial
            and snapshot.detail_report_id
            and isinstance(snapshot.detail_rows, list) and snapshot.detail_rows
            and len(snapshot.detail_rows) + MAX_DETAIL_ROWS <= MAX_DETAIL_STORED_ROWS
            and (not snapshot.next_refresh_at or snapshot.next_refresh_at <= timezone.now())
            and (not snapshot.locked_until or snapshot.locked_until <= timezone.now())
        ),
        "detail_page_limit": MAX_DETAIL_STORED_ROWS,
    })
