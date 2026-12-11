"""Typed WB ordinary price/discount upload rows.

No network, no authorization, and no policy changes here. Callers must
validate seller ownership, fresh facts and explicit consent before sending.
WB supports one or both fields; a missing field is not an implicit change.
"""
MAX_PRICE = 2**31 - 1  # Conservative application integer bound.
MAX_ITEMS = 1000


def normalize_upload_rows(entries):
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ITEMS:
        raise ValueError("Выберите от 1 до 1000 товаров WB.")
    result = []
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) not in (
                {"nmID", "price"}, {"nmID", "discount"}, {"nmID", "price", "discount"})):
            raise ValueError("Укажите цену и/или скидку WB.")
        nm = entry["nmID"]
        if type(nm) is not int or not 1 <= nm <= 2**63 - 1 or nm in seen:
            raise ValueError("Некорректный или повторяющийся артикул WB.")
        seen.add(nm)
        row = {"nmID": nm}
        if "price" in entry:
            price = entry["price"]
            if type(price) is not int or not 1 <= price <= MAX_PRICE:
                raise ValueError("Цена WB должна быть положительным целым числом.")
            row["price"] = price
        if "discount" in entry:
            discount = entry["discount"]
            if type(discount) is not int or not 0 <= discount <= 99:
                raise ValueError("Скидка WB должна быть целым числом от 0 до 99%.")
            row["discount"] = discount
        result.append(row)
    return result


ORDINARY_PATH = "/api/v2/upload/task"
SIZE_PATH = "/api/v2/upload/task/size"
CLUB_PATH = "/api/v2/upload/task/club-discount"
PROMO_PATH = "/api/v1/calendar/promotions/upload"
PRICE_WRITE_PATHS = frozenset((ORDINARY_PATH,SIZE_PATH,CLUB_PATH))


def club_discount_valid(value):
    # Seller instructions: 0 disables, or 3–31%.
    return type(value) is int and (value == 0 or 3 <= value <= 31)


def normalize_price_operation(entries, *, path=None):
    """Homogeneous typed endpoint selection, never an arbitrary caller URL."""
    if not isinstance(entries,list) or not 1 <= len(entries) <= MAX_ITEMS or any(
            not isinstance(row,dict) for row in entries):
        raise ValueError("Некорректный набор изменений WB.")
    first=set(entries[0])
    selected = SIZE_PATH if first == {"nmID","sizeID","price"} else (
        CLUB_PATH if first == {"nmID","clubDiscount"} else
        PROMO_PATH if first == {"nmID","promotionID"} else ORDINARY_PATH)
    if path is not None and path != selected:
        raise ValueError("Изменения не соответствуют методу WB.")
    if selected == ORDINARY_PATH:
        return selected,normalize_upload_rows(entries)
    result,seen=[],set()
    for row in entries:
        nm=row.get("nmID")
        if type(nm) is not int or not 1 <= nm < 2**63:
            raise ValueError("Некорректный артикул WB.")
        if selected==SIZE_PATH:
            size,price=row.get("sizeID"),row.get("price")
            if set(row)!={"nmID","sizeID","price"} or type(size) is not int or not 1 <= size < 2**63 or type(price) is not int or not 1 <= price <= MAX_PRICE:
                raise ValueError("Некорректная цена или размер WB.")
            key=(nm,size)
        elif selected==PROMO_PATH:
            promo=row.get("promotionID")
            if set(row)!={"nmID","promotionID"} or type(promo) is not int or not 1<=promo<2**63 or promo!=entries[0]["promotionID"]:
                raise ValueError("Выберите товары одной обычной акции WB.")
            key=nm
        else:
            if set(row)!={"nmID","clubDiscount"} or not club_discount_valid(row.get("clubDiscount")):
                raise ValueError("Скидка WB Клуба: 0 или от 3 до 31%.")
            key=nm
        if key in seen:
            raise ValueError("Повторяющийся товар или размер WB.")
        seen.add(key)
        result.append(dict(row))
    return selected,result


def operation_body(path,entries):
    """The calendar task body differs from the ordinary price uploads."""
    selected,rows=normalize_price_operation(entries,path=path)
    if selected==PROMO_PATH:
        return {"data":{"promotionID":rows[0]["promotionID"],"uploadNow":True,
                        "nomenclatures":[row["nmID"] for row in rows]}}
    return {"data":rows}


def operation_rows(body,path):
    data=body.get("data") if isinstance(body,dict) and set(body)=={"data"} else None
    if path==PROMO_PATH:
        if not isinstance(data,dict) or set(data)!={"promotionID","uploadNow","nomenclatures"} or data["uploadNow"] is not True or not isinstance(data["nomenclatures"],list) or not 1<=len(data["nomenclatures"])<=MAX_ITEMS:
            raise ValueError("Некорректное подтверждение вступления в акцию.")
        data=[{"nmID":nm,"promotionID":data["promotionID"]} for nm in data["nomenclatures"]]
    return normalize_price_operation(data,path=path)
