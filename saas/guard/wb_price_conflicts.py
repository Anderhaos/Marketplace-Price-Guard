"""Three-way comparison of explicit ordinary price/discount intent.

Unedited fields always follow WB. Conflict decisions are per field, never
a blind replacement of a whole product. No network or database here.
"""
from .wb_price_floor import target_meets_floor

FIELDS = (("price","Цена","₽"),("discount","Скидка","%"))


def rebase_rows(rows, observations, choices=None):
    """Return (new rows, conflicts). No writes are implied by this calculation."""
    new_rows, conflicts = [], []
    for row in rows:
        nm = row["nmID"]
        actual = observations[nm]
        merged = dict(row)
        fields=FIELDS
        if row.get("edit_kind")=="club":
            fields=(*fields,("clubDiscount","WB Клуб","%"))
        elif row.get("edit_kind")=="size":
            fields=(("price",f"Размер {row.get('size_label') or row['sizeID']}","₽"),FIELDS[1])
        for field,label,unit in fields:
            before, desired, wb = row["before_"+field], row["target_"+field], actual[field]
            merged["before_"+field] = wb
            merged.pop(field,None)
            target = wb
            if field in row and desired != wb:
                if wb == before:
                    target = desired
                else:
                    key = f"{nm}_{field}"
                    if choices is None:
                        conflicts.append({"key":key,"nm_id":nm,"field":field,"label":label,
                            "unit":unit,"before":before,"wb":wb,"nosale":desired})
                    elif choices[key] == "nosale":
                        target = desired
                if target != wb:
                    merged[field] = target
            merged["target_"+field] = target
        if "price" in merged or "discount" in merged or "clubDiscount" in merged:
            new_rows.append(merged)
    return new_rows, conflicts


def validate_rebased(rows):
    for row in rows:
        if not 0 <= row["target_discount"] <= row["limit"] or not target_meets_floor(
                row["target_price"],row["target_discount"],row.get("floor")):
            raise ValueError(f"WB {row['nmID']}: итоговая цена или скидка нарушает правило защиты.")
