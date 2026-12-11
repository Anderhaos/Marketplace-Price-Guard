"""Ordinary seller price floor and curated WB size/club observations.

A floor is a NoSale rule, not WB's native auto-promotion lock. This policy
can lower an excessive ordinary discount, never increase a base price.
Unknown facts preserve existing percentage protection.
"""
from decimal import Decimal, InvalidOperation, ROUND_FLOOR


def money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        if not n.is_finite() or not 0 <= n < Decimal("1000000000000"):
            return None
        rounded = n.quantize(Decimal("0.01"))
        return rounded if rounded == n and rounded < Decimal("1000000000000") else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _text(value):
    return str(value) if value is not None else None


def snapshot_price_facts(item):
    raw = item.get("sizes")
    currency = item.get("currencyIsoCode4217")
    editable = item.get("editableSizePrice")
    club = item.get("clubDiscount")
    result = {
        "currency": currency if isinstance(currency, str) and len(currency) == 3 else None,
        "editable_size": editable if type(editable) is bool else None,
        "club_discount": club if type(club) is int and 0 <= club <= 100 else None,
        "sizes": [],
        "complete": False,
    }
    if not isinstance(raw, list) or not 1 <= len(raw) <= 1000:
        return result
    valid = True
    seen = set()
    for size in raw:
        if not isinstance(size, dict):
            valid = False
            continue
        base = money(size.get("price"))
        discounted = money(size.get("discountedPrice"))
        club_price = money(size.get("clubDiscountedPrice"))
        sid = size.get("sizeID")
        if type(sid) is not int or not 1 <= sid < 2**63:
            sid = None
        elif sid in seen:
            valid = False
        else:
            seen.add(sid)
        label = size.get("techSizeName")
        if base is None or base <= 0 or discounted is None or discounted > base:
            valid = False
        result["sizes"].append({
            "size_id": sid, "size": label[:40] if isinstance(label,str) else "",
            "price": _text(base), "discounted": _text(discounted), "club_price": _text(club_price),
        })
    # Only ordinary uniform pricing can be treated as an item-wide fact
    # without the separate size endpoint. A list of editable sizes may be
    # partial; missing flag is not an implicit ordinary item.
    prices = {row["price"] for row in result["sizes"]}
    result["complete"] = (valid and len(result["sizes"]) == len(raw)
                          and result["editable_size"] is False
                          and len(prices) == 1 and result["currency"] == "RUB")
    return result


def _range(facts, key):
    rows = (facts or {}).get("sizes", [])
    values = [money(row.get(key)) for row in rows if isinstance(row,dict)]
    known = [n for n in values if n is not None]
    return (min(known),max(known)) if known else (None,None)


def base_range(facts):
    return _range(facts, "price")


def discounted_range(facts):
    return _range(facts, "discounted")


def club_range(facts):
    return _range(facts, "club_price")


def uniform_base(facts):
    if not isinstance(facts, dict) or facts.get("complete") is not True:
        return None
    low, high = base_range(facts)
    return low if low is not None and low > 0 and low == high else None


def target_meets_floor(price, discount, floor):
    if floor is None:
        return True
    return Decimal(price) * (100 - discount) >= Decimal(floor) * 100


def effective_ceiling(percent, floor, facts):
    base = uniform_base(facts)
    if floor is None or base is None:
        return percent
    calculated = ((base-Decimal(floor))*100/base).to_integral_value(rounding=ROUND_FLOOR)
    return min(percent, max(0, int(calculated)))


def floor_state(floor, facts):
    if floor is None:
        return "unset"
    base = uniform_base(facts)
    if base is None:
        return "unknown"
    if base < floor:
        return "base_below"
    actual, _ = discounted_range(facts)
    if actual is None:
        return "unknown"
    return "below" if actual < floor else "met"
