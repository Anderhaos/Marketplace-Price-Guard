from django import forms
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.models import User
from django.core.validators import validate_email

from .models import GuardAccount


class DefaultDiscountForm(forms.Form):
    default_allowed_discount = forms.IntegerField(label="Максимальная скидка для всех товаров, %", min_value=0, max_value=99)


class EmailLoginForm(AuthenticationForm):
    username = forms.EmailField(label="Email", max_length=254)

    def clean_username(self):
        return self.cleaned_data["username"].strip().lower()


class RegistrationForm(UserCreationForm):
    email = forms.EmailField(label="Email", max_length=254)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .legal_acceptance import add_signup_fields
        add_signup_fields(self)

    class Meta:
        model = User
        fields = ("email", "password1", "password2")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        validate_email(email)
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Этот email уже зарегистрирован.")
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data["email"]
        user.username = user.email
        user.is_active = False
        if commit:
            user.save()
            GuardAccount.objects.create(user=user,interval_minutes=60)
        return user


class AccountSettingsForm(forms.ModelForm):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        from .wb_priority import base_choices,interval_label
        allowed=base_choices(self.instance) if self.instance.pk else [30,60,120,180,360,720,1440]
        choices=[(n,interval_label(n)) for n in allowed]
        if self.instance.interval_minutes not in allowed:
            choices.insert(0,(self.instance.interval_minutes, f"{self.instance.interval_minutes} мин. (текущая)"))
        self.fields["interval_minutes"].widget=forms.Select(choices=choices)
        self.fields["interval_minutes"].label="Общая частота проверки"
    class Meta:
        model = GuardAccount
        fields = ("interval_minutes", "max_fixes")
        labels = {
            "interval_minutes": "Интервал проверки, минут",
            "max_fixes": "Максимум товаров за проверку",
        }


class StoreCreateForm(forms.Form):
    name = forms.CharField(
        max_length=90, min_length=2, label="Название магазина",
        widget=forms.TextInput(attrs={"placeholder": "Например, Магазин WB №2"}),
    )

    def clean_name(self):
        return self.cleaned_data["name"].strip()


class TokenForm(forms.Form):
    token = forms.CharField(
        label="Новый API-токен Wildberries",
        widget=forms.Textarea(attrs={"rows": 4, "placeholder": "Вставьте сюда полный токен Wildberries"}),
    )


class ProductRuleForm(forms.Form):
    allowed_discount = forms.IntegerField(label="Индивидуальный предел скидки, %", min_value=0, max_value=99, required=False)
