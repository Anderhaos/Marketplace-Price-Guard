"""Ozon seller onboarding and read-only inventory. Isolated from WB writes."""
from decimal import Decimal
import re

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST
from django.core.paginator import Paginator

from billing.access import has_active_access
from .models import GuardAccount, OzonProduct
from .ozon import OzonAPIError, OzonClient, seal_ozon_credentials
from .stores import SESSION_KEY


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
        return value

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


@login_required
def ozon_dashboard(request):
    if request.user.is_superuser:
        return redirect("/admin/")
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    account = None if request.GET.get("connect") == "1" else _selected_ozon(request)
    stores = GuardAccount.objects.filter(user=request.user, marketplace="ozon").order_by("id")
    products = OzonProduct.objects.none()
    total, below_floor, unset_count = 0, 0, 0
    if account:
        products = OzonProduct.objects.filter(account=account, active=True)
        total = products.count()
        unset_count = products.filter(protected_floor__isnull=True).count()
        below_floor = products.filter(
            protected_floor__isnull=False, marketing_price__isnull=False,
        ).filter(marketing_price__lt=F("protected_floor")).count()
    q = request.GET.get("q", "").strip()[:80]
    if q and account:
        filt = Q(offer_id__icontains=q) | Q(title__icontains=q)
        if q.isdecimal():
            filt |= Q(product_id=int(q))
        products = products.filter(filt)
    filter_name = request.GET.get("filter", "all")
    if filter_name == "below":
        products = products.filter(protected_floor__isnull=False, marketing_price__lt=F("protected_floor"))
    elif filter_name == "unset":
        products = products.filter(protected_floor__isnull=True)
    else:
        filter_name = "all"
    sort_name = request.GET.get("sort", "default")
    ordering = {"price": ("seller_price", "product_id"), "name": ("title", "product_id")}.get(sort_name, ("offer_id", "product_id"))
    page = Paginator(products.order_by(*ordering), 50).get_page(request.GET.get("page"))
    return render(request, "guard/ozon.html", {
        "account": account, "stores": stores, "page": page,
        "total": total, "below_floor": below_floor, "unset_count": unset_count,
        "filter_name": filter_name, "sort_name": sort_name, "q": q,
        "ozon_connect_available": getattr(settings, "SAAS_OZON_NETWORK_ENABLED", False),
        "ozon_monitoring_allowed": bool(account and has_active_access(request.user.pk)),
        "new_form": OzonConnectForm(initial={"name": "Магазин Ozon"}),
    })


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
    # Probe is read-only. Never store an unverified key or alter a seller's data.
    try:
        OzonClient(fields["client_id"], fields["api_key"]).validate()
    except (OzonAPIError, ValueError) as error:
        # Never output provider raw responses or API keys to the browser.
        messages.error(request, "Ozon не подтвердил ключ. Проверьте Client ID и права чтения товаров.")
        return redirect(failure_target)
    ciphertext = seal_ozon_credentials(fields["client_id"], fields["api_key"])
    with transaction.atomic():
        if account is None:
            account = GuardAccount.objects.create(
                user=request.user, marketplace="ozon", name=fields["name"],
            )
        account = GuardAccount.objects.select_for_update().get(
            pk=account.pk, user=request.user, marketplace="ozon",
        )
        account.name = fields["name"]
        account.token_ciphertext = ciphertext
        account.token_hint = "подключён"
        account.enabled = False  # Never arm WB discount writes on Ozon.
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
    item.protected_floor = floor
    item.save(update_fields=["protected_floor"])
    messages.success(request, "Порог сохранён локально. Цены на Ozon не изменялись.")
    return redirect("ozon_dashboard")
