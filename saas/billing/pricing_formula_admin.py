"""Owner-only draft versions and preview inside the existing admin site."""
from decimal import Decimal
from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.http import HttpResponseForbidden, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from .models import PricingFormulaRevision, OwnerTariffOffer
from .pricing_formula import (BPS, PLANS, validate_policy, preview, selected_price,
                              customer_workload, card_interval, calculate)
from .resource_forecast import standard_forecast
from .frequency_forecast import compare as compare_frequency


def coefficient(value):
    number = Decimal(value)
    if not number.is_finite() or not 1 <= number <= 100 or number*BPS != int(number*BPS):
        raise ValueError("Invalid coefficient")
    return int(number*BPS)


def text_rows(value):
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if not 1 <= len(lines) <= 100:
        raise ValueError("Invalid number of rows")
    pairs = []
    for line in lines:
        left, right = line.split("=")
        pairs.append((left.strip(), coefficient(right.strip().replace(",", "."))))
    return pairs


def coeff_label(value):
    return format(Decimal(value)/BPS, "f")


def plan_text(value):
    return "\n".join(f"{k}={coeff_label(v)}" for k,v in value.items())


def band_text(value):
    return "\n".join(f'{v["min_products"]}={coeff_label(v["multiplier_bps"])}' for v in value)


