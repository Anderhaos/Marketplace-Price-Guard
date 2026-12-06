"""Read-only, explicit workload scenario. Modelled charges != admission reserve != invoice."""
from fractions import Fraction
from django import forms
from django.conf import settings
from django.utils import timezone
from .api_usage import classify_revision,endpoint_label
from .api_budget import package_bound,optional_ceiling
from .api_scenario import _rubles
from .models import (OwnerAISettings,OwnerAPIBudgetPolicy,OwnerTariffLimitSelection,
    MarketplacePriceSelection)
from .smart_readiness import METHODS

DAYS=30
# Existing Standard protection workload; additional Smart calls are entered
# separately, including selected-card reads and every readback/retry.
BASE=(
    ("prices","discounts-prices-api","GET","/api/v2/list/goods/filter","Полные чтения цен"),
    ("cards","content-api","POST","/content/v2/get/cards/list","Полные чтения карточек"),
    ("writes","discounts-prices-api","POST","/api/v2/upload/task","Изменения цен"),
)
GROUPS={"economics":"Финансы","promotions":"Акции","ads":"Реклама","analytics":"Аналитика",
        "fulfillment":"Остатки и поставки","content":"Карточки","feedback":"Отзывы и вопросы"}

def _method(revision,host,method,path):
    label=endpoint_label("wb","https://"+host+".wildberries.ru",path.replace("{subjectId}","1"))
    classification,_,rule=classify_revision("wb",method,path.replace("{subjectId}","1"),label,revision)
    return {"classification":classification,"rule":rule,"method":method,"endpoint":label}

def scenario_context():
    chosen=MarketplacePriceSelection.objects.select_related("revision").filter(marketplace="wb",
        revision__marketplace="wb",revision__effective_date__lte=timezone.localdate()).first()
    revision=chosen.revision if chosen else None
    ai=OwnerAISettings.objects.filter(pk=1).first()
    policy=OwnerAPIBudgetPolicy.objects.filter(pk=1).first()
    limit=OwnerTariffLimitSelection.objects.select_related("revision").filter(offer_id="smart",
        revision__offer_id="smart").first()
    cap=limit.revision if limit else None
    return {"price_date":revision.effective_date if revision else None,
        "price_sha":revision.source_sha256 if revision else None,
        "base":[{"id":key,"label":label,**_method(revision,host,method,path)}
            for key,host,method,path,label in BASE],
        "methods":[{"id":f"m{i}","group":GROUPS[group],"mode":mode,**_method(revision,host,method,path)}
            for i,(group,host,method,path,mode) in enumerate(METHODS)],
        "limits":{k:getattr(cap,k) if cap else None for k in ("max_stores","max_products",
            "min_price_minutes","min_promotion_minutes","monthly_api_kopecks")},
        "budget":{k:getattr(policy,k) if policy and policy.enabled else None for k in
            ("service_kopecks","customer_kopecks","store_kopecks")},
        "emergency_stop":bool(policy and policy.emergency_stop),
        "protection_reserve_percent":policy.protection_reserve_percent if policy and policy.enabled else 0,
        "ai_reserve":ai.smart_reserve_kopeks if ai and ai.smart_reserve_kopeks>0 else None,
        "ai_cap":ai.monthly_budget_kopeks if ai else None,
        "ai_daily":ai.smart_questions_per_day if ai else None,
        "voice_reserve":settings.NOSALE_STT_RESERVE_KOPEKS if settings.NOSALE_STT_RESERVE_KOPEKS>0 else None,
        "voice_daily":min(60,max(0,settings.NOSALE_STT_DAILY_LIMIT)),
        "voice_global_daily":min(10000,max(0,settings.NOSALE_STT_GLOBAL_DAILY_LIMIT))}

