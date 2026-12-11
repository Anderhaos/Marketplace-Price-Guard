"""Specialized observations for the existing seller price-edit queue.

No extra price-write path or scheduler. One selected product per job;
size-specific prices are read from the documented selected-size method.
"""
from .wb_price_floor import snapshot_price_facts, money, target_meets_floor
from .wb_price_edits import MAX_PRICE, club_discount_valid
from .wb import WBApiError


def integer_price(value):
    n=money(value)
    if n is None or n != n.to_integral_value() or not 1 <= n <= MAX_PRICE:
        raise ValueError("Нет подтверждённой целой цены размера WB.")
    return int(n)


def special_baseline(product,row):
    facts=product.wb_price_facts or {}
    if facts.get("currency")!="RUB" or facts.get("editable_size") is not row["editable_size"]:
        raise ValueError("Нет актуальных данных о типе цен WB.")
    if row["edit_kind"]=="size":
        matches=[size for size in facts.get("sizes",[]) if size.get("size_id")==row["sizeID"]]
        if len(matches)!=1:
            raise ValueError("Размер WB не подтверждён.")
        price=integer_price(matches[0].get("price"))
    else:
        if facts.get("editable_size"):
            # Minimum of observed size bases. The complete size read before
            # sending validates this again against all actual sizes.
            prices=[integer_price(size.get("price")) for size in facts.get("sizes",[])]
            if not prices:
                raise ValueError("Нет цен размеров WB.")
            price=min(prices)
        else:
            price=integer_price(product.price)
    club=facts.get("club_discount")
    if row["edit_kind"]=="club" and (type(club) is not int or not 0<=club<=100):
        raise ValueError("Нет подтверждённой скидки WB Клуба.")
    return price,product.current_discount,club


def make_special_row(product,kind,value,size_id=None):
    facts=product.wb_price_facts or {}
    if product.currency!="RUB" or type(facts.get("editable_size")) is not bool:
        raise ValueError("Сначала синхронизируйте цены WB.")
    row={"nmID":product.nm_id,"edit_kind":kind,"editable_size":facts["editable_size"],
        "limit":product.allowed_discount,"floor":product.price_floor_rub}
    if kind=="size":
        if not facts["editable_size"] or type(size_id) is not int or not 1<=size_id<2**63:
            raise ValueError("Выберите размер с индивидуальной ценой WB.")
        row["sizeID"]=size_id
        if type(value) is not int or not 1<=value<=MAX_PRICE:
            raise ValueError("Введите целую цену в рублях.")
    elif kind=="club":
        if not club_discount_valid(value):
            raise ValueError("Скидка WB Клуба: 0 или от 3 до 31%.")
    else:
        raise ValueError("Неизвестный вид изменения.")
    price,discount,club=special_baseline(product,row)
    row.update(before_price=price,target_price=price,before_discount=discount,target_discount=discount)
    if kind=="size":
        row["target_price"]=value
        if value==price:
            raise ValueError("Цена не изменилась.")
        row["price"]=value
        row["size_label"]=next((size.get("size") or str(size_id) for size in facts["sizes"] if size.get("size_id")==size_id),str(size_id))
    else:
        if value==club:
            raise ValueError("Скидка WB Клуба не изменилась.")
        row.update(before_clubDiscount=club,target_clubDiscount=value,clubDiscount=value)
    if not 0<=discount<=product.allowed_discount or not target_meets_floor(row["target_price"],discount,product.price_floor_rub):
        raise ValueError("Итоговая обычная цена или скидка нарушает правило защиты.")
    return row


def read_special(client,row):
    nm=row["nmID"]
    if row["editable_size"]:
        raw=client.get_size_prices(nm)
        if not isinstance(raw,list) or not 1<=len(raw)<1000:
            raise WBApiError("WB не подтвердил все размеры.")
        first=raw[0]
        if any(not isinstance(item,dict) or item.get("nmID")!=nm or item.get("editableSizePrice") is not True
                or item.get("currencyIsoCode4217")!="RUB" or item.get("discount")!=first.get("discount")
                or item.get("clubDiscount")!=first.get("clubDiscount") for item in raw):
            raise WBApiError("WB вернул неоднозначные цены размеров.")
        item={"nmID":nm,"currencyIsoCode4217":"RUB","editableSizePrice":True,
              "discount":first.get("discount"),"clubDiscount":first.get("clubDiscount"),"sizes":raw}
    else:
        raw=client.get_products_by_ids([nm])
        if len(raw)!=1 or raw[0].get("nmID")!=nm or raw[0].get("editableSizePrice") is not False:
            return {}
        item=raw[0]
    facts=snapshot_price_facts(item)
    discount=item.get("discount")
    club=facts["club_discount"]
    if facts["currency"]!="RUB" or type(discount) is not int or not 0<=discount<=100:
        return {}
    if row["edit_kind"]=="club" and club is None:
        return {}
    sizes=facts["sizes"]
    try:
        if not sizes or any(money(size["discounted"]) is None or money(size["discounted"])>integer_price(size["price"]) for size in sizes):
            return {}
        if row["editable_size"]:
            ids=[size["size_id"] for size in sizes]
            if None in ids or len(ids)!=len(set(ids)) or len(sizes)!=len(item["sizes"]):
                return {}
        elif not facts["complete"]:
            return {}
        if row["edit_kind"]=="size":
            selected=[size for size in sizes if size["size_id"]==row["sizeID"]]
            if len(selected)!=1:
                return {}
            chosen=selected[0]
        else:
            chosen=min(sizes,key=lambda size:integer_price(size["price"]))
        price=integer_price(chosen["price"])
        discounted=money(chosen["discounted"])
    except (ValueError,TypeError,KeyError):
        return {}
    return {nm:(price,discount,discounted,facts,club)}


def observation(row,fact):
    values={"price":fact[0],"discount":fact[1]}
    if row.get("edit_kind")=="club":
        values["clubDiscount"]=fact[4]
    return values


def matches_target(row,fact):
    if fact is None or fact[:2]!=(row["target_price"],row["target_discount"]):
        return False
    return row.get("edit_kind")!="club" or fact[4]==row["target_clubDiscount"]
