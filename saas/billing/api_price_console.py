"""Owner price catalogue: import is separate from activating a complete price list."""
from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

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


@require_http_methods(["GET", "POST"])
def price_catalog(request):
    # Also enforce here, independently of the admin.site wrapper.
    if not (request.user.is_active and request.user.is_superuser):
        return HttpResponseForbidden()
    from .owner_console import _audit, _context

    form = PriceUploadForm()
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
    return render(request, "admin/owner_api_economics.html", _context(
        request, active="economics", form=form, selected=selected, revisions=revisions,
        preview=preview, today=timezone.localdate(),
    ))