class SmartScenarioForm(forms.Form):
    customers=forms.IntegerField(label="Платных клиентов Smart",min_value=1,max_value=100000,initial=10)
    stores=forms.IntegerField(label="Магазинов на клиента",min_value=1,max_value=100,initial=1)
    products=forms.IntegerField(label="Товаров на магазин",min_value=1,max_value=100000,initial=1000)
    price_reads=forms.IntegerField(label="Полных чтений цен в день",min_value=1,max_value=1440,initial=90)
    card_reads=forms.IntegerField(label="Полных чтений карточек в день",min_value=1,max_value=1440,initial=1)
    write_units=forms.IntegerField(label="Изменений цен в день на магазин",min_value=0,max_value=1000000,initial=0)
    price_kopeks=forms.IntegerField(label="Гипотеза цены подписки, коп.",min_value=1,max_value=10000000,
        help_text="Не утверждённая цена. Например, 299000 = 2990 ₽.")
    chat_calls=forms.IntegerField(label="Платных AI-вызовов на клиента за 30 дней",min_value=0,max_value=30000,initial=0)
    voice_calls=forms.IntegerField(label="STT-вызовов на клиента за 30 дней",min_value=0,max_value=30000,initial=0)
    ai_cost=forms.IntegerField(label="Оценка стоимости одного AI-вызова, коп.",min_value=0,max_value=1000000,required=False)
    voice_cost=forms.IntegerField(label="Оценка стоимости одного STT-вызова, коп.",min_value=0,max_value=1000000,required=False)
    infra=forms.IntegerField(label="Инфраструктура и прочие расходы когорты, коп./30 дней",
        min_value=0,max_value=10**12,required=False)
    fees_bps=forms.IntegerField(label="Комиссии и налоги, доля выручки (б.п.)",min_value=0,max_value=10000,
        required=False,help_text="100 = 1%, 600 = 6%. Сценарная оценка, не расчёт налога.")
    def __init__(self,*args,context,**kwargs):
        super().__init__(*args,**kwargs)
        self.context=context
        self.base_fields_order=tuple(self.fields)
        for row in context["methods"]:
            key=row["id"]
            self.fields[key+"_calls"]=forms.IntegerField(label="Вызовов / магазин / 30 дней",
                min_value=0,max_value=1000000,required=False,initial=0)
            self.fields[key+"_units"]=forms.IntegerField(label="Сущностей в среднем / вызов",
                min_value=0,max_value=1000000,required=False)
            self.fields[key+"_maximum"]=forms.IntegerField(label="Верхняя граница сущностей / вызов",
                min_value=0,max_value=1000000,required=False)
    @property
    def general_fields(self):
        return [self[k] for k in self.base_fields_order]
    @property
    def method_fields(self):
        return [{**row,"calls":self[row["id"]+"_calls"],"units":self[row["id"]+"_units"],
            "maximum":self[row["id"]+"_maximum"]} for row in self.context["methods"]]
    def clean(self):
        data=super().clean()
        for row in self.context["methods"]:
            k=row["id"];units=data.get(k+"_units");maximum=data.get(k+"_maximum")
            if units is not None and maximum is not None and units>maximum:
                self.add_error(k+"_maximum","Максимум не может быть меньше среднего.")
            rule=row["rule"]
            if data.get(k+"_calls") and rule and rule["basis"]!="call" and units is None:
                self.add_error(k+"_units","Укажите число тарифицируемых сущностей, 0 только если ожидается пустой ответ.")
        return data

def _ceil(n,d):
    return (n+d-1)//d

