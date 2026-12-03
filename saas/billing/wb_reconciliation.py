"""Owner-attested provider aggregates versus bounded local signed observations.

Not an invoice, actual provider import, verified traffic attribution, or
budget admission. A free transition can legitimately produce zero charges.
"""
from datetime import datetime, time, timedelta
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from django import forms
from django.db.models import Q
from django.utils import timezone

from .api_usage import package_step
from .models import MarketplaceAPIAttempt, WBPackageReconciliation


MOSCOW = ZoneInfo("Europe/Moscow")
MAX_ROWS = 100000
MAX_VALUE = 10**15
MAX_PERIOD_DAYS = 30
MAX_HISTORY_DAYS = 60


def moscow_day(now=None):
    return (now or timezone.now()).astimezone(MOSCOW).date()


def _day_start(day):
    return datetime.combine(day, time.min, tzinfo=MOSCOW)


class ReconciliationForm(forms.Form):
    package = forms.RegexField(r"\A[a-zA-Z0-9_-]{1,100}\Z", max_length=100,
        label="Ключ пакета из кабинета WB / прайса")
    start_date = forms.DateField(label="Начало периода (МСК)",
                                 widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    end_date = forms.DateField(label="Конец периода включительно (МСК)",
                               widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    provider_units = forms.IntegerField(min_value=0, max_value=MAX_VALUE, required=False,
        label="Объём по данным WB (единиц пакета)")
    provider_charge_kopecks = forms.IntegerField(min_value=0, max_value=MAX_VALUE, required=False,
        label="Фактические начисления по данным WB (коп.)")
    confirm_provider = forms.BooleanField(label="Подтверждаю перенос показателей своего сервиса "
        "из кабинета WB за указанный период и пакет. Не прогноз, не выручка продавца.")

    def clean(self):
        data = super().clean()
        start, end = data.get("start_date"), data.get("end_date")
        today = moscow_day()
        if start is not None and end is not None:
            if not (today-timedelta(days=MAX_HISTORY_DAYS) <= start <= end < today):
                raise forms.ValidationError("Выберите завершённый период в пределах последних 60 дней.")
            if (end-start).days >= MAX_PERIOD_DAYS:
                raise forms.ValidationError("Период — не более 30 календарных дней.")
        if data.get("provider_units") is None and data.get("provider_charge_kopecks") is None:
            raise forms.ValidationError("Укажите хотя бы один показатель WB; 0 и неизвестно различаются.")
        return data


def local_package_summary(package, start, end, *, limit=MAX_ROWS):
    """Estimate signed usage for one package, with a 30-day warm-up.

    Unknown pricing has no reliable package attribution: count it separately
    across the signed service. Truncation or missing units must not become
    a numerical reconciliation. Earlier open capacity is not known exactly.
    """
    warmup = start-timedelta(days=30)
    upper = end+timedelta(days=1)
    qs = MarketplaceAPIAttempt.objects.filter(
        marketplace="wb", signed=True, started_at__gte=_day_start(warmup),
        started_at__lt=_day_start(upper),
    ).filter(Q(package=package, classification="paid") | Q(classification="unknown"))
    limit = max(1, min(MAX_ROWS, limit))
    rows = list(qs.order_by("started_at", "pk").values(
        "started_at", "classification", "units", "package_size",
        "package_price_kopecks", "status", "outcome",
    )[:limit+1])
    truncated = len(rows)>limit
    rows = rows[:limit]
    units = charges = openings = attempts = successful = 0
    unknown = unknown_warmup = 0
    remaining, opened = 0, warmup
    seen = False
    for row in rows:
        day = row["started_at"].astimezone(MOSCOW).date()
        inside = day >= start
        status = row["status"]
        # Definite non-2xx cannot consume a package, regardless of pricing.
        nonbillable = status is not None and not 200 <= status < 300
        if row["classification"] == "unknown":
            if not nonbillable:
                if inside:
                    unknown += 1
                else:
                    unknown_warmup += 1
            continue
        if inside:
            attempts += 1
        value, size, price = row["units"], row["package_size"], row["package_price_kopecks"]
        if nonbillable:
            continue
        if (status is None or row["outcome"] == "pending" or
                type(value) is not int or value < 0 or type(size) is not int or size <= 0 or
                type(price) is not int or price < 0):
            if inside:
                unknown += 1
            else:
                unknown_warmup += 1
            continue
        if inside:
            successful += 1
            units += value
        if value == 0:
            continue
        seen = True
        remaining, opened, count = package_step(remaining, opened, day, value, size)
        if inside:
            openings += count
            charges += count*price
    if (end-opened).days >= 30:
        remaining = 0
    # No signed attempts in the period is missing evidence, not proof of
    # zero usage. Known subtotal is still displayed when history is partial.
    comparable_units = attempts > 0 and not truncated and unknown == 0
    comparable_cost = comparable_units and unknown_warmup == 0
    return dict(
        attempts=attempts, successful=successful, known_units=units,
        local_units=units if comparable_units else None,
        modeled_openings=openings if comparable_cost else None,
        modeled_charge_kopecks=charges if comparable_cost else None,
        modeled_remaining=remaining if comparable_cost else None,
        modeled_expires_on=(opened+timedelta(days=30)).isoformat() if
            comparable_cost and remaining and seen else None,
        unknown=unknown, unknown_warmup=unknown_warmup, truncated=truncated,
        warmup_start=warmup.isoformat(), evidence="local_signed_estimate",
    )


def capture_reconciliation(data):
    fields = {key: data[key] for key in ("package", "start_date", "end_date",
                                         "provider_units", "provider_charge_kopecks")}
    encoded = json.dumps(fields, sort_keys=True, default=str).encode()
    fingerprint = sha256(encoded).hexdigest()
    existing = WBPackageReconciliation.objects.filter(fingerprint=fingerprint).first()
    if existing is not None:
        return existing, False
    summary = local_package_summary(fields["package"], fields["start_date"], fields["end_date"])
    for provider, local, delta in (
        ("provider_units", "local_units", "units_delta"),
        ("provider_charge_kopecks", "modeled_charge_kopecks", "charge_delta_kopecks"),
    ):
        summary[delta] = (fields[provider]-summary[local]
                          if fields[provider] is not None and summary[local] is not None else None)
    return WBPackageReconciliation.objects.get_or_create(
        fingerprint=fingerprint, defaults={**fields, "local_summary":summary},
    )
