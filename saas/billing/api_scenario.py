"""Read-only scenario model. Uses only the explicitly activated WB catalogue."""
from decimal import Decimal
from fractions import Fraction
from django import forms
from .api_pricing import match_rule, PriceListError


class CardRefreshForm(forms.Form):
    wb_card_refresh_minutes = forms.IntegerField(
        label="Обновление карточек WB, минут", min_value=0, max_value=10080,
        help_text="0 — как раньше, в каждом цикле. Например, 1440 — не чаще раза в сутки. Не меняет расписание цен.",
    )
    confirm = forms.BooleanField(label="Подтверждаю изменение периодичности карточек")


class ScenarioForm(forms.Form):
    stores = forms.IntegerField(label="Магазинов WB", min_value=1, max_value=100000, initial=1)
    products = forms.IntegerField(label="Товаров в каждом", min_value=0, max_value=100000, initial=1000)
    price_reads = forms.IntegerField(label="Полных чтений цен в день", min_value=0, max_value=1440, initial=90)
    card_reads = forms.IntegerField(label="Полных чтений карточек в день", min_value=0, max_value=1440, initial=1)
    write_units = forms.IntegerField(label="Изменений цен (сущностей) на магазин в день", min_value=0, max_value=10000000, initial=0)
    promotion_calls = forms.IntegerField(label="Вызовов календаря на магазин в день", min_value=0, max_value=1440, initial=0)
    customers = forms.IntegerField(label="Платных подписок Standard", min_value=0, max_value=100000, initial=1)


def _rubles(kopecks):
    return f"{Decimal(kopecks.numerator) / Decimal(kopecks.denominator) / 100:.2f}"


def scenario(rules, values, subscription_price_kopecks=None):
    """30-day scenario with zero opening capacity, shared package rounding.

    Daily assumed full scans are not a guarantee of allowed provider throughput.
    Exact entity cost is separate from the estimated package charge.
    """
    stores = values["stores"]
    products = values["products"]
    base = stores * 30
    lines = [
        ("Цены — чтение", "GET", "/api/v2/list/goods/filter", "response", "$.data.listGoods[*]",
         base * products * values["price_reads"]),
        ("Карточки — чтение", "POST", "/content/v2/get/cards/list", "response", "$.cards[*]",
         base * products * values["card_reads"]),
        ("Цены — запись", "POST", "/api/v2/upload/task", "request", "$.data[*]",
         base * values["write_units"]),
        ("Календарь акций", "GET", "/api/v1/calendar/promotions", "call", "",
         base * values["promotion_calls"]),
    ]
    revenue = (Fraction(subscription_price_kopecks * values["customers"])
               if subscription_price_kopecks is not None else None)
    packages = {}
    result = []
    unknown = False
    marginal = Fraction(0)
    for label, method, path, basis, selector, units in lines:
        rule = None
        ambiguous = False
        if rules is not None:
            try:
                rule = match_rule(rules, method, path)
            except PriceListError:
                ambiguous = True
        cost = None
        package = ""
        if units == 0:
            cost = Fraction(0)
        elif rules is None or ambiguous:
            unknown = True
        elif rule is None:
            cost = Fraction(0)  # absent from an explicitly activated full list
        elif (rule["basis"] != basis or rule["selector"] != selector
              or rule["size"] <= 0):
            unknown = True
        else:
            package = rule["package"]
            size, price = rule["size"], rule["price_kopecks"]
            item = packages.setdefault(package, {"label": package, "size": size,
                                                  "price": price, "units": 0})
            if item["size"] != size or item["price"] != price:
                unknown = True
            else:
                item["units"] += units
                cost = Fraction(units * price, size)
        if cost is not None:
            marginal += cost
        result.append(dict(label=label, units=units, package=package,
                           marginal_rub=_rubles(cost) if cost is not None else None))
    total = Fraction(0)
    for item in packages.values():
        count = (item["units"] + item["size"] - 1) // item["size"]
        cost = Fraction(count * item["price"])
        item.update(count=count, cost_rub=_rubles(cost))
        total += cost
    return {
        "lines": result, "packages": list(packages.values()),
        "unknown": unknown, "marginal_rub": None if unknown else _rubles(marginal),
        "package_rub": None if unknown else _rubles(total),
        "revenue_rub": _rubles(revenue) if revenue is not None else None,
        "contribution_rub": _rubles(revenue-total) if revenue is not None and not unknown else None,
    }
