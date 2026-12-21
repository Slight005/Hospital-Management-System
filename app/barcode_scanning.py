"""Reusable barcode parsing and medicine/batch matching helpers."""

from calendar import monthrange
from datetime import date

from .stock_import import normalise_key


GROUP_SEPARATOR = "\x1d"


def _expiry_date(raw):
    if len(raw) != 6 or not raw.isdigit():
        return None
    year = 2000 + int(raw[:2])
    month = int(raw[2:4])
    day = int(raw[4:6])
    if not 1 <= month <= 12:
        return None
    try:
        if day == 0:
            return date(year, month, monthrange(year, month)[1])
        return date(year, month, day)
    except ValueError:
        return None


def _expiry_from_gs1(raw):
    if raw is None:
        return None
    return _expiry_date(raw)


def _parse_parenthesized(value):
    fields = {}
    index = 0
    while index < len(value):
        if value[index] != "(":
            return None
        closing = value.find(")", index + 1)
        if closing < 0:
            return None
        ai = value[index + 1:closing]
        start = closing + 1
        next_ai = value.find("(", start)
        end = len(value) if next_ai < 0 else next_ai
        if ai in ("01", "17"):
            fields[ai] = value[start:end]
        elif ai in ("10", "21"):
            fields[ai] = value[start:end].rstrip(GROUP_SEPARATOR)
        index = end
    if not fields:
        return None
    return fields


def _raw_fields(value):
    fields = {}
    index = 0
    while index < len(value):
        if value[index] == GROUP_SEPARATOR:
            index += 1
            continue
        ai = value[index:index + 2]
        if ai == "01":
            payload = value[index + 2:index + 16]
            if len(payload) != 14 or not payload.isdigit():
                return None
            fields["01"] = payload
            index += 16
        elif ai == "17":
            payload = value[index + 2:index + 8]
            if len(payload) != 6 or not payload.isdigit():
                return None
            fields["17"] = payload
            index += 8
        elif ai in ("10", "21"):
            start = index + 2
            separator = value.find(GROUP_SEPARATOR, start)
            if separator >= 0:
                fields[ai] = value[start:separator]
                index = separator + 1
                continue
            if ai == "10":
                # Without FNC1, a lot number is only separable from a following
                # fixed-width date when that date validates as a real calendar date.
                expiry_at = _find_expiry_ai(value, start)
                if expiry_at is not None:
                    fields["10"] = value[start:expiry_at]
                    index = expiry_at
                    continue
                remainder = value[start:]
                if "17" in remainder or "21" in remainder:
                    fields["10"] = None
                    fields["_batch_confident"] = False
                    index = len(value)
                    continue
            fields[ai] = value[start:]
            index = len(value)
        else:
            return None
    return fields


def _find_expiry_ai(value, start):
    for candidate in range(start, len(value) - 7):
        if value[candidate:candidate + 2] != "17":
            continue
        expiry = value[candidate + 2:candidate + 8]
        if _expiry_from_gs1(expiry) is None:
            continue
        suffix = value[candidate + 8:]
        if not suffix or suffix.startswith("21"):
            return candidate
    return None


def parse_gs1(raw):
    """Parse common GS1 AIs and return GTIN, batch, expiry and serial.

    The result includes ``batch_confident``; an ambiguous separator-less lot is
    deliberately not guessed.
    """
    value = (raw or "").strip()
    if value.startswith("]C1") or value.startswith("]d2"):
        value = value[3:]
    fields = _parse_parenthesized(value)
    if fields is None:
        fields = _raw_fields(value)
    if fields is None:
        return {"gtin": None, "batch": None, "expiry": None, "serial": None,
                "batch_confident": False}
    gtin = fields.get("01")
    expiry_raw = fields.get("17")
    batch = fields.get("10")
    has_lot = "10" in fields
    confident = fields.get("_batch_confident", True) and (not has_lot or bool(batch))
    # A variable-length field ending the string is unambiguous. An embedded
    # fixed AI without a separator is accepted only when its expiry validates.
    if has_lot and GROUP_SEPARATOR not in value and "(" not in value and expiry_raw and not batch:
        confident = False
    return {
        "gtin": gtin,
        "batch": batch if confident else None,
        "expiry": _expiry_from_gs1(expiry_raw),
        "serial": fields.get("21"),
        "batch_confident": confident,
    }


def barcode_candidates(gtin):
    """Return GTIN alternatives, including the common leading-zero EAN form."""
    if not gtin:
        return ()
    candidates = [gtin]
    if gtin.startswith("0") and len(gtin) > 1:
        candidates.append(gtin[1:])
    return tuple(candidates)


def match_medicine(medicines, barcode):
    """Match a barcode before the importer's name/strength/form identity."""
    keys = {normalise_key(candidate) for candidate in barcode_candidates(barcode)}
    return next(
        (medicine for medicine in medicines
         if normalise_key(medicine.get("barcode_sku")) in keys),
        None,
    )


def batch_duplicate(medicine_id, batch_no, existing_batches):
    """Use bulk import's case-insensitive medicine-plus-batch duplicate rule."""
    target = (int(medicine_id), normalise_key(batch_no))
    for item in existing_batches:
        if isinstance(item, dict):
            key = (int(item["medicine_id"]), normalise_key(item["batch_no"]))
        else:
            key = (int(item[0]), normalise_key(item[1]))
        if key == target:
            return True
    return False