def calculate(context,v):
    """Fixed 30-day uniform workload, from zero opening package capacity.
    No throughput, verified bound, or actual cost claims for seller assumptions.
    WB admission estimate is per-request full package reserve, not package pooling.
    """
    customers=v["customers"];stores=v["stores"];products=v["products"]
    multiplier=customers*stores
    raw=[]
    for row in context["base"]:
        key=row["id"]
        if key in ("prices","cards"):
            page=1000 if key=="prices" else 100
            scans=v["price_reads" if key=="prices" else "card_reads"]*DAYS
            # Both current WB adapters continue after a completely full page,
            # including one final empty response for exact page multiples.
            calls=(products//page+1)*scans;units=products*scans;maximum=page
            expected_selector="$.data.listGoods[*]" if key=="prices" else "$.cards[*]"
            expected_basis="response"
        else:
            calls=v["write_units"]*DAYS;units=calls;maximum=1
            expected_selector="$.data[*]";expected_basis="request"
        rule=row["rule"]
        if rule and rule["basis"]=="call":
            units=calls;maximum=1
        elif rule and (rule["basis"]!=expected_basis or rule["selector"]!=expected_selector):
            units=None;maximum=None
        raw.append((row,calls,units,maximum,True))
    for row in context["methods"]:
        key=row["id"];calls=v.get(key+"_calls") or 0
        units=v.get(key+"_units");maximum=v.get(key+"_maximum")
        rule=row["rule"]
        if rule and rule["basis"]=="call":
            units=1;maximum=1
        raw.append((row,calls,None if units is None else calls*units,maximum,
                    bool(rule and rule["basis"]=="call")))
    packages={};lines=[];unknown=False;unknown_reserve=False;unproven_bound=False
    reserve_per_store=0;marginal=Fraction(0)
    optional_reserve=0;optional_unknown=False
    for row,calls,units,maximum,verified_bound in raw:
        classification=row["classification"];rule=row["rule"]
        charge=None;reserve=None
        if not calls:
            charge=Fraction(0);reserve=0
        elif classification=="free":
            charge=Fraction(0);reserve=0
        elif classification=="paid" and rule:
            if units is not None and package_bound(rule,units) is not None:
                package=packages.setdefault(rule["package"],{"units":0,"size":rule["size"],
                    "price_kopecks":rule["price_kopecks"]})
                if (package["size"],package["price_kopecks"])==(rule["size"],rule["price_kopecks"]):
                    package["units"]+=units*multiplier
                    charge=Fraction(units*multiplier*rule["price_kopecks"],rule["size"])
            bound=package_bound(rule,maximum)
            if bound is not None:
                reserve=calls*bound
                if not verified_bound: unproven_bound=True
        if charge is None: unknown=True
        else: marginal+=charge
        if reserve is None: unknown_reserve=True
        else: reserve_per_store+=reserve
        # The additional workload is conservatively considered optional.
        # Shared finance/calendar audits may actually use base classification.
        if row not in context["base"]:
            if reserve is None: optional_unknown=True
            else: optional_reserve+=reserve
        if calls or row in context["base"]:
            lines.append({"label":row.get("label") or row["method"]+" "+row["endpoint"],
                "calls":calls*multiplier,"units":None if units is None else units*multiplier,
                "cost_rub":None if charge is None else _rubles(charge),
                "reserve_rub":None if reserve is None else _rubles(Fraction(reserve*multiplier)),
                "classification":classification})
    total=0;package_rows=[]
    for name,row in packages.items():
        count=_ceil(row["units"],row["size"])
        charge=count*row["price_kopecks"];total+=charge
        package_rows.append({"label":name,"units":row["units"],"count":count,"cost_rub":_rubles(Fraction(charge))})
    def multiply(n,price):
        return 0 if not n else n*price if price is not None else None
    chat=v["chat_calls"]*customers;voice=v["voice_calls"]*customers
    chat_cost=multiply(chat,v.get("ai_cost"));voice_cost=multiply(voice,v.get("voice_cost"))
    chat_reserve=multiply(chat,context["ai_reserve"]);voice_reserve=multiply(voice,context["voice_reserve"])
    ai_reserve=None if chat_reserve is None or voice_reserve is None else chat_reserve+voice_reserve
    revenue=customers*v["price_kopeks"]
    fees=None if v.get("fees_bps") is None else Fraction(revenue*v["fees_bps"],10000)
    infra=v.get("infra")
    full=not unknown and all(x is not None for x in (chat_cost,voice_cost,fees,infra))
    expenses=Fraction(total+chat_cost+voice_cost+infra)+fees if full else None
    violations=[];unchecked=[]
    def compare(label,used,cap):
        if cap is None: unchecked.append(label+": лимит не задан.")
        elif used is None: unchecked.append(label+": нагрузка не определена.")
        elif used>cap: violations.append(label+": превышение.")
    limits=context["limits"];budget=context["budget"]
    compare("Магазины на клиента",stores,limits["max_stores"])
    compare("Товары на клиента",stores*products,limits["max_products"])
    if limits["min_price_minutes"] is None: unchecked.append("Минимальный интервал цен не задан.")
    elif v["price_reads"]*limits["min_price_minutes"]>1440: violations.append("Частота цен выше тарифного ограничения.")
    if limits["min_promotion_minutes"] is not None:
        promo_calls=sum(calls for row,calls,_,_,_ in raw if row.get("group")==GROUPS["promotions"])
        # Not every API call equals a promotion refresh; don't infer cadence.
        if promo_calls: unchecked.append("Интервал акций: число HTTP-вызовов не определяет периодичность циклов.")
    per_store=None if unknown_reserve else reserve_per_store
    compare("API резерв на магазин",per_store,budget["store_kopecks"])
    per_customer=None if per_store is None else per_store*stores
    compare("API резерв на клиента",per_customer,budget["customer_kopecks"])
    compare("API резерв тарифа Smart",per_customer,limits["monthly_api_kopecks"])
    api_reserve=None if per_store is None else per_store*multiplier
    compare("API резерв сервиса",api_reserve,budget["service_kopecks"])
    percent=context.get("protection_reserve_percent",0)
    if percent and (optional_unknown or optional_reserve>0):
        # Conservative order: base demand already counted before optional work.
        for label,used,cap in (("сервиса",api_reserve,budget["service_kopecks"]),("клиента",per_customer,budget["customer_kopecks"]),("магазина",per_store,budget["store_kopecks"]),("тарифа",per_customer,limits["monthly_api_kopecks"])):
            if cap is not None:
                compare("Дополнительная нагрузка с резервом защиты "+label,used,optional_ceiling(cap,percent))
        unchecked.append("Резерв защиты в сценарии проверяется консервативно: базовые расходы уже учтены, все дополнительные методы считаются необязательными.")
    compare("AI/STT общий резерв",ai_reserve,context["ai_cap"])
    compare("AI вызовы на клиента",v["chat_calls"],None if context["ai_daily"] is None else DAYS*context["ai_daily"])
    compare("STT вызовы на клиента",v["voice_calls"],DAYS*context["voice_daily"])
    compare("STT вызовы сервиса",voice,DAYS*context["voice_global_daily"])
    if context["emergency_stop"]: violations.append("Платные и неизвестные запросы WB остановлены.")
    if unproven_bound: unchecked.append("Верхние границы дополнительных entity-методов — допущения, не подтверждение допуска бюджета.")
    unchecked.append("Суточные/минутные лимиты, очереди, чужая нагрузка и реальная доступность требуют отдельной проверки.")
    def rub(x): return None if x is None else _rubles(Fraction(x))
    return {"lines":lines,"packages":package_rows,"unknown_cost":unknown,"unknown_reserve":unknown_reserve,
        "unproven_bound":unproven_bound,"api_rub":rub(None if unknown else total),
        "marginal_rub":rub(None if unknown else marginal),"api_reserve_rub":rub(api_reserve),
        "ai_cost_rub":rub(chat_cost),"voice_cost_rub":rub(voice_cost),"ai_reserve_rub":rub(ai_reserve),
        "revenue_rub":rub(revenue),"fees_rub":rub(fees),"infra_rub":rub(infra),
        "expenses_rub":rub(expenses),"remainder_rub":rub(None if expenses is None else revenue-expenses),
        "per_customer_rub":rub(None if expenses is None else expenses/customers),
        "violations":violations,"unchecked":unchecked,"complete_estimate":full,"public_go":False,
        "additional_calls":sum(calls*multiplier for _,calls,_,_,_ in raw[len(context["base"]):])}
