"""Explicit acceptance recorded in the same transaction as account creation."""
from django import forms
from portal.legal_versions import LEGAL_EDITION
from .models import LegalAcceptance


def add_signup_fields(form):
    form.fields["accept_offer"] = forms.BooleanField(label="Принимаю условия публичной оферты", required=True)
    form.fields["accept_data"] = forms.BooleanField(label="Даю отдельное согласие на обработку персональных данных", required=True)
    form.fields["legal_edition"] = forms.CharField(widget=forms.HiddenInput, initial=LEGAL_EDITION, required=True)
    if form.is_bound and form.data.get("legal_edition") != LEGAL_EDITION:
        # Keep the new edition visible on the retry rather than preserving an old hidden value.
        data = form.data.copy()
        data["legal_edition"] = LEGAL_EDITION
        data.pop("accept_offer", None)
        data.pop("accept_data", None)
        form.data = data


def record_signup_acceptances(user, form):
    if not (form.cleaned_data.get("accept_offer") and form.cleaned_data.get("accept_data")
            and form.cleaned_data.get("legal_edition") == LEGAL_EDITION):
        raise ValueError("Explicit current legal acceptance required")
    LegalAcceptance.objects.bulk_create([
        LegalAcceptance(user=user, kind="offer", edition=LEGAL_EDITION),
        LegalAcceptance(user=user, kind="personal_data", edition=LEGAL_EDITION),
    ])
