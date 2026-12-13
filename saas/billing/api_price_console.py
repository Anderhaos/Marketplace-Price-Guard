"""Owner price catalogue: import is separate from activating a complete price list."""
from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.decorators.debug import sensitive_post_parameters
from django.core.exceptions import ImproperlyConfigured
from .api_usage import usage_report
from .wb_service_secret import ServiceSecretForm, store_secret
from .models import OwnerWBServiceSecret, OwnerOperationsSettings, OwnerTariffOffer
from .api_scenario import CardRefreshForm, ScenarioForm, card_refresh_label, scenario, standard_tier_matrix
from .models import OwnerTariffLimitRevision, OwnerTariffLimitSelection, OwnerAPIBudgetPolicy
from .marketplace_policy_forms import LimitRevisionForm, BudgetForm
from .api_budget import budget_summary
from .budget_preflight import activation_blocker, newly_armed_scopes
from .opening_exposure import preview as opening_preview, cover as cover_opening
from .package_projection import projection
from .queue_simulation import simulate, MAX_STORES
from .models import WBWriteJournal, WBRateWindow
from .wb_write_journal import review_release, JournalBlocked
from .wb_rate_gate import release_pending, RateGateUnavailable
from .models import WBPackageReconciliation
from .wb_reconciliation import ReconciliationForm, capture_reconciliation

from .api_pricing import MAX_UPLOAD, PriceListError, match_rule, parse_wb_price_list
from .models import MarketplacePriceRevision, MarketplacePriceSelection

ECONOMICS_TABS = (("overview", "Обзор"), ("connection", "Подключение WB"), ("usage", "Запросы"), ("prices", "Тарификация WB API"), ("limits", "Лимиты и бюджет"), ("reconcile", "Сверка расходов"), ("simulation", "Калькулятор"), ("recovery", "Диагностика"), ("smart", "Smart: приёмка"),)
ECONOMICS_ACTION_TABS = {
    "import-price": "prices", "activate-price": "prices", "deactivate-price": "prices",
    "save-secret": "connection", "enable-secret": "connection", "disable-secret": "connection", "revoke-secret": "connection",
    "save-card-refresh": "connection", "draft-limits": "limits", "activate-limits": "limits", "reset-limits": "limits", "save-budget": "limits",
    "reconcile-wb-package": "reconcile", "scenario": "simulation", "review-wb-rate": "recovery", "review-wb-write": "recovery",
}


class PriceUploadForm(forms.Form):
    workbook = forms.FileField(label="Прайс-лист WB (.xlsx)",
                               help_text="Оригинальный файл WB API, до 2 МБ.")
    def clean_workbook(self):
        upload = self.cleaned_data["workbook"]
        if not upload.name.lower().endswith(".xlsx") or upload.size > MAX_UPLOAD:
            raise forms.ValidationError("Загрузите XLSX размером до 2 МБ.")
        try:
            return parse_wb_price_list(upload.read(MAX_UPLOAD + 1))
        except PriceListError as exc:
            raise forms.ValidationError(str(exc)) from exc


def classify_method(marketplace, method, path):
    """A missing or future revision must not silently imply a free method."""
    selected = MarketplacePriceSelection.objects.select_related("revision").filter(
        marketplace=marketplace).first()
    if not selected or selected.revision.marketplace != marketplace:
        return "unknown", None, None
    revision = selected.revision
    if revision.effective_date > timezone.localdate():
        return "unknown", None, None
    rule = match_rule(revision.rules, method, path)
    return ("paid" if rule else "free"), revision, rule


