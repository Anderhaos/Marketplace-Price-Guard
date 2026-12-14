"""Owner-only append-only evidence entry, using existing admin authorization."""
from django import forms
from django.contrib import admin
from .models import StandardReleaseReceipt
from .release_receipts import CRITERIA


class ReceiptForm(forms.ModelForm):
    criterion = forms.ChoiceField(label="Критерий", choices=list(CRITERIA.items()))
    observed_on = forms.DateField(label="Дата фактической проверки",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    source = forms.URLField(label="Комментарий с доказательством", max_length=240,
        help_text="Обезличенный комментарий приёмки в GitHub NoSale, не секреты или чек клиента.")
    confirm = forms.BooleanField(label="Подтверждаю, что прочитал доказательство "
        "и оно относится к текущей конфигурации (или явно отзываю его). "
        "Это не автоматическая проверка, независимое ревью или разрешение продаж.")

    class Meta:
        model = StandardReleaseReceipt
        fields = ("criterion", "verdict", "observed_on", "source")


@admin.register(StandardReleaseReceipt)
class ReleaseReceiptAdmin(admin.ModelAdmin):
    form = ReceiptForm
    actions = None
    list_display = ("criterion", "verdict", "observed_on", "created_at")
    list_filter = ("criterion", "verdict")
    readonly_fields = ("scope", "recorded_by", "created_at")

    def has_module_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_fields(self, request, obj=None):
        if obj:
            return ("criterion", "verdict", "observed_on", "source", "scope", "recorded_by", "created_at")
        return ("criterion", "verdict", "observed_on", "source", "confirm")

    def get_readonly_fields(self, request, obj=None):
        return self.get_fields(request, obj) if obj else ()

    def save_model(self, request, obj, form, change):
        obj.recorded_by = request.user
        super().save_model(request, obj, form, change)
