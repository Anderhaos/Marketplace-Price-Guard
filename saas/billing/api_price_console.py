"""Owner price catalogue: import is separate from activating a complete price list."""
from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.decorators.debug import sensitive_post_parameters
from django.core.exceptions import ImproperlyConfigured
from .api_usage import usage_report
from .wb_service_secret import ServiceSecretForm, store_secret
from .models import OwnerWBServiceSecret, OwnerOperationsSettings, OwnerTariffOffer
from .api_scenario import CardRefreshForm, ScenarioForm, scenario

from .api_pricing import MAX_UPLOAD, PriceListError, match_rule, parse_wb_price_list
from .models import MarketplacePriceRevision, MarketplacePriceSelection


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

    form = PriceUploadForm()
    secret_form = ServiceSecretForm()
    operations = OwnerOperationsSettings.runtime()
    metadata_form = CardRefreshForm(initial={
        "wb_card_refresh_minutes": operations.wb_card_refresh_minutes if operations else 0,
    })
    scenario_form = ScenarioForm()
    scenario_result = None
    if request.method == "POST":
        action = request.POST.get("_panel")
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
                return redirect("nosale_owner_section", section="economics")
        elif action == "save-card-refresh":
            metadata_form = CardRefreshForm(request.POST)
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
                return redirect("nosale_owner_section", section="economics")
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
                    return redirect("nosale_owner_section", section="economics")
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
            return redirect("nosale_owner_section", section="economics")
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
                selected, created = MarketplacePriceSelection.objects.update_or_create(
                    marketplace="wb", defaults={"revision": revision})
                _audit(request, selected, f"Активирована полная версия WB: {revision.source_sha256}", created=created)
            messages.success(request, "Версия прайса активирована. История сохранена.")
            return redirect("nosale_owner_section", section="economics")
        elif action == "deactivate-price":
            with transaction.atomic():
                selected = MarketplacePriceSelection.objects.select_for_update().filter(marketplace="wb").first()
                if selected:
                    _audit(request, selected, "Прайс отключён. Стоимость неизвестна.")
                    selected.delete()
            return redirect("nosale_owner_section", section="economics")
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
        request, active="economics", form=form, selected=selected, revisions=revisions,
        preview=preview, today=timezone.localdate(), report=usage_report(),
        secret_form=secret_form, wb_registration=registration,
        metadata_form=metadata_form, scenario_form=scenario_form,
        scenario_result=scenario_result, operations=operations,
        wb_secret_version=registration["updated_at"].isoformat() if registration else "",
        wb_secret_configured=OwnerWBServiceSecret.objects.filter(pk=1).exclude(encrypted_secret="").exists(),
    ))