@sensitive_post_parameters("secret")
@require_http_methods(["GET", "POST"])
def price_catalog(request):
    # Also enforce here, independently of the admin.site wrapper.
    if not (request.user.is_active and request.user.is_superuser):
        return HttpResponseForbidden()
    from .owner_console import _audit, _context

    tab = request.GET.get("tab", "prices" if request.GET.get("preview") else "overview")
    if tab not in dict(ECONOMICS_TABS):
        tab = "overview"
    if tab == "simulation" and request.GET.get("kind")=="smart":
        from .smart_economics import SmartScenarioForm,scenario_context,calculate
        data=scenario_context()
        if request.method=="POST" and request.POST.get("_panel")!="smart-scenario":
            return HttpResponseBadRequest("Недопустимое действие калькулятора Smart.")
        form=SmartScenarioForm(request.POST if request.method=="POST" else None,context=data)
        result=calculate(data,form.cleaned_data) if form.is_bound and form.is_valid() else None
        return render(request,"admin/owner_smart_economics.html",_context(request,active="economics",
            economics_tabs=ECONOMICS_TABS,economics_tab=tab,scenario_form=form,scenario_result=result,
            scenario_context=data))
    if tab == "smart":
        if request.method != "GET":
            return HttpResponseBadRequest("Раздел приёмки доступен только для чтения.")
        from .smart_readiness import smart_report
        return render(request,"admin/owner_smart_readiness.html",_context(request,active="economics",
            economics_tabs=ECONOMICS_TABS,economics_tab=tab,smart=smart_report()))
    form = PriceUploadForm()
    secret_form = ServiceSecretForm()
    operations = OwnerOperationsSettings.runtime()
    current_card_minutes = operations.wb_card_refresh_minutes if operations else 0
    metadata_form = CardRefreshForm(current_minutes=current_card_minutes)
    scenario_form = ScenarioForm()
    scenario_result = None
    queue_results = None
    tier_matrix = None
    limit_form = LimitRevisionForm()
    budget_policy = OwnerAPIBudgetPolicy.objects.filter(pk=1).first() or OwnerAPIBudgetPolicy(pk=1)
    budget_form = BudgetForm(instance=budget_policy)
    reconciliation_form = ReconciliationForm()
    if request.method == "POST":
        action = request.POST.get("_panel")
        tab = ECONOMICS_ACTION_TABS.get(action, tab)
        back = reverse("nosale_owner_section", kwargs={"section": "economics"}) + "?tab=" + tab
        if action == "import-price":
            form = PriceUploadForm(request.POST, request.FILES)
            if form.is_valid():
                parsed = form.cleaned_data["workbook"]
                with transaction.atomic():
                    revision, created = MarketplacePriceRevision.objects.get_or_create(
                        source_sha256=parsed.digest,
                        defaults=dict(marketplace="wb", effective_date=parsed.effective_date,
                                      rules=parsed.rules),
                    )
                    if created:
                        _audit(request, revision, "Импорт прайса WB (без активации)", created=True)
                messages.success(request, f"Прайс загружен: {len(parsed.rules)} методов, {parsed.package_count} пакетов. Проверьте и активируйте отдельно.")
                return redirect(back)
        elif action == "reconcile-wb-package":
            reconciliation_form = ReconciliationForm(request.POST)
            if reconciliation_form.is_valid():
                with transaction.atomic():
                    observation, created = capture_reconciliation(reconciliation_form.cleaned_data)
                    if created:
                        _audit(request, observation, "Сверка пакета: показатели перенесены владельцем", created=True)
                messages.success(request, "Снимок сверки сохранён." if created else
                                 "Такой снимок уже сохранён; история не изменена.")
                return redirect(back)
        elif action == "review-wb-rate":
            if request.POST.get("confirm_rate_review") != "on":
                return HttpResponseBadRequest("Подтвердите проверку запроса и паузы WB.")
            try:
                release_pending(request.POST.get("observation", ""), audit=lambda row: _audit(
                    request, row, "Владелец проверил незавершённый запрос WB; сохранена защитная пауза"))
            except RateGateUnavailable as error:
                return HttpResponseBadRequest(str(error))
            messages.success(request, "Блокировка наблюдения снята после проверки. Защитная пауза не менее часа сохранена.")
            return redirect(back)
        elif action == "review-wb-write":
            if request.POST.get("confirm_review") != "on":
                return HttpResponseBadRequest("Подтвердите проверку операции в кабинете WB.")
            try:
                review_release(request.POST.get("operation", ""), audit=lambda row: _audit(
                    request, row, "Владелец подтвердил проверку операции WB; требуется новое чтение цен"))
            except JournalBlocked as error:
                return HttpResponseBadRequest(str(error))
            messages.success(request, "Операция проверена владельцем. Успех WB не установлен; будет новое чтение.")
            return redirect(back)
        elif action == "draft-limits":
            limit_form = LimitRevisionForm(request.POST)
            if limit_form.is_valid():
                with transaction.atomic():
                    offer = OwnerTariffOffer.objects.select_for_update().filter(
                        slug=limit_form.cleaned_data["offer"]).first()
                    if not offer:
                        return HttpResponseBadRequest("Тариф не найден.")
                    obj = limit_form.save(commit=False)
                    obj.offer = offer
                    obj.save()
                    _audit(request,obj,"Создан черновик тарифных лимитов",created=True)
                messages.success(request,"Черновик сохранён. Лимиты ещё не действуют.")
                return redirect(back)
        elif action in ("activate-limits","reset-limits"):
            if request.POST.get("confirm_limits") != "on":
                return HttpResponseBadRequest("Подтвердите изменение действующей политики.")
            with transaction.atomic():
                # Same singleton lock as request admission: no new attempt
                # starts while opening evidence and selection are committed.
                if action == "activate-limits":
                    OwnerAPIBudgetPolicy.objects.get_or_create(pk=1)
                    OwnerAPIBudgetPolicy.objects.select_for_update().get(pk=1)
                offer = OwnerTariffOffer.objects.select_for_update().filter(slug=request.POST.get("offer")).first()
                if not offer:
                    return HttpResponseBadRequest("Тариф не найден.")
                if action == "activate-limits":
                    revision = OwnerTariffLimitRevision.objects.filter(
                        offer=offer,pk=request.POST.get("limit_revision") if
                        (request.POST.get("limit_revision","").isascii() and request.POST.get("limit_revision","").isdecimal()
                         and len(request.POST["limit_revision"]) <= 18) else None).first()
                    if not revision:
                        return HttpResponseBadRequest("Версия не найдена.")
                    previous = OwnerTariffLimitSelection.objects.filter(offer=offer).select_related("revision").first()
                    old_cap = previous.revision.monthly_api_kopecks if previous else None
                    new_cap = revision.monthly_api_kopecks
                    # Tariff caps are independent of the global switch.
                    # Plan membership can change; require service-wide evidence.
                    if new_cap is not None and new_cap > 0 and (
                            old_cap is None or old_cap == 0 or new_cap < old_cap):
                        blocker = activation_blocker({"customer": new_cap})
                        if blocker:
                            transaction.set_rollback(True)
                            messages.error(request, blocker)
                            return redirect(back)
                    selected,created = OwnerTariffLimitSelection.objects.update_or_create(
                        offer=offer,defaults={"revision":revision})
                    _audit(request,selected,f"Активирована версия лимитов {revision.pk}",created=created)
                else:
                    selected = OwnerTariffLimitSelection.objects.filter(offer=offer).first()
                    if selected:
                        _audit(request,selected,"Возврат к прежним условиям без лимитов")
                        selected.delete()
            messages.success(request,"Политика изменена; цена подписки и grants не изменены.")
            return redirect(back)
        elif action == "cover-opening":
            if request.POST.get("confirm_opening") != "on":
                return HttpResponseBadRequest("Подтвердите расчётный начальный учёт WB.")
            try:
                with transaction.atomic():
                    result = cover_opening(fingerprint=request.POST.get("opening_fingerprint", ""))
                    _audit(request, OwnerAPIBudgetPolicy.objects.get(pk=1),
                        "Начальный расчётный учёт WB: %s операций, %s коп., %s" %
                        (result["covered_attempts"], result["recoverable_kopecks"], result["fingerprint"]))
            except ValueError:
                messages.error(request, "Начальный учёт не изменён. Проверьте актуальный расчёт и отключённый контроль бюджета.")
                return redirect(reverse("nosale_owner_section", kwargs={"section":"economics"})+"?tab=limits")
            messages.success(request, "Расчётный резерв учтён. Контроль бюджета не включён, фактические списания WB не подтверждены.")
            return redirect(reverse("nosale_owner_section", kwargs={"section":"economics"})+"?tab=limits")
        elif action == "save-budget":
            budget_form = BudgetForm(request.POST,instance=budget_policy)
            if budget_form.is_valid():
                with transaction.atomic():
                    current,_ = OwnerAPIBudgetPolicy.objects.get_or_create(pk=1)
                    current = OwnerAPIBudgetPolicy.objects.select_for_update().get(pk=1)
                    previous_enabled = current.enabled and not current.emergency_stop
                    previous_caps = {scope: getattr(current, scope+"_kopecks")
                                     for scope in ("service","customer","store")}
                    for name in BudgetForm.Meta.fields:
                        if name=="protection_reserve_percent" and name not in request.POST:
                            continue # older form cannot erase an approved reserve
                        setattr(current,name,budget_form.cleaned_data[name])
                    if current.protection_reserve_percent and (not current.enabled or not current.service_kopecks):
                        return HttpResponseBadRequest("Отключите резерв базовых операций явно перед отключением бюджета.")
                    armed = newly_armed_scopes(previous_enabled, previous_caps, current)
                    blocker = activation_blocker(armed) if armed else None
                    if blocker:
                        transaction.set_rollback(True)
                        messages.error(request, blocker)
                        return redirect(back)
                    current.save()
                    _audit(request,current,"Изменена политика бюджета API WB")
                messages.success(request,"Бюджет сохранён. Существующие резервирования не сброшены.")
                return redirect(back)
        elif action == "save-card-refresh":
            metadata_form = CardRefreshForm(request.POST, current_minutes=current_card_minutes)
            if metadata_form.is_valid():
                with transaction.atomic():
                    operations = OwnerOperationsSettings.objects.select_for_update().filter(pk=1).first()
                    if not operations:
                        return HttpResponseBadRequest("Настройки автоматизации не найдены.")
                    old = operations.wb_card_refresh_minutes
                    operations.wb_card_refresh_minutes = metadata_form.cleaned_data["wb_card_refresh_minutes"]
                    operations.save(update_fields=["wb_card_refresh_minutes", "updated_at"])
                    _audit(request, operations, f"Интервал карточек WB: {old} → {operations.wb_card_refresh_minutes} мин.")
                messages.success(request, "Периодичность карточек сохранена. Интервал цен не изменён.")
                return redirect(back)
        elif action == "scenario":
            scenario_form = ScenarioForm(request.POST)
            if scenario_form.is_valid():
                chosen = MarketplacePriceSelection.objects.select_related("revision").filter(
                    marketplace="wb", revision__marketplace="wb",
                    revision__effective_date__lte=timezone.localdate(),
                ).first()
                offer = OwnerTariffOffer.objects.filter(slug="standard").first()
                scenario_result = scenario(
                    chosen.revision.rules if chosen else None, scenario_form.cleaned_data,
                    offer.price_kopeks if offer else None,
                )
                values=scenario_form.cleaned_data
                from .models import StandardTierOffer
                tier_matrix=standard_tier_matrix(chosen.revision.rules if chosen else None,values,
                    StandardTierOffer.objects.filter(tier__in=("s","m","l")),offer.price_kopeks if offer else None)
                if values["price_reads"] and values["stores"]<=MAX_STORES:
                    sizes=[values["products"]]*values["stores"]
                    queue_results=[simulate(sizes,values["price_reads"],signed=profile) for profile in (False,True)]
        elif action == "save-secret":
            secret_form = ServiceSecretForm(request.POST)
            if secret_form.is_valid():
                try:
                    with transaction.atomic():
                        obj, created = store_secret(secret_form.cleaned_data["secret"], secret_form.cleaned_data["service_asid"])
                        _audit(request, obj, "Сервисный секрет WB сохранён зашифрованно; подписание отключено", created=created)
                except (ValueError, ImproperlyConfigured):
                    messages.error(request, "Не удалось безопасно сохранить секрет. Проверьте конфигурацию шифрования.")
                else:
                    messages.success(request, "Секрет сохранён. Включение только после допуска WB.")
                    return redirect(back)
        elif action in ("enable-secret", "disable-secret", "revoke-secret"):
            with transaction.atomic():
                obj = OwnerWBServiceSecret.objects.select_for_update().filter(pk=1).first()
                if not obj:
                    return HttpResponseBadRequest("Секрет не настроен.")
                if action == "enable-secret":
                    if (not obj.encrypted_secret or request.POST.get("confirm_approval") != "on"
                            or request.POST.get("secret_version") != obj.updated_at.isoformat()):
                        return HttpResponseBadRequest("Подтвердите полученный допуск WB для текущей версии секрета.")
                    obj.enabled = True
                    note = "Включено подписание WB после подтверждения допуска владельцем"
                else:
                    obj.enabled = False
                    note = "Подписание WB отключено"
                    if action == "revoke-secret":
                        obj.encrypted_secret = ""
                        obj.service_asid = ""
                        note = "Сервисный секрет WB удалён"
                obj.save(update_fields=["enabled", "encrypted_secret", "service_asid", "updated_at"])
                _audit(request, obj, note)
            messages.success(request, note)
            return redirect(back)
        elif action == "activate-price":
            if request.POST.get("confirm_full") != "on":
                return HttpResponseBadRequest("Подтвердите полноту официального прайса.")
            try:
                revision_id = int(request.POST.get("revision", ""))
            except (ValueError, TypeError):
                return HttpResponseBadRequest("Некорректная версия прайса.")
            revision = MarketplacePriceRevision.objects.filter(
                pk=revision_id, marketplace="wb", effective_date__lte=timezone.localdate()).first()
            if revision is None:
                return HttpResponseBadRequest("Версия не найдена или ещё не действует.")
            with transaction.atomic():
                selected, created = MarketplacePriceSelection.objects.select_for_update().get_or_create(
                    marketplace="wb", defaults={"revision": revision})
                changed = created or selected.revision_id != revision.pk
                if changed:
                    if not created:
                        selected.revision = revision
                        selected.save(update_fields=["revision", "updated_at"])
                    _audit(request, selected, f"Активирована полная версия WB: {revision.source_sha256}", created=created)
            if changed:
                messages.success(request, f"Тарификация WB API от {revision.effective_date:%d.%m.%Y} активирована.")
            else:
                messages.info(request, "Эта версия тарификации WB API уже активна.")
            return redirect(back)
        elif action == "deactivate-price":
            with transaction.atomic():
                selected = MarketplacePriceSelection.objects.select_for_update().filter(marketplace="wb").first()
                if selected:
                    _audit(request, selected, "Прайс отключён. Стоимость неизвестна.")
                    selected.delete()
            if selected:
                messages.success(request, "Тарификация WB API отключена. Стоимость запросов неизвестна.")
            else:
                messages.info(request, "Тарификация WB API уже отключена.")
            return redirect(back)
        else:
            return HttpResponseBadRequest("Неизвестная операция.")

    selected = MarketplacePriceSelection.objects.select_related("revision").filter(marketplace="wb").first()
    revisions = MarketplacePriceRevision.objects.filter(marketplace="wb")[:30]
    preview = None
    try:
        if request.GET.get("preview"):
            preview = MarketplacePriceRevision.objects.filter(pk=int(request.GET["preview"]), marketplace="wb").first()
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Некорректная версия.")
    if preview is None:
        preview = selected.revision if selected else revisions.first()
    registration = OwnerWBServiceSecret.objects.filter(pk=1).values("enabled", "updated_at", "service_asid").first()
    return render(request, "admin/owner_api_economics.html", _context(
        request, active="economics", economics_tabs=ECONOMICS_TABS, economics_tab=tab, form=form, selected=selected, revisions=revisions,
        preview=preview, today=timezone.localdate(), report=usage_report(),
        secret_form=secret_form, wb_registration=registration,
        metadata_form=metadata_form, scenario_form=scenario_form,
        scenario_result=scenario_result, operations=operations,
        card_refresh_label=card_refresh_label(operations.wb_card_refresh_minutes) if operations else "",
        wb_secret_version=registration["updated_at"].isoformat() if registration else "",
        wb_secret_configured=OwnerWBServiceSecret.objects.filter(pk=1).exclude(encrypted_secret="").exists(),
        limit_form=limit_form, budget_form=budget_form, budget_policy=budget_policy,
        budget_report=budget_summary(budget_policy),
        opening_report=opening_preview() if tab == "limits" else None,
        package_projection=projection() if tab == "limits" else None,
        queue_results=queue_results, tier_matrix=tier_matrix,
        reconciliation_form=reconciliation_form,
        wb_package_reconciliations=WBPackageReconciliation.objects.order_by("-created_at", "-pk")[:30],
        limit_revisions=OwnerTariffLimitRevision.objects.select_related("offer").order_by("-pk")[:30],
        active_limits=OwnerTariffLimitSelection.objects.select_related("offer","revision"),
        wb_write_holds=WBWriteJournal.objects.order_by("created_at")[:50],
        wb_write_hold_count=WBWriteJournal.objects.count(),
        wb_rate_holds=WBRateWindow.objects.filter(pending_request__isnull=False).values(
            "pending_request", "pending_since", "pending_customer_id", "pending_store_id"
        ).order_by("pending_since", "pending_request").distinct()[:50],
        wb_rate_hold_count=WBRateWindow.objects.filter(pending_request__isnull=False).values(
            "pending_request").distinct().count(),
    ))