class PricingFormulaForm(forms.ModelForm):
    base_rub = forms.DecimalField(label="Базовая стоимость, ₽", min_value=1, max_value=100000,
                                  max_digits=8, decimal_places=2)
    plans = forms.CharField(label="Коэффициенты пакетов", max_length=400,
        widget=forms.Textarea(attrs={"rows":4}),
        help_text="Одна строка пакет=коэффициент. Например standard=1. Допустимы standard, pro, smart, enterprise. Не включает продажи.")
    bands = forms.CharField(label="Шкала масштаба", max_length=4000,
        widget=forms.Textarea(attrs={"rows":5}),
        help_text="Нижний порог товаров=коэффициент. 0=1 включает начальный диапазон; 101, 501, 1001, 5001 — следующие ступени. Предложенные коэффициенты — черновик. Последняя ступень действует до следующего заданного порога.")
    markup = forms.DecimalField(label="Коэффициент резерва рентабельности WB (внутренний)", min_value=1, max_value=100,
                                max_digits=7, decimal_places=4)
    tolerance_percent = forms.IntegerField(label="Допустимое превышение оплаченного объёма, %", min_value=0, max_value=100)

    class Meta:
        model = PricingFormulaRevision
        fields = ("tolerance_percent",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        last = PricingFormulaRevision.objects.first()
        if last:
            initial = dict(base_rub=Decimal(last.base_kopecks)/100,
                plans=plan_text(last.plan_coefficients), bands=band_text(last.scale_bands),
                markup=Decimal(last.expense_markup_bps)/BPS, tolerance_percent=last.tolerance_percent)
        else:
            base = OwnerTariffOffer.objects.filter(slug="standard").values_list("price_kopeks",flat=True).first()
            initial = dict(base_rub=Decimal(base)/100 if base else None,
                plans="standard=1", bands="0=1\n101=1.5\n501=2\n1001=4\n5001=6", markup=Decimal("1.5"), tolerance_percent=15)
        for key,value in initial.items():
            if self.initial.get(key) is None:
                self.initial[key] = value

    def clean(self):
        data = super().clean()
        if not {"base_rub","plans","bands","markup","tolerance_percent"} <= set(data):
            return data
        try:
            plans = text_rows(data["plans"])
            bands = text_rows(data["bands"])
            if len(dict(plans)) != len(plans):
                raise ValueError("Duplicate plan")
            scale = [{"min_products":int(k), "multiplier_bps":v} for k,v in bands]
            self.instance.base_kopecks = int(data["base_rub"]*100)
            self.instance.plan_coefficients = dict(plans)
            self.instance.scale_bands = scale
            self.instance.expense_markup_bps = coefficient(data["markup"])
            self.instance.tolerance_percent = data["tolerance_percent"]
            validate_policy(self.instance)
        except (ValueError, ArithmeticError):
            raise forms.ValidationError("Проверьте строки коэффициентов: ключ=число без повторов.")
        return data


class PreviewForm(forms.Form):
    customer_id = forms.IntegerField(label="ID клиента (необязательно)", min_value=1, max_value=2**63-1,
        required=False, help_text="По ID из списка пользователей. Каталог определяется автоматически; нет запросов WB.")
    plan = forms.ChoiceField(label="Пакет")
    scenario_minutes = forms.TypedChoiceField(label="Интервал модельного каталога",
        choices=[(n,f"{n} мин.") for n in (10,30,60,120,180,360,720,1440)],
        coerce=int, required=False, empty_value=60, initial=60,
        help_text="Модельная нагрузка; не разрешение на продажу или изменение частоты.")
    store_id = forms.IntegerField(label="Магазин WB для сравнения (необязательно)",
        min_value=1, max_value=2**63-1, required=False,
        help_text="Без ID используется первый подключённый магазин выбранного клиента.")
    def __init__(self,*args,policy,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["plan"].choices = [(p,p.title()) for p in PLANS if p in policy.plan_coefficients]


def rubles(value):
    return "Неизвестно" if value is None else f"{Decimal(value)/100:.2f} ₽"


@admin.register(PricingFormulaRevision)
class PricingFormulaRevisionAdmin(admin.ModelAdmin):
    form = PricingFormulaForm
    list_display = ("id","base_display","markup_display","tolerance_percent","created_at","preview_link")
    readonly_fields = ("base_display","plans_display","bands_display","markup_display","tolerance_percent","created_at","preview_link")
    actions = None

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
        return self.readonly_fields if obj else ("base_rub","plans","bands","markup","tolerance_percent")
    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields if obj else ()

    @admin.display(description="База")
    def base_display(self,obj):
        return rubles(obj.base_kopecks)
    @admin.display(description="Пакеты")
    def plans_display(self,obj):
        return plan_text(obj.plan_coefficients)
    @admin.display(description="Масштаб")
    def bands_display(self,obj):
        return band_text(obj.scale_bands)
    @admin.display(description="Резерв WB × (внутренний)")
    def markup_display(self,obj):
        return coeff_label(obj.expense_markup_bps)
    @admin.display(description="Расчёт")
    def preview_link(self,obj):
        return format_html('<a href="{}">Предпросмотр</a>',
            reverse("admin:billing_pricing_formula_preview",args=[obj.pk]))

    def get_urls(self):
        return [path("preview/<int:revision_id>/",
            self.admin_site.admin_view(self.preview_view),name="billing_pricing_formula_preview")] + super().get_urls()

    def preview_view(self,request,revision_id):
        if not self.has_module_permission(request):
            return HttpResponseForbidden()
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        policy = get_object_or_404(PricingFormulaRevision,pk=revision_id)
        form = PreviewForm(request.GET or {"plan":"standard"},policy=policy)
        price = selected_price()
        rows = []
        actual = None
        forecast = None
        frequency = None
        scenario_minutes = 60
        error = ""
        if form.is_valid():
            plan=form.cleaned_data["plan"]
            scenario_minutes=form.cleaned_data["scenario_minutes"]
            for count in (100,500,1000,5000,10000):
                rows.append(dict(label=f"{count} товаров / 1 магазин WB", **preview(policy,plan=plan,
                    products=count,workloads=[(count,scenario_minutes,card_interval(scenario_minutes))],revision=price)))
            user_id=form.cleaned_data.get("customer_id")
            if user_id:
                workload=customer_workload(user_id, wb_only=plan == "standard")
                if workload is None:
                    error="Нет подтверждённого полного каталога клиента. Расчёт недоступен."
                else:
                    actual=dict(label=f"Клиент №{user_id}",**preview(policy,plan=plan,
                        products=workload["products"],workloads=workload["wb"],revision=price,
                        unsupported=workload["unsupported"]))
                    if plan == "standard":
                        forecast = standard_forecast(workload, price)
                        for key in ("known_kopecks","planned_kopecks","observed_kopecks","shadow_kopecks","hard_reserve_kopecks"):
                            forecast[key+"_rub"] = rubles(forecast[key])
                        forecast["planned_total_rub"] = rubles(calculate(policy, plan=plan,
                            products=workload["products"],
                            resource_costs=(forecast["planned_kopecks"],)).total_kopecks)
                        subtotal = calculate(policy,plan=plan,products=workload["products"],
                                             resource_costs=(forecast["known_kopecks"],))
                        forecast["partial_rub"] = rubles(subtotal.total_kopecks)
                        if forecast["full_cost_kopecks"] is not None:
                            actual["total_kopecks"] = subtotal.total_kopecks
                            forecast["cost_target_rub"] = rubles(subtotal.resource_kopecks)
                            forecast["after_wb_rub"] = rubles(subtotal.total_kopecks - forecast["full_cost_kopecks"])
                        frequency = compare_frequency(policy, workload, price,
                            store_id=form.cleaned_data.get("store_id"))
                        frequency["customer_id"] = user_id
                        for row in frequency["rows"]:
                            for key in ("planned_kopecks","known_kopecks","partial_kopecks","delta_kopecks"):
                                row[key+"_rub"] = rubles(row[key])
                        for package in forecast["packages"]:
                            package["cost_rub"] = rubles(package["cost_kopecks"])
        for row in rows+([actual] if actual else []):
            for key in ("service_kopecks","read_cost_kopecks","partial_kopecks","total_kopecks"):
                row[key+"_rub"]=rubles(row[key])
        context={**self.admin_site.each_context(request),"title":"Предпросмотр формулы (черновик)",
                 "policy":policy,"opts":self.model._meta,"form":form,"price":price,
                 "rows":rows,"actual":actual,"forecast":forecast,"frequency":frequency,
                 "scenario_minutes":scenario_minutes,"error":error}
        return TemplateResponse(request,"admin/pricing_formula_preview.html",context)
