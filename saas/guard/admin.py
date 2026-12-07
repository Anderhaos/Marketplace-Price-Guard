from django.contrib import admin
from .models import AssistantAIRequest, GuardAccount, GuardEvent, Product, Upload


@admin.register(GuardAccount)
class GuardAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "name", "marketplace", "enabled", "token_hint", "interval_minutes", "last_check_at")
    list_filter = ("enabled",)
    readonly_fields = ("external_store_identity", "token_ciphertext", "token_hint", "last_check_at", "last_error", "lock_until", "next_check_at")
    search_fields = ("user__email", "user__username")


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("account", "nm_id", "vendor_code", "current_discount", "checked_at")
    search_fields = ("vendor_code", "nm_id", "account__user__email")


@admin.register(Upload)
class UploadAdmin(admin.ModelAdmin):
    list_display = ("account", "upload_id", "status", "created_at", "checked_at")
    readonly_fields = ("account", "upload_id", "status", "product_ids", "created_at", "checked_at", "details")


@admin.register(GuardEvent)
class GuardEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "account", "kind", "nm_id", "message")
    readonly_fields = ("account", "created_at", "kind", "nm_id", "message")


@admin.register(AssistantAIRequest)
class SmartAIUsageAdmin(admin.ModelAdmin):
    """Read-only audit of provider calls: never store prompts or token secrets."""
    list_display = ("created_at", "user", "account", "source", "status",
                    "model_id", "reserved_rub", "input_tokens", "output_tokens")
    list_filter = ("source", "status", "model_id")
    search_fields = ("user__email", "account__name")
    ordering = ("-created_at",)
    readonly_fields = ("user", "account", "created_at", "source", "status",
                       "model_id", "reserved_rub", "input_tokens", "output_tokens")
    list_per_page = 40

    @admin.display(description="Зарезервировано, ₽")
    def reserved_rub(self, obj):
        return f"{obj.reserved_kopeks / 100:.2f}"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_module_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)


# Global WBCON configuration is owner-only. Existing secret is never rendered.
from django import forms as market_forms
from django.db import transaction as market_transaction
from django.views.decorators.debug import sensitive_variables as market_sensitive_variables, sensitive_post_parameters as market_sensitive_post
from django.utils.decorators import method_decorator as market_method_decorator
from guard.models import MarketPriceSettings
from guard.crypto import encrypt_token

class MarketPriceSettingsForm(market_forms.ModelForm):
    api_key = market_forms.CharField(label="Новый ключ WBCON 500WB", required=False,
        max_length=512, widget=market_forms.PasswordInput(render_value=False))
    class Meta:
        model = MarketPriceSettings
        fields = ("enabled", "licence_confirmed", "daily_limit")
    def clean(self):
        data = super().clean()
        key = data.get("api_key") or ""
        if key and (not key.isascii() or any(c.isspace() or not 33<=ord(c)<=126 for c in key)):
            self.add_error("api_key", "Недопустимый формат ключа.")
        if data.get("enabled") and (not data.get("licence_confirmed") or not (key or self.instance.encrypted_key)):
            raise market_forms.ValidationError("Для включения нужны ключ 500WB и подтверждённое право коммерческого использования.")
        return data
    @market_sensitive_variables("obj")
    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.pk = 1
        if self.cleaned_data.get("api_key"):
            obj.encrypted_key = encrypt_token(self.cleaned_data["api_key"])
        if commit:
            obj.save()
        return obj

@admin.register(MarketPriceSettings)
class MarketPriceSettingsAdmin(admin.ModelAdmin):
    form = MarketPriceSettingsForm
    fields = ("enabled", "licence_confirmed", "daily_limit", "api_key", "last_status", "quota_used", "next_request_at")
    readonly_fields = ("last_status", "quota_used", "next_request_at")
    list_display = ("id", "enabled", "last_status", "quota_used")
    @market_method_decorator(market_sensitive_post("api_key"))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)
    def save_model(self, request, obj, form, change):
        # Do not overwrite concurrent request counters or cooldown with stale admin form state.
        with market_transaction.atomic():
            current = MarketPriceSettings.objects.select_for_update().filter(pk=1).first()
            if current is None:
                obj.save(force_insert=True)
            else:
                fields = ["enabled", "licence_confirmed", "daily_limit", "updated_at"]
                if form.cleaned_data.get("api_key"):
                    fields.append("encrypted_key")
                obj.save(update_fields=fields)
    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser
    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)
    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)
    def has_add_permission(self, request):
        return self.has_module_permission(request) and not MarketPriceSettings.objects.exists()
    def has_delete_permission(self, request, obj=None):
        return False
