"""WB registration credential, independent of seller JWTs."""
import base64
import binascii
import json
import re

from django import forms
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.views.decorators.debug import sensitive_variables

from guard.crypto import decrypt_token, encrypt_token
from .api_usage import WB_BASES, current_scope, db_alias
from .models import OwnerWBServiceSecret


class SecretUnavailable(RuntimeError):
    pass


def _valid_secret(value):
    return bool(isinstance(value, str) and 1 <= len(value) <= 4096
                and all(33 <= ord(c) <= 126 for c in value))


class ServiceSecretForm(forms.Form):
    secret = forms.CharField(label="Новый сервисный секрет WB", max_length=4096,
                             widget=forms.PasswordInput(render_value=False), strip=False)
    service_asid = forms.CharField(label="ID сервиса в Каталоге (если выдан)", required=False,
                                   max_length=64)

    def clean_secret(self):
        value = self.cleaned_data["secret"]
        if not _valid_secret(value):
            raise forms.ValidationError("Секрет содержит недопустимые символы HTTP-заголовка.")
        return value

    def clean_service_asid(self):
        value = self.cleaned_data["service_asid"]
        if value and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise forms.ValidationError("Некорректный ID сервиса.")
        return value


@sensitive_variables("secret")
def store_secret(secret, asid):
    if not _valid_secret(secret):
        raise ValueError("Invalid WB secret")
    if asid and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", asid):
        raise ValueError("Invalid WB service id")
    return OwnerWBServiceSecret.objects.update_or_create(pk=1, defaults={
        "encrypted_secret": encrypt_token(secret), "service_asid": asid, "enabled": False,
    })


@sensitive_variables("seller_token", "secret")
def header_for(base, seller_token, *, scope=None):
    """Only supported WB origins; rotation disables signing until owner confirmation.

    Every SaaS caller binds scope. Unbound mocked transport fixtures alone
    may opt out. Service tokens must belong to NoSale.
    """
    if current_scope(scope) is None:
        if settings.MARKETPLACE_API_REQUIRE_SCOPE:
            raise SecretUnavailable("Missing server-side request scope")
        return {}
    if base not in WB_BASES:
        raise SecretUnavailable("Unapproved WB host")
    try:
        config = OwnerWBServiceSecret.objects.using(db_alias()).filter(pk=1).first()
        from guard.wb import get_token_type
        kind = get_token_type(seller_token)
        if kind == "service":
            part = seller_token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            if (not config or not config.enabled or not config.service_asid
                    or not isinstance(claims, dict)
                    or claims.get("for") != "asid:" + config.service_asid):
                raise SecretUnavailable("Service token requires enabled registration and matching NoSale ASID")
        if not config or not config.enabled:
            return {}
        if kind not in ("base", "service"):
            raise SecretUnavailable("Unsupported WB token class for registered service")
        secret = decrypt_token(config.encrypted_secret)
        if not _valid_secret(secret):
            raise SecretUnavailable("Invalid configured WB secret")
        return {"X-Client-Secret": secret}
    except SecretUnavailable:
        raise
    except (DatabaseError, ValueError, TypeError, IndexError, KeyError, binascii.Error,
            ImproperlyConfigured):
        raise SecretUnavailable("WB registration credential unavailable") from None
