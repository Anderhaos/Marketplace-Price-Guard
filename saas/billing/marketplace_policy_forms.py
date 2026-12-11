from django import forms
from .models import OwnerTariffLimitRevision, OwnerAPIBudgetPolicy


class LimitRevisionForm(forms.ModelForm):
    offer = forms.ChoiceField(choices=[("standard","Standard"),("smart","Smart (скрыт)")],label="Тариф")
    max_stores = forms.IntegerField(required=False,min_value=1,max_value=100000,label="Подключённых магазинов на клиента")
    max_products = forms.IntegerField(required=False,min_value=1,max_value=10000000,label="Активных товаров суммарно")
    min_price_minutes = forms.IntegerField(required=False,min_value=5,max_value=1440,label="Минимальный интервал цен, мин.")
    min_promotion_minutes = forms.IntegerField(required=False,min_value=15,max_value=10080,label="Минимальный интервал акций, мин.")
    monthly_api_kopecks = forms.IntegerField(required=False,min_value=0,max_value=10**12,label="Лимит WB API на клиента, коп./месяц")

    class Meta:
        model = OwnerTariffLimitRevision
        fields = ["max_stores","max_products","min_price_minutes","min_promotion_minutes","monthly_api_kopecks"]

class BudgetForm(forms.ModelForm):
    service_kopecks = forms.IntegerField(required=False,min_value=0,max_value=10**12,label="Сервис: коп./месяц")
    customer_kopecks = forms.IntegerField(required=False,min_value=0,max_value=10**12,label="Каждый клиент: коп./месяц")
    store_kopecks = forms.IntegerField(required=False,min_value=0,max_value=10**12,label="Каждый магазин: коп./месяц")
    warning_percent = forms.IntegerField(min_value=1,max_value=100,label="Порог предупреждения, %")
    protection_reserve_percent = forms.IntegerField(required=False,min_value=0,max_value=100,label="Неприкосновенный остаток для базовых операций, %",help_text="0 — выключено. 100 — только базовые платные операции. Требует общего денежного лимита.")
    enabled = forms.BooleanField(required=False,label="Контролировать бюджет WB")
    emergency_stop = forms.BooleanField(required=False,label="Остановить платные и неизвестные запросы WB")
    confirm = forms.BooleanField(label="Подтверждаю последствия для актуальности защиты")

    class Meta:
        model = OwnerAPIBudgetPolicy
        fields = ["enabled","emergency_stop","service_kopecks","customer_kopecks","store_kopecks","warning_percent","protection_reserve_percent"]

    def clean(self):
        data=super().clean()
        percent=data.get("protection_reserve_percent")
        if percent is None:
            percent=self.instance.protection_reserve_percent
        data["protection_reserve_percent"]=percent
        if percent and (not data.get("enabled") or not data.get("service_kopecks")):
            self.add_error("protection_reserve_percent","Для резерва включите контроль и задайте положительный бюджет сервиса.")
        return data
