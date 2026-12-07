"""Read-only scenario model. Uses only the explicitly activated WB catalogue."""
from decimal import Decimal
from fractions import Fraction
from django import forms
from .api_pricing import match_rule, PriceListError


CARD_REFRESH_CHOICES = (
    (0, "При каждой проверке цен"),
    (60, "Каждый час (24 раза в сутки)"),
    (120, "12 раз в сутки"),
    (180, "8 раз в сутки"),
    (240, "6 раз в сутки"),
    (360, "4 раза в сутки"),
    (480, "3 раза в сутки"),
    (720, "2 раза в сутки"),
    (1440, "1 раз в сутки"),
    (2880, "1 раз в 2 суток"),
    (10080, "1 раз в неделю"),
)


def card_refresh_label(minutes):
    label = dict(CARD_REFRESH_CHOICES).get(minutes)
    if label is not None:
        return label
    # Preserve a previously saved custom interval without inviting arbitrary
    # new numeric input or silently changing the existing policy.
    days, remainder = divmod(minutes, 1440)
    hours, remainder = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч.")
    if remainder:
        parts.append(f"{remainder} мин.")
    return "Пользовательский интервал: " + " ".join(parts)


class CardRefreshForm(forms.Form):
    wb_card_refresh_minutes = forms.TypedChoiceField(
        label="Как часто обновлять карточки WB",
        choices=CARD_REFRESH_CHOICES,
        coerce=int,
    )
    confirm = forms.BooleanField(label="Подтверждаю изменение периодичности карточек")

    def __init__(self, *args, current_minutes=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial.setdefault("wb_card_refresh_minutes", current_minutes)
        if 0 < current_minutes <= 10080 and current_minutes not in dict(CARD_REFRESH_CHOICES):
            self.fields["wb_card_refresh_minutes"].choices = (
                *CARD_REFRESH_CHOICES, (current_minutes, card_refresh_label(current_minutes))
            )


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


def standard_tier_matrix(rules, values, tiers, standard_price_kopecks):
    """Owner scenario for one cabinet at each configured SKU cap.

    Draft prices are explicitly labelled, never treated as approved sales.
    The existing scenario's four method families are not a full COGS model.
    """
    from .queue_simulation import simulate, MAX_STORES
    result=[]
    for row in sorted(tiers,key=lambda x:("s","m","l").index(x.tier)):
        if not 1<=row.max_products<=100000:
            continue
        amount=standard_price_kopecks if row.tier=="s" else row.price_kopeks
        one={**values,"stores":1,"customers":1,"products":row.max_products}
        cost=scenario(rules,one,amount)
        queue=[]
        if values["price_reads"] and values["stores"]<=MAX_STORES:
            sizes=[row.max_products]*values["stores"]
            queue=[simulate(sizes,values["price_reads"],signed=p) for p in (False,True)]
        result.append(dict(name="Standard "+row.tier.upper(), products=row.max_products,
            published=row.published, price=cost["revenue_rub"], package_cost=cost["package_rub"],
            contribution=cost["contribution_rub"], queue=queue))
    return result
