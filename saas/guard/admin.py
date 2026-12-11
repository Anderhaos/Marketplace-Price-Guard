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


from .models import WBPriorityAllocation
from .wb_priority import FAST_INTERVALS, estimate_extension
from decimal import Decimal

class WBPriorityAllocationForm(market_forms.ModelForm):
    confirm = market_forms.BooleanField(label="Подтверждаю выделение / изменение согласованного расширения",required=False)
    surcharge_rub=market_forms.DecimalField(label="Согласованная доплата, ₽/мес.",help_text="Сохраните выключенным для расчёта. Включайте только после согласования условий. Здесь не создаётся банковская операция.",min_value=Decimal("1"),max_value=Decimal("100000"),max_digits=8,decimal_places=2)
    class Meta:
        model=WBPriorityAllocation
        fields=("account","grant","enabled","max_products","min_minutes","approval_ref")
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        if self.instance.pk:
            self.fields["surcharge_rub"].initial=Decimal(self.instance.monthly_surcharge_kopecks)/100
    def clean(self):
        data=super().clean()
        account=data.get("account") or (self.instance.account if self.instance.pk else None)
        grant=data.get("grant")
        if account and (account.marketplace!="wb" or not account.external_store_identity):
            self.add_error("account","Нужен подтверждённый кабинет WB.")
        if grant and account and (grant.user_id!=account.user_id or grant.source!="payment" or grant.plan!="standard" or grant.revoked_at):
            self.add_error("grant","Нужен неопозванный оплаченный Standard этого продавца.")
        if data.get("min_minutes") not in FAST_INTERVALS:
            self.add_error("min_minutes","Выберите допустимый интервал: "+", ".join(map(str,FAST_INTERVALS)))
        if data.get("enabled") and not data.get("confirm"):
            self.add_error("confirm","Подтвердите условия. Это выделение доступа, не банковское списание.")
        return data
    def save(self,commit=True):
        obj=super().save(commit=False)
        obj.monthly_surcharge_kopecks=int(self.cleaned_data["surcharge_rub"]*100)
        if commit:
            obj.save()
        return obj

@admin.register(WBPriorityAllocation)
class WBPriorityAllocationAdmin(admin.ModelAdmin):
    form=WBPriorityAllocationForm
    list_display=("account","enabled","max_products","min_minutes","monthly_surcharge_kopecks","updated_at")
    fields=("account","grant","enabled","max_products","min_minutes","surcharge_rub","approval_ref","api_estimate","confirm","updated_at")
    readonly_fields=("updated_at","api_estimate")
    def get_readonly_fields(self,request,obj=None):
        return ("account","updated_at","api_estimate") if obj else self.readonly_fields
    @admin.display(description="Модель дополнительных чтений (внутренняя)")
    def api_estimate(self,obj):
        result=estimate_extension(obj) if obj and obj.pk else None
        if not result:
            return "После сохранения условий и выбора прайса WB"
        return (f"Пакетная оценка {result['pooled_rub']} ₽/30 дней; "
                f"консервативный резерв {result['grouped_reserve_rub']} ₽ "
                f"при {result['calls']} сгруппированных вызовах. Без записей и повторов, не счёт WB.")
    def has_module_permission(self,request):
        return request.user.is_active and request.user.is_superuser
    def has_view_permission(self,request,obj=None):
        return self.has_module_permission(request)
    def has_add_permission(self,request):
        return self.has_module_permission(request)
    def has_change_permission(self,request,obj=None):
        return self.has_module_permission(request)
    def has_delete_permission(self,request,obj=None):
        return False
    def save_model(self,request,obj,form,change):
        with market_transaction.atomic():
            account=GuardAccount.objects.select_for_update().get(pk=obj.account_id)
            obj.provider_identity=account.external_store_identity or ""
            super().save_model(request,obj,form,change)
