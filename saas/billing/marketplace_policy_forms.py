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
    enabled = forms.BooleanField(required=False,label="Контролировать бюджет WB")
    emergency_stop = forms.BooleanField(required=False,label="Остановить платные и неизвестные запросы WB")
    confirm = forms.BooleanField(label="Подтверждаю последствия для актуальности защиты")

    class Meta:
        model = OwnerAPIBudgetPolicy
        fields = ["enabled","emergency_stop","service_kopecks","customer_kopecks","store_kopecks","warning_percent"]
