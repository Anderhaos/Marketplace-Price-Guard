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
