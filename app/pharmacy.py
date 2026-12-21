from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import csv
from contextlib import contextmanager
from io import BytesIO, StringIO
import json
import uuid

import psycopg
from flask import (Blueprint, abort, current_app, flash, g, redirect,
                   jsonify, render_template, request, send_file, session, url_for)
from werkzeug.utils import secure_filename

from .auth import audit, roles_required
from .barcode_scanning import (
    barcode_candidates, batch_duplicate, match_medicine, parse_gs1,
)
from .db import fetch_all, fetch_one, get_db, transaction
from .invoicing import add_item, create_invoice, get_or_create_visit_invoice, recalculate
from .stock_import import (IMPORT_HEADERS, MAX_IMPORT_BYTES, ImportFileError,
                           EXPIRY_WARNING_MONTHS, _months_after, build_template, chunks,
                           json_value, parse_upload,
                           save_import_rows, summarize_rows, validate_rows)

bp = Blueprint("pharmacy", __name__, url_prefix="/pharmacy")
ROLES = ("pharmacist",)            # admin is always allowed
EXPIRY_WARN_DAYS = 90
SALE_ROWS = 8

# type -> (label, direction). Direction says whether stock goes up or down.
ADJUST_TYPES = {
    "damaged": ("Damaged", -1),
    "expired": ("Expired, written off", -1),
    "returned_to_supplier": ("Returned to supplier", -1),
    "adjustment_out": ("Count correction: remove stock", -1),
    "adjustment_in": ("Count correction: add stock", 1),
}
MOVEMENT_LABELS = {"received": "Received", "sold": "Sold over the counter",
                   "dispensed": "Dispensed to patient",
                   "bulk_import": "Bulk import",
                   "barcode_scan": "Barcode scan",
                   **{k: v[0] for k, v in ADJUST_TYPES.items()}}


class StockError(Exception):
    pass


class BarcodeScanError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


@bp.app_template_global()
def med_label(m):
    extra = " ".join(x for x in (m.get("strength"), m.get("form")) if x)
    return f"{m['name']} {extra}".strip()


@bp.app_template_global()
def movement_label(kind):
    return MOVEMENT_LABELS.get(kind, kind)


# ------------------------------------------------------------------ helpers

STOCK_SQL = """
SELECT med.id, med.name, med.brand, med.strength, med.form, med.unit, med.selling_price,
       med.min_stock_level, med.is_active,
       COALESCE(SUM(CASE WHEN bs.expiry_date >= CURRENT_DATE THEN bs.quantity_on_hand END), 0) AS sellable,
       COALESCE(SUM(CASE WHEN bs.expiry_date <  CURRENT_DATE THEN bs.quantity_on_hand END), 0) AS expired_qty,
       MIN(CASE WHEN bs.expiry_date >= CURRENT_DATE AND bs.quantity_on_hand > 0 THEN bs.expiry_date END) AS next_expiry
FROM medicines med
LEFT JOIN v_batch_stock bs ON bs.medicine_id = med.id
{where}
GROUP BY med.id, med.name, med.brand, med.strength, med.form, med.unit, med.selling_price,
         med.min_stock_level, med.is_active
ORDER BY med.name
"""

ALLOC_SQL = """
SELECT b.id, b.batch_no, b.expiry_date, COALESCE(SUM(m.quantity_change), 0) AS on_hand
FROM medicine_batches b
LEFT JOIN stock_movements m ON m.batch_id = b.id
WHERE b.medicine_id = %s AND b.expiry_date >= CURRENT_DATE
GROUP BY b.id, b.batch_no, b.expiry_date
HAVING COALESCE(SUM(m.quantity_change), 0) > 0
ORDER BY b.expiry_date, b.id
"""


def days_to(expiry):
    return (expiry - date.today()).days


def stock_flags(m):
    flags = []
    if m["sellable"] <= 0:
        flags.append(("out", "Out of stock"))
    elif m["min_stock_level"] and m["sellable"] <= m["min_stock_level"]:
        flags.append(("low", "Low stock"))
    if m["next_expiry"] and days_to(m["next_expiry"]) <= EXPIRY_WARN_DAYS:
        flags.append(("soon", "Expiring soon"))
    if m["expired_qty"] > 0:
        flags.append(("expired", "Expired stock"))
    return flags


def to_int(raw):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def parse_date(raw):
    try:
        return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_money(raw, label, errors):
    try:
        value = Decimal((raw or "").replace(",", "").strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        errors.append(f"{label} must be an amount, for example 150.00.")
        return None
    if not value.is_finite() or value < 0 or value > Decimal("9999999.99"):
        errors.append(f"{label} is not a valid amount.")
        return None
    return value


def parse_qty(raw, label, errors, high=100000):
    value = to_int((raw or "").strip())
    if value is None or not 1 <= value <= high:
        errors.append(f"{label} must be a whole number from 1 to {high}.")
        return None
    return value


def get_medicine(medicine_id):
    med = fetch_one("SELECT * FROM medicines WHERE id = %s", (medicine_id,))
    if med is None:
        abort(404)
    return med


def stock_out(cur, med, quantity, movement_type, ref_type, ref_id, invoice_id):
    """Take stock out, earliest expiry first, and add the charge to the invoice.
    Raises StockError if there is not enough unexpired stock."""
    cur.execute("SELECT id FROM medicine_batches WHERE medicine_id = %s FOR UPDATE", (med["id"],))
    cur.execute(ALLOC_SQL, (med["id"],))
    batches = cur.fetchall()
    remaining = quantity
    for b in batches:
        if remaining == 0:
            break
        take = min(remaining, int(b["on_hand"]))
        cur.execute(
            "INSERT INTO stock_movements (batch_id, medicine_id, movement_type, quantity_change, "
            "reference_type, reference_id, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (b["id"], med["id"], movement_type, -take, ref_type, ref_id, g.user["id"]))
        add_item(cur, invoice_id, "medicine", f"{med_label(med)} (batch {b['batch_no']})",
                 take, med["selling_price"], medicine_id=med["id"], batch_id=b["id"])
        remaining -= take
    if remaining > 0:
        raise StockError(f"Not enough {med_label(med)} in stock: {quantity - remaining} available, "
                         f"{quantity} needed.")


# ----------------------------------------------------------------- overview

@bp.route("/")
@roles_required(*ROLES)
def index():
    meds = fetch_all(STOCK_SQL.format(where=""))
    active = [m for m in meds if m["is_active"]]
    low = [m for m in active if m["min_stock_level"] and m["sellable"] <= m["min_stock_level"]]
    soon = [m for m in active if m["next_expiry"] and days_to(m["next_expiry"]) <= EXPIRY_WARN_DAYS]
    expired = [m for m in meds if m["expired_qty"] > 0]
    pending = fetch_one("SELECT COUNT(*) AS n FROM prescriptions WHERE status = 'pending'")["n"]
    return render_template("pharmacy/index.html", tab="overview", low=low, soon=soon,
                           expired=expired, pending=pending, medicine_count=len(active),
                           days=EXPIRY_WARN_DAYS, today=date.today())


# ---------------------------------------------------------------- medicines

@bp.route("/medicines")
@roles_required(*ROLES)
def medicines():
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        rows = fetch_all(STOCK_SQL.format(where="WHERE med.name LIKE %s OR med.brand LIKE %s"), (like, like))
    else:
        rows = fetch_all(STOCK_SQL.format(where=""))
    for m in rows:
        m["flags"] = stock_flags(m)
    return render_template("pharmacy/medicines.html", tab="medicines", meds=rows, q=q)


def parse_medicine_form(form, errors):
    data = {"name": (form.get("name") or "").strip()}
    if not data["name"]:
        errors.append("Enter the medicine name.")
    for key in ("brand", "strength", "form"):
        data[key] = (form.get(key) or "").strip() or None
    data["unit"] = (form.get("unit") or "").strip() or "unit"
    data["selling_price"] = parse_money(form.get("selling_price"), "Selling price", errors)
    data["min_stock_level"] = to_int((form.get("min_stock_level") or "0").strip())
    if data["min_stock_level"] is None or data["min_stock_level"] < 0:
        errors.append("Minimum stock must be a whole number, 0 or more.")
    return data


@bp.route("/medicines/new", methods=["GET", "POST"])
@roles_required(*ROLES)
def medicine_new():
    values, errors = {"unit": "unit", "min_stock_level": 0}, []
    if request.method == "POST":
        values = request.form.to_dict()
        data = parse_medicine_form(request.form, errors)
        if not errors and fetch_one(
                "SELECT id FROM medicines WHERE name = %s AND brand IS NOT DISTINCT FROM %s "
                "AND strength IS NOT DISTINCT FROM %s AND form IS NOT DISTINCT FROM %s",
                (data["name"], data["brand"], data["strength"], data["form"])):
            errors.append("This medicine is already in the list.")
        if not errors:
            with transaction(sync_user=False) as cur:
                cur.execute(
                    "INSERT INTO medicines (name, brand, strength, form, unit, selling_price, min_stock_level) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (data["name"], data["brand"], data["strength"], data["form"], data["unit"],
                     data["selling_price"], data["min_stock_level"]))
                medicine_id = cur.fetchone()["id"]
            audit("create", "medicine", medicine_id)
            flash(f"{data['name']} added. Receive its first stock next.", "ok")
            return redirect(url_for("pharmacy.receive", medicine_id=medicine_id))
    return render_template("pharmacy/medicine_form.html", tab="medicines", title="Add a medicine",
                           values=values, errors=errors, editing=False)


@bp.route("/medicines/<int:medicine_id>/edit", methods=["GET", "POST"])
@roles_required(*ROLES)
def medicine_edit(medicine_id):
    med = get_medicine(medicine_id)
    values, errors = dict(med), []
    if request.method == "POST":
        values = request.form.to_dict()
        data = parse_medicine_form(request.form, errors)
        if not errors and fetch_one(
                "SELECT id FROM medicines WHERE name = %s AND brand IS NOT DISTINCT FROM %s "
                "AND strength IS NOT DISTINCT FROM %s AND form IS NOT DISTINCT FROM %s AND id <> %s",
                (data["name"], data["brand"], data["strength"], data["form"], medicine_id)):
            errors.append("Another medicine with these details is already in the list.")
        if not errors:
            is_active = 1 if request.form.get("is_active") else 0
            is_admin = g.user["role"] == "admin"
            price_violation = None
            with transaction(sync_user=False) as cur:
                cur.execute("SELECT selling_price FROM medicines WHERE id = %s FOR UPDATE", (medicine_id,))
                locked_med = cur.fetchone()
                if locked_med is None:
                    abort(404)
                original_price = Decimal(locked_med["selling_price"])
                max_price = (original_price * Decimal("1.5")).quantize(Decimal("0.01"))
                requested_price = data["selling_price"]
                if not is_admin and (requested_price < original_price or requested_price > max_price):
                    price_violation = (original_price, max_price, requested_price)
                else:
                    cur.execute(
                        "UPDATE medicines SET name=%s, brand=%s, strength=%s, form=%s, unit=%s, "
                        "selling_price=%s, min_stock_level=%s, is_active=%s WHERE id=%s",
                        (data["name"], data["brand"], data["strength"], data["form"], data["unit"],
                         requested_price, data["min_stock_level"], is_active, medicine_id))
            if price_violation:
                original_price, max_price, requested_price = price_violation
                with transaction() as cur:
                    cur.execute(
                        "SELECT id FROM users WHERE id = %s AND is_active = 1 "
                        "AND is_deleted = FALSE FOR UPDATE",
                        (g.user["id"],),
                    )
                    if cur.fetchone() is None:
                        raise RuntimeError("The submitting staff account is no longer active.")
                    cur.execute(
                        "INSERT INTO medicine_price_requests "
                        "(medicine_id, medicine_name, original_price, requested_price, "
                        "submitted_by_id, submitted_by_name, submitted_by_username) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                        (medicine_id, med["name"], original_price, requested_price,
                         g.user["id"], g.user["full_name"], g.user["username"]),
                    )
                    request_id = cur.fetchone()["id"]
                    cur.execute(
                        "UPDATE users SET is_active = 0, price_review_request_id = %s, "
                        "price_review_status = 'pending', updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = %s AND is_active = 1",
                        (request_id, g.user["id"]),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError("The submitting staff account could not be disabled.")
                    audit(
                        "price_change_flagged", "medicine", medicine_id,
                        {"request_id": request_id, "original_price": str(original_price),
                         "maximum_allowed": str(max_price), "requested_price": str(requested_price)},
                        cur=cur,
                    )
                session.clear()
                flash(
                    "The requested price is outside the allowed range. Your account is disabled "
                    "while an administrator reviews the request.",
                    "error",
                )
                return redirect(url_for("auth.login"))
            audit("update", "medicine", medicine_id, {"selling_price": str(data["selling_price"])})
            flash("Medicine updated.", "ok")
            return redirect(url_for("pharmacy.medicine_detail", medicine_id=medicine_id))
    return render_template("pharmacy/medicine_form.html", tab="medicines", title=f"Edit {med['name']}",
                           values=values, errors=errors, editing=True,
                           is_admin=g.user["role"] == "admin",
                           base_price=Decimal(med["selling_price"]),
                           max_price=(Decimal(med["selling_price"]) * Decimal("1.5")).quantize(Decimal("0.01")))


@bp.route("/medicines/<int:medicine_id>")
@roles_required(*ROLES)
def medicine_detail(medicine_id):
    med = get_medicine(medicine_id)
    batches = fetch_all(
        "SELECT bs.batch_id, bs.batch_no, bs.expiry_date, bs.purchase_price, bs.quantity_on_hand, "
        "b.received_date, s.name AS supplier FROM v_batch_stock bs "
        "JOIN medicine_batches b ON b.id = bs.batch_id LEFT JOIN suppliers s ON s.id = b.supplier_id "
        "WHERE bs.medicine_id = %s ORDER BY (bs.quantity_on_hand = 0), bs.expiry_date", (medicine_id,))
    sellable = expired_qty = 0
    for b in batches:
        qty = int(b["quantity_on_hand"])
        if qty <= 0:
            b["status"] = "empty"
        elif b["expiry_date"] < date.today():
            b["status"], expired_qty = "expired", expired_qty + qty
        else:
            b["status"] = "soon" if days_to(b["expiry_date"]) <= EXPIRY_WARN_DAYS else "ok"
            sellable += qty
    moves = fetch_all(
        "SELECT m.created_at, m.movement_type, m.quantity_change, m.notes, b.batch_no, u.full_name AS by_user "
        "FROM stock_movements m JOIN medicine_batches b ON b.id = m.batch_id JOIN users u ON u.id = m.created_by "
        "WHERE m.medicine_id = %s ORDER BY m.id DESC LIMIT 15", (medicine_id,))
    return render_template("pharmacy/medicine_detail.html", tab="medicines", med=med, batches=batches,
                           sellable=sellable, expired_qty=expired_qty, moves=moves)


# ------------------------------------------------------------ receive stock

@bp.route("/receive", methods=["GET", "POST"])
@roles_required(*ROLES)
def receive():
    meds = fetch_all("SELECT id, name, brand, strength, form FROM medicines WHERE is_active = 1 ORDER BY name")
    suppliers = fetch_all("SELECT id, name FROM suppliers WHERE is_active = 1 ORDER BY name")
    values, errors = {"medicine_id": request.args.get("medicine_id"),
                      "received_date": date.today().isoformat()}, []
    if request.method == "POST":
        values = request.form.to_dict()
        medicine_id = to_int(values.get("medicine_id"))
        if not any(m["id"] == medicine_id for m in meds):
            errors.append("Choose a medicine.")
        batch_no = (values.get("batch_no") or "").strip()
        if not batch_no or len(batch_no) > 60:
            errors.append("Enter the batch number from the pack.")
        expiry = parse_date(values.get("expiry_date"))
        if expiry is None:
            errors.append("Enter the expiry date.")
        elif expiry <= date.today():
            errors.append("The expiry date must be in the future. Expired stock cannot be received.")
        received = parse_date(values.get("received_date"))
        if received is None or received > date.today():
            errors.append("The received date cannot be empty or in the future.")
        price = parse_money(values.get("purchase_price"), "Purchase price", errors)
        qty = parse_qty(values.get("quantity"), "Quantity", errors)
        supplier_id = to_int(values.get("supplier_id"))
        if supplier_id and not any(s["id"] == supplier_id for s in suppliers):
            errors.append("Choose a supplier from the list.")
        if not errors and fetch_one("SELECT id FROM medicine_batches WHERE medicine_id = %s AND batch_no = %s",
                                    (medicine_id, batch_no)):
            errors.append("This batch number is already recorded for this medicine. "
                          "To add stock to it, use Adjust on the batch.")
        if not errors:
            with transaction() as cur:
                cur.execute(
                    "INSERT INTO medicine_batches (medicine_id, batch_no, expiry_date, purchase_price, "
                    "supplier_id, received_date, quantity_received) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (medicine_id, batch_no, expiry, price, supplier_id or None, received, qty))
                batch_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO stock_movements (batch_id, medicine_id, movement_type, quantity_change, "
                    "reference_type, reference_id, notes, created_by) VALUES (%s,%s,'received',%s,'batch',%s,%s,%s)",
                    (batch_id, medicine_id, qty, batch_id, "Stock received", g.user["id"]))
            audit("receive", "batch", batch_id, {"quantity": qty})
            flash(f"Received {qty} units, batch {batch_no}.", "ok")
            return redirect(url_for("pharmacy.medicine_detail", medicine_id=medicine_id))
    return render_template("pharmacy/receive.html", tab="receive", meds=meds, suppliers=suppliers,
                           values=values, errors=errors, today=date.today().isoformat())


# ------------------------------------------------------- barcode stock receive

@bp.route("/stock/scan")
@roles_required(*ROLES)
def stock_scan():
    return render_template("pharmacy/scan_stock.html", tab="scan_stock")


@bp.route("/stock/scan/lookup", methods=["POST"])
@roles_required(*ROLES)
def stock_scan_lookup():
    payload = request.get_json()
    if not isinstance(payload, dict) or not isinstance(payload.get("barcode"), str):
        return jsonify(error="Enter or scan a barcode."), 400
    raw = payload["barcode"].strip()
    if not raw or len(raw) > 250:
        return jsonify(error="Barcode input must contain 1 to 250 characters."), 400
    parsed = parse_gs1(raw)
    candidates = barcode_candidates(parsed["gtin"]) if parsed["gtin"] else (raw,)
    placeholders = ",".join("%s" for _ in candidates)
    medicines = fetch_all(
        "SELECT med.id, med.name, med.generic_name, med.brand, med.strength, med.form, "
        "med.unit, med.barcode_sku, med.selling_price, med.min_stock_level, "
        "COALESCE((SELECT b.purchase_price FROM medicine_batches b "
        "WHERE b.medicine_id=med.id ORDER BY b.id DESC LIMIT 1), 0) AS buying_price "
        "FROM medicines med WHERE med.barcode_sku IN (" + placeholders + ") "
        "ORDER BY med.id LIMIT 2",
        candidates,
    )
    if len(medicines) > 1:
        return jsonify(error="This GTIN matches more than one medicine. Ask an administrator to resolve it."), 409
    medicine = match_medicine(medicines, parsed["gtin"] or raw)
    return jsonify({
        "medicine": medicine,
        "barcode": medicine["barcode_sku"] if medicine else (parsed["gtin"] or raw),
        "gs1": {
            "gtin": parsed["gtin"],
            "batch": parsed["batch"],
            "expiry": parsed["expiry"].isoformat() if parsed["expiry"] else None,
            "batch_confident": parsed["batch_confident"],
        },
    })


@bp.route("/stock/scan/register", methods=["POST"])
@roles_required(*ROLES)
def stock_scan_register():
    payload = request.get_json()
    if not isinstance(payload, dict):
        return jsonify(error="Medicine details are required."), 400
    barcode_raw = payload.get("barcode")
    name_raw = payload.get("name")
    if not isinstance(barcode_raw, str) or not isinstance(name_raw, str):
        return jsonify(error="Enter a medicine name and barcode."), 400
    barcode = barcode_raw.strip()
    name = name_raw.strip()
    errors = []
    if not barcode or len(barcode) > 100:
        errors.append("Barcode must contain 1 to 100 characters.")
    if not name or len(name) > 150:
        errors.append("Medicine name must contain 1 to 150 characters.")
    selling_price = parse_money(str(payload.get("selling_price", "")), "Selling price", errors)
    minimum = to_int(str(payload.get("min_stock_level", 0)))
    if minimum is None or not 0 <= minimum <= 1000000:
        errors.append("Minimum stock level must be a whole number from 0 to 1,000,000.")
    fields = {}
    for field, limit in (("generic_name", 150), ("form", 50), ("strength", 50), ("unit", 30)):
        raw_value = payload.get(field, "")
        if not isinstance(raw_value, str):
            errors.append(f"{field.replace('_', ' ').title()} must be text.")
            raw_value = ""
        value = raw_value.strip()
        if len(value) > limit:
            errors.append(f"{field.replace('_', ' ').title()} must be {limit} characters or fewer.")
        fields[field] = value or ("unit" if field == "unit" else None)
    if errors:
        return jsonify(error=" ".join(errors)), 400
    try:
        with transaction() as cur:
            cur.execute("SELECT id FROM medicines WHERE barcode_sku=%s FOR UPDATE", (barcode,))
            existing = cur.fetchone()
            if existing:
                return jsonify(
                    error="This barcode is already registered. Scan it again to load the medicine."
                ), 409
            cur.execute(
                "INSERT INTO medicines (name,generic_name,strength,form,unit,barcode_sku,"
                "selling_price,min_stock_level) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (name, fields["generic_name"], fields["strength"], fields["form"], fields["unit"],
                 barcode, selling_price, minimum),
            )
            medicine_id = cur.fetchone()["id"]
            cur.execute("SELECT id, name, generic_name, brand, strength, form, unit, barcode_sku, "
                        "selling_price, min_stock_level, 0.00 AS buying_price "
                        "FROM medicines WHERE id=%s", (medicine_id,))
            medicine = cur.fetchone()
    except psycopg.IntegrityError:
        return jsonify(
            error="This barcode was just registered. Scan it again to load the medicine."
        ), 409
    audit("create", "medicine", medicine["id"],
          {"barcode_sku": barcode, "source": "barcode_scan"})
    return jsonify(medicine=medicine), 201


@bp.route("/stock/scan/save", methods=["POST"])
@roles_required(*ROLES)
def stock_scan_save():
    payload = request.get_json()
    if not isinstance(payload, dict):
        return jsonify(error="The receiving list is invalid."), 400
    try:
        session_key = str(uuid.UUID(payload.get("session_key", "")))
    except (ValueError, TypeError, AttributeError):
        return jsonify(error="Refresh the page and try saving again."), 400
    rows = payload.get("items")
    if not isinstance(rows, list) or not rows or len(rows) > 500:
        return jsonify(error="Add between 1 and 500 items before saving."), 400

    clean_rows = []
    batch_keys = []
    selling_prices = {}
    for row in rows:
        if not isinstance(row, dict):
            return jsonify(error="An item in the receiving list is invalid."), 400
        medicine_id = to_int(row.get("medicine_id"))
        batch_raw = row.get("batch_no")
        barcode_raw = row.get("barcode")
        if not isinstance(batch_raw, str) or not isinstance(barcode_raw, str):
            return jsonify(error="A batch number and barcode are required."), 400
        expiry_raw = row.get("expiry_date")
        if not isinstance(expiry_raw, str):
            return jsonify(error="Enter a valid expiry date."), 400
        batch_no = batch_raw.strip()
        expiry = parse_date(expiry_raw)
        barcode = barcode_raw.strip()
        errors = []
        quantity = parse_qty(str(row.get("quantity", "")), "Quantity", errors)
        buying_price = parse_money(str(row.get("buying_price", "")), "Buying price", errors)
        selling_price = parse_money(str(row.get("selling_price", "")), "Selling price", errors)
        if medicine_id is None:
            errors.append("A medicine could not be identified.")
        if not barcode or len(barcode) > 100:
            errors.append("A valid medicine barcode is required.")
        if not batch_no or len(batch_no) > 60:
            errors.append("Enter a batch number of 1 to 60 characters.")
        if expiry is None:
            errors.append("Enter a valid expiry date.")
        elif expiry <= date.today():
            errors.append("Expired items cannot be received.")
        if errors:
            return jsonify(error=" ".join(errors)), 400
        if batch_duplicate(medicine_id, batch_no, batch_keys):
            return jsonify(error=f"Batch {batch_no} is listed more than once for this medicine."), 409
        batch_keys.append((medicine_id, batch_no))
        if medicine_id in selling_prices and selling_prices[medicine_id] != selling_price:
            return jsonify(
                error="Use the same selling price for every batch of one medicine in a scan session."
            ), 400
        selling_prices[medicine_id] = selling_price
        clean_rows.append({
            "medicine_id": medicine_id, "barcode": barcode, "batch_no": batch_no,
            "expiry": expiry, "quantity": quantity, "buying_price": buying_price,
            "selling_price": selling_price,
        })

    try:
        with transaction() as cur:
            cur.execute(
                "INSERT INTO pharmacy_scan_sessions (session_key,created_by,status) "
                "VALUES (%s,%s,'saving') ON CONFLICT (session_key) DO NOTHING",
                (session_key, g.user["id"]),
            )
            cur.execute("SELECT id, created_by, status, result_json FROM pharmacy_scan_sessions "
                        "WHERE session_key=%s FOR UPDATE", (session_key,))
            scan_session = cur.fetchone()
            if scan_session["created_by"] != g.user["id"]:
                raise BarcodeScanError("This scan session belongs to another user.", 403)
            if scan_session["status"] == "saved":
                saved_result = json_value(scan_session["result_json"])
                saved_result["already_saved"] = True
                return jsonify(saved_result)

            result_items = []
            expiry_warnings = []
            locked_medicines = {}
            existing_batches = {}
            for row in clean_rows:
                medicine_id = row["medicine_id"]
                if medicine_id not in locked_medicines:
                    cur.execute("SELECT id,name,barcode_sku,selling_price,is_active FROM medicines "
                                "WHERE id=%s FOR UPDATE", (medicine_id,))
                    locked_medicines[medicine_id] = cur.fetchone()
                medicine = locked_medicines[medicine_id]
                if medicine is None or not medicine["is_active"]:
                    raise BarcodeScanError("A medicine in the list is unavailable or inactive.")
                if medicine["barcode_sku"].casefold() != row["barcode"].casefold():
                    raise BarcodeScanError("A barcode no longer matches its registered medicine.")
                if g.user["role"] != "admin":
                    current_price = Decimal(medicine["selling_price"])
                    maximum = (current_price * Decimal("1.5")).quantize(Decimal("0.01"))
                    if (row["selling_price"] < current_price
                            or row["selling_price"] > maximum):
                        raise BarcodeScanError(
                            f"The selling price for {medicine['name']} requires admin approval.",
                            403,
                        )
                if medicine_id not in existing_batches:
                    cur.execute("SELECT medicine_id,batch_no FROM medicine_batches "
                                "WHERE medicine_id=%s FOR UPDATE", (medicine_id,))
                    existing_batches[medicine_id] = cur.fetchall()
                if batch_duplicate(medicine_id, row["batch_no"], existing_batches[medicine_id]):
                    raise BarcodeScanError(
                        f"Batch {row['batch_no']} already exists for {medicine['name']}."
                    )

            for row in clean_rows:
                medicine = locked_medicines[row["medicine_id"]]
                if row["expiry"] <= _months_after(date.today(), EXPIRY_WARNING_MONTHS):
                    expiry_warnings.append(
                        f"{medicine['name']} batch {row['batch_no']} expires within six months."
                    )
                cur.execute(
                    "UPDATE medicines SET selling_price=%s WHERE id=%s",
                    (row["selling_price"], row["medicine_id"]),
                )
                cur.execute(
                    "INSERT INTO medicine_batches (medicine_id,batch_no,expiry_date,purchase_price,"
                    "received_date,quantity_received) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                    (row["medicine_id"], row["batch_no"], row["expiry"], row["buying_price"],
                     date.today(), row["quantity"]),
                )
                batch_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO stock_movements (batch_id,medicine_id,movement_type,"
                    "quantity_change,reference_type,reference_id,notes,created_by) "
                    "VALUES (%s,%s,'barcode_scan',%s,'barcode_scan',%s,%s,%s)",
                    (batch_id, row["medicine_id"], row["quantity"], scan_session["id"],
                     f"Scan session {session_key}", g.user["id"]),
                )
                result_items.append({
                    "medicine": medicine["name"], "batch": row["batch_no"],
                    "quantity": row["quantity"],
                })
            result = {"session_id": scan_session["id"], "items": result_items,
                      "added_count": len(result_items), "warnings": expiry_warnings}
            cur.execute(
                "UPDATE pharmacy_scan_sessions SET status='saved',result_json=%s::jsonb,"
                "saved_at=CURRENT_TIMESTAMP "
                "WHERE id=%s",
                (json.dumps(result, ensure_ascii=False), scan_session["id"]),
            )
            cur.execute(
                "INSERT INTO audit_log (user_id,action,entity,entity_id,details,ip_address) "
                "VALUES (%s,'barcode_stock_in','pharmacy_scan_session',%s,%s::jsonb,%s)",
                (g.user["id"], scan_session["id"],
                 json.dumps({"added_count": len(result_items), "session_key": session_key}),
                 request.remote_addr),
            )
    except BarcodeScanError as exc:
        return jsonify(error=str(exc)), exc.status
    except psycopg.errors.UniqueViolation as exc:
        if exc.sqlstate == "23505":
            return jsonify(
                error="A batch was received by another user at the same time. Reload the list and try again."
            ), 409
        current_app.logger.exception("Barcode stock session %s failed; transaction rolled back.",
                                     session_key)
        return jsonify(error="The stock was not saved. Please try again or contact an administrator."), 500
    except psycopg.Error:
        current_app.logger.exception("Barcode stock session %s failed; transaction rolled back.",
                                     session_key)
        return jsonify(error="The stock was not saved. Please try again or contact an administrator."), 500

    try:
        audit("barcode_stock_in", "pharmacy_scan_session", result["session_id"],
              {"added_count": result["added_count"], "session_key": session_key})
    except psycopg.Error:
        current_app.logger.exception("Barcode stock saved but audit failed for session %s.",
                                     session_key)
        result["audit_warning"] = "Stock was saved, but the activity log needs administrator review."
    return jsonify(result)


# ------------------------------------------------------- adjust / write off

@bp.route("/batches/<int:batch_id>/adjust", methods=["GET", "POST"])
@roles_required(*ROLES)
def adjust(batch_id):
    batch = fetch_one(
        "SELECT bs.batch_id, bs.batch_no, bs.expiry_date, bs.quantity_on_hand, bs.medicine_id, "
        "med.name, med.strength, med.form FROM v_batch_stock bs "
        "JOIN medicines med ON med.id = bs.medicine_id WHERE bs.batch_id = %s", (batch_id,))
    if batch is None:
        abort(404)
    values, errors = {}, []
    if request.method == "POST":
        values = request.form.to_dict()
        kind = values.get("kind")
        if kind not in ADJUST_TYPES:
            errors.append("Choose what happened to the stock.")
        qty = parse_qty(values.get("quantity"), "Quantity", errors)
        notes = (values.get("notes") or "").strip()
        if len(notes) < 3:
            errors.append("Write a short reason, for example “dropped and broken” or “stock count”.")
        if not errors:
            try:
                with transaction() as cur:
                    cur.execute("SELECT id FROM medicine_batches WHERE id = %s FOR UPDATE", (batch_id,))
                    cur.execute("SELECT COALESCE(SUM(quantity_change), 0) AS n FROM stock_movements "
                                "WHERE batch_id = %s", (batch_id,))
                    on_hand = int(cur.fetchone()["n"])
                    direction = ADJUST_TYPES[kind][1]
                    if direction < 0 and qty > on_hand:
                        raise StockError(f"Only {on_hand} units are in this batch.")
                    cur.execute(
                        "INSERT INTO stock_movements (batch_id, medicine_id, movement_type, quantity_change, "
                        "reference_type, notes, created_by) VALUES (%s,%s,%s,%s,'batch',%s,%s)",
                        (batch_id, batch["medicine_id"], kind, direction * qty, notes, g.user["id"]))
                audit("adjust", "batch", batch_id, {"type": kind, "quantity": qty})
                flash("Stock updated.", "ok")
                return redirect(url_for("pharmacy.medicine_detail", medicine_id=batch["medicine_id"]))
            except StockError as e:
                errors.append(str(e))
    return render_template("pharmacy/adjust.html", tab="medicines", batch=batch, values=values,
                           errors=errors, types=ADJUST_TYPES)


# ------------------------------------------------------------ stock history

@bp.route("/movements")
@roles_required(*ROLES)
def movements():
    kind = request.args.get("type") or ""
    medicine_id = to_int(request.args.get("medicine_id"))
    sql = ("SELECT m.created_at, m.movement_type, m.quantity_change, m.notes, med.id AS medicine_id, "
           "med.name, med.strength, med.form, b.batch_no, u.full_name AS by_user "
           "FROM stock_movements m JOIN medicines med ON med.id = m.medicine_id "
           "JOIN medicine_batches b ON b.id = m.batch_id JOIN users u ON u.id = m.created_by WHERE 1=1")
    params = []
    if kind in MOVEMENT_LABELS:
        sql += " AND m.movement_type = %s"
        params.append(kind)
    else:
        kind = ""
    if medicine_id:
        sql += " AND m.medicine_id = %s"
        params.append(medicine_id)
    rows = fetch_all(sql + " ORDER BY m.id DESC LIMIT 200", params)
    return render_template("pharmacy/movements.html", tab="movements", rows=rows, kind=kind,
                           labels=MOVEMENT_LABELS, medicine_id=medicine_id)


# ---------------------------------------------------------- bulk stock import

IMPORT_PAGE_SIZE = 100
IMPORT_LOCK_NAME = "slight_medical_centre_stock_import"


@contextmanager
def _stock_import_lock():
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)::bigint) AS acquired", (IMPORT_LOCK_NAME,))
        acquired = cur.fetchone()["acquired"]
    if not acquired:
        raise RuntimeError("Another stock import is being confirmed. Please try again.")
    try:
        yield
    finally:
        try:
            with db.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s)::bigint) AS released", (IMPORT_LOCK_NAME,))
                released = cur.fetchone()["released"]
            if not released:
                current_app.logger.error("Could not release the stock import advisory lock.")
        except psycopg.Error:
            current_app.logger.exception("Could not release the stock import advisory lock.")


def _import_for_user(import_id):
    sql = ("SELECT * FROM medicine_import_batches WHERE id = %s")
    params = [import_id]
    if g.user["role"] != "admin":
        sql += " AND created_by = %s"
        params.append(g.user["id"])
    record = fetch_one(sql, params)
    if record is None:
        abort(404)
    return record


def _import_inventory(parsed_rows):
    medicines = fetch_all(
        "SELECT id, name, generic_name, brand, strength, form, unit, barcode_sku, "
        "selling_price, min_stock_level, reorder_level, is_active FROM medicines ORDER BY id"
    )
    suppliers = fetch_all("SELECT id, name FROM suppliers WHERE is_active = 1 ORDER BY name")
    batch_numbers = sorted({
        row["source_data"].get("Batch number", "").strip()
        for row in parsed_rows
        if row["source_data"].get("Batch number", "").strip()
    })
    existing_batches = []
    for group in chunks(batch_numbers, 500):
        placeholders = ",".join("%s" for _ in group)
        existing_batches.extend(fetch_all(
            "SELECT medicine_id, batch_no FROM medicine_batches "
            f"WHERE batch_no IN ({placeholders})", group
        ))
    return medicines, existing_batches, suppliers


def _store_import_preview(filename, rows, summary):
    with transaction() as cur:
        cur.execute(
            "INSERT INTO medicine_import_batches (created_by, source_filename, status, total_rows, "
            "valid_rows, error_rows, new_medicines, existing_medicines) "
            "VALUES (%s,%s,'preview',%s,%s,%s,%s,%s) RETURNING id",
            (g.user["id"], filename, summary["total_rows"], summary["valid_rows"],
             summary["error_rows"], summary["new_medicines"], summary["existing_medicines"]),
        )
        import_id = cur.fetchone()["id"]
        row_values = [
            (
                import_id, row["row_number"], row["status"], row["medicine_action"],
                row["medicine_key"], row["medicine_id"],
                json.dumps(row["source_data"], ensure_ascii=False),
                json.dumps(row["normalized_data"], ensure_ascii=False),
                json.dumps(row["messages"], ensure_ascii=False),
            )
            for row in rows
        ]
        for group in chunks(row_values):
            cur.executemany(
                "INSERT INTO medicine_import_rows (import_id, row_number, status, medicine_action, "
                "medicine_key, medicine_id, source_data, normalized_data, messages) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb)",
                group,
            )
    return import_id


def _load_import_rows(import_id, status=None):
    sql = (
        "SELECT id, row_number, status, medicine_action, medicine_key, medicine_id, "
        "source_data, normalized_data, messages FROM medicine_import_rows WHERE import_id = %s"
    )
    params = [import_id]
    if status:
        sql += " AND status = %s"
        params.append(status)
    return fetch_all(sql + " ORDER BY row_number", params)


def _decode_import_row(row):
    row["source_data"] = json_value(row["source_data"]) or {}
    row["normalized_data"] = json_value(row["normalized_data"]) or {}
    row["messages"] = json_value(row["messages"]) or []
    return row


def _csv_safe(value):
    value = "" if value is None else str(value)
    if value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _audit_import_event(action, import_id, details=None):
    try:
        audit(action, "medicine_import", import_id, details)
    except psycopg.Error:
        current_app.logger.exception(
            "Stock import %s state was saved in PostgreSQL, but its audit event could not be recorded.",
            import_id,
        )
        flash(
            "The import status was saved, but its audit entry could not be recorded. "
            "Please notify an administrator.",
            "error",
        )


@bp.route("/imports/template/<file_format>")
@roles_required(*ROLES)
def stock_import_template(file_format):
    try:
        content = build_template(file_format)
    except ImportFileError:
        abort(404)
    extension = "csv" if file_format == "csv" else "xlsx"
    mimetype = "text/csv; charset=utf-8" if extension == "csv" else (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return send_file(
        BytesIO(content),
        mimetype=mimetype,
        as_attachment=True,
        download_name=f"slight-medical-centre-stock-import-template.{extension}",
    )


@bp.route("/imports/new", methods=["GET", "POST"])
@roles_required(*ROLES)
def stock_import_new():
    errors = []
    if request.method == "POST":
        if request.content_length and request.content_length > MAX_IMPORT_BYTES + 256 * 1024:
            errors.append("The upload is too large. Files must be 16 MB or smaller.")
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            errors.append("Choose a CSV or XLSX file.")
        if not errors:
            filename = secure_filename(upload.filename)[:255]
            content = upload.stream.read(MAX_IMPORT_BYTES + 1)
            try:
                parsed_rows = parse_upload(content, filename)
                medicines, batches, suppliers = _import_inventory(parsed_rows)
                results = validate_rows(
                    parsed_rows, medicines, batches, suppliers, g.user["role"]
                )
                summary = summarize_rows(results)
                import_id = _store_import_preview(filename, results, summary)
                _audit_import_event("preview", import_id, summary)
                return redirect(url_for("pharmacy.stock_import_preview", import_id=import_id))
            except ImportFileError as exc:
                errors.append(str(exc))
    return render_template("pharmacy/import_new.html", tab="import", errors=errors)


@bp.route("/imports")
@roles_required(*ROLES)
def stock_import_history():
    where = "" if g.user["role"] == "admin" else "WHERE i.created_by = %s"
    params = () if g.user["role"] == "admin" else (g.user["id"],)
    rows = fetch_all(
        "SELECT i.id, i.source_filename, i.status, i.total_rows, i.valid_rows, i.error_rows, "
        "i.created_count, i.updated_count, i.skipped_count, i.failed_count, i.created_at, "
        "i.completed_at, u.full_name AS created_by_name "
        "FROM medicine_import_batches i JOIN users u ON u.id = i.created_by "
        f"{where} ORDER BY i.id DESC LIMIT 100",
        params,
    )
    return render_template("pharmacy/import_history.html", tab="import_history", rows=rows)


@bp.route("/imports/<int:import_id>", methods=["GET", "POST"])
@roles_required(*ROLES)
def stock_import_preview(import_id):
    record = _import_for_user(import_id)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "cancel":
            cancelled = False
            with transaction() as cur:
                cur.execute(
                    "SELECT status FROM medicine_import_batches WHERE id = %s FOR UPDATE",
                    (import_id,),
                )
                locked = cur.fetchone()
                if locked is None or locked["status"] != "preview":
                    flash("This preview is no longer available to cancel.", "warn")
                else:
                    cur.execute(
                        "UPDATE medicine_import_batches SET status='cancelled', completed_at=CURRENT_TIMESTAMP "
                        "WHERE id=%s", (import_id,)
                    )
                    cancelled = True
            if cancelled:
                _audit_import_event("cancel", import_id)
            return redirect(url_for("pharmacy.stock_import_history"))
        if action != "import":
            abort(400)
        if record["status"] != "preview":
            flash("This import has already been processed.", "warn")
            return redirect(url_for("pharmacy.stock_import_preview", import_id=import_id))
        try:
            with _stock_import_lock():
                with transaction() as cur:
                    cur.execute(
                        "SELECT status, source_filename, total_rows, error_rows "
                        "FROM medicine_import_batches WHERE id = %s FOR UPDATE",
                        (import_id,),
                    )
                    locked = cur.fetchone()
                    if locked is None or locked["status"] != "preview":
                        flash("This import has already been processed.", "warn")
                        return redirect(url_for("pharmacy.stock_import_preview", import_id=import_id))
                    staged = [_decode_import_row(row) for row in _load_import_rows(import_id)]
                    counts = save_import_rows(
                        cur, import_id, locked["source_filename"], g.user["id"],
                        g.user["role"], staged
                    )
                    cur.execute(
                        "UPDATE medicine_import_batches SET status='imported', completed_at=CURRENT_TIMESTAMP, "
                        "created_count=%s, updated_count=%s, skipped_count=%s, failed_count=%s "
                        "WHERE id=%s",
                        (counts["created_count"], counts["updated_count"],
                         counts["skipped_count"], counts["failed_count"], import_id),
                    )
            _audit_import_event("bulk_import", import_id, counts)
            return redirect(url_for("pharmacy.stock_import_result", import_id=import_id))
        except (psycopg.Error, RuntimeError):
            current_app.logger.exception("Stock import %s failed; database transaction rolled back.", import_id)
            with transaction() as cur:
                cur.execute(
                    "UPDATE medicine_import_batches SET status='failed', completed_at=CURRENT_TIMESTAMP, "
                    "skipped_count=error_rows, failed_count=valid_rows "
                    "WHERE id=%s AND status='preview'",
                    (import_id,),
                )
            _audit_import_event(
                "bulk_import_failed", import_id, {"failed_count": record["valid_rows"]}
            )
            flash("The import failed and no stock changes were saved. Contact an administrator if it happens again.", "error")
            return redirect(url_for("pharmacy.stock_import_result", import_id=import_id))

    if record["status"] != "preview":
        if record["status"] == "imported" or record["status"] == "failed":
            return redirect(url_for("pharmacy.stock_import_result", import_id=import_id))
        return redirect(url_for("pharmacy.stock_import_history"))

    status_filter = request.args.get("status", "")
    if status_filter not in ("", "ok", "warning", "error"):
        abort(400)
    page = max(to_int(request.args.get("page")) or 1, 1)
    where = "import_id = %s"
    params = [import_id]
    if status_filter:
        where += " AND status = %s"
        params.append(status_filter)
    total = fetch_one(
        f"SELECT COUNT(*) AS total FROM medicine_import_rows WHERE {where}", params
    )["total"]
    pages = max((total + IMPORT_PAGE_SIZE - 1) // IMPORT_PAGE_SIZE, 1)
    page = min(page, pages)
    params.extend((IMPORT_PAGE_SIZE, (page - 1) * IMPORT_PAGE_SIZE))
    preview_rows = fetch_all(
        "SELECT row_number, status, source_data, normalized_data, messages "
        f"FROM medicine_import_rows WHERE {where} ORDER BY row_number LIMIT %s OFFSET %s",
        params,
    )
    for row in preview_rows:
        _decode_import_row(row)
    return render_template(
        "pharmacy/import_preview.html", tab="import", record=record, rows=preview_rows,
        status_filter=status_filter, page=page, pages=pages, total=total,
    )


@bp.route("/imports/<int:import_id>/errors.csv")
@roles_required(*ROLES)
def stock_import_errors(import_id):
    record = _import_for_user(import_id)
    failed_rows = _load_import_rows(import_id, "error")
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("Source row", *IMPORT_HEADERS, "Problems"))
    for row in failed_rows:
        source = json_value(row["source_data"]) or {}
        messages = json_value(row["messages"]) or []
        writer.writerow((
            row["row_number"],
            *(_csv_safe(source.get(header, "")) for header in IMPORT_HEADERS),
            _csv_safe("; ".join(messages)),
        ))
    response = send_file(
        BytesIO(output.getvalue().encode("utf-8-sig")),
        mimetype="text/csv; charset=utf-8",
        as_attachment=True,
        download_name=f"stock-import-{record['id']}-errors.csv",
    )
    return response


@bp.route("/imports/<int:import_id>/result")
@roles_required(*ROLES)
def stock_import_result(import_id):
    record = _import_for_user(import_id)
    return render_template("pharmacy/import_result.html", tab="import", record=record)


# ---------------------------------------------------------------- suppliers

@bp.route("/suppliers", methods=["GET", "POST"])
@roles_required(*ROLES)
def suppliers():
    errors, values = [], {}
    if request.method == "POST":
        values = request.form.to_dict()
        name = (values.get("name") or "").strip()
        if not name:
            errors.append("Enter the supplier's name.")
        if not errors:
            with transaction() as cur:
                cur.execute("INSERT INTO suppliers (name, contact_person, phone, email) "
                            "VALUES (%s,%s,%s,%s) RETURNING id",
                            (name, (values.get("contact_person") or "").strip() or None,
                             (values.get("phone") or "").strip() or None,
                             (values.get("email") or "").strip() or None))
                supplier_id = cur.fetchone()["id"]
            audit("create", "supplier", supplier_id)
            flash(f"{name} added.", "ok")
            return redirect(url_for("pharmacy.suppliers"))
    rows = fetch_all("SELECT * FROM suppliers ORDER BY is_active DESC, name")
    return render_template("pharmacy/suppliers.html", tab="suppliers", rows=rows, errors=errors, values=values)


# ------------------------------------------------------------ prescriptions

@bp.route("/prescriptions")
@roles_required(*ROLES)
def prescriptions():
    rows = fetch_all(
        "SELECT rx.id, rx.quantity, rx.dosage_instructions, med.name, med.strength, med.form, "
        "p.patient_no, p.full_name, v.visit_datetime, "
        "(SELECT COALESCE(SUM(m.quantity_change), 0) FROM stock_movements m "
        " JOIN medicine_batches b ON b.id = m.batch_id "
        " WHERE b.medicine_id = med.id AND b.expiry_date >= CURRENT_DATE) AS available "
        "FROM prescriptions rx JOIN medicines med ON med.id = rx.medicine_id "
        "JOIN visits v ON v.id = rx.visit_id JOIN patients p ON p.id = v.patient_id "
        "WHERE rx.status = 'pending' ORDER BY v.visit_datetime, rx.id")
    return render_template("pharmacy/prescriptions.html", tab="prescriptions", rows=rows)


@bp.route("/prescriptions/<int:rx_id>/dispense", methods=["POST"])
@roles_required(*ROLES)
def dispense(rx_id):
    try:
        with transaction() as cur:
            cur.execute("SELECT rx.id, rx.status, rx.medicine_id, rx.quantity, rx.visit_id, v.patient_id "
                        "FROM prescriptions rx JOIN visits v ON v.id = rx.visit_id "
                        "WHERE rx.id = %s FOR UPDATE", (rx_id,))
            rx = cur.fetchone()
            if rx is None or rx["status"] != "pending":
                raise ValueError("This prescription is no longer waiting to be dispensed.")
            cur.execute("SELECT * FROM medicines WHERE id = %s", (rx["medicine_id"],))
            med = cur.fetchone()
            invoice_id = get_or_create_visit_invoice(cur, rx["patient_id"], rx["visit_id"], g.user["id"])
            stock_out(cur, med, rx["quantity"], "dispensed", "prescription", rx_id, invoice_id)
            cur.execute("UPDATE prescriptions SET status = 'dispensed', dispensed_by = %s, "
                        "dispensed_at = CURRENT_TIMESTAMP WHERE id = %s", (g.user["id"], rx_id))
            recalculate(cur, invoice_id)
        audit("dispense", "prescription", rx_id)
        flash(f"Dispensed {rx['quantity']} × {med_label(med)}. The charge was added to the patient's invoice.", "ok")
    except (StockError, ValueError) as e:
        flash(str(e), "error")
    return redirect(url_for("pharmacy.prescriptions"))


# ------------------------------------------------------- over-the-counter

@bp.route("/sale", methods=["GET", "POST"])
@roles_required(*ROLES)
def sale():
    meds = [m for m in fetch_all(STOCK_SQL.format(where="WHERE med.is_active = 1")) if m["sellable"] > 0]
    form, errors = {}, []
    if request.method == "POST":
        form = request.form
        lines = []
        for i in range(SALE_ROWS):
            mid, qty_raw = (form.get(f"medicine_{i}") or "").strip(), (form.get(f"qty_{i}") or "").strip()
            if not mid and not qty_raw:
                continue
            if not to_int(mid) or not any(m["id"] == to_int(mid) for m in meds):
                errors.append(f"Row {i + 1}: choose a medicine.")
                continue
            qty = parse_qty(qty_raw, f"Row {i + 1}: quantity", errors)
            if qty:
                lines.append((to_int(mid), qty))
        if not lines and not errors:
            errors.append("Add at least one medicine to sell.")
        if not errors:
            walk_in = (form.get("customer") or "").strip() or None
            try:
                with transaction() as cur:
                    invoice_id, invoice_no = create_invoice(cur, None, None, walk_in, g.user["id"])
                    for mid, qty in lines:
                        cur.execute("SELECT * FROM medicines WHERE id = %s AND is_active = 1", (mid,))
                        med = cur.fetchone()
                        if med is None:
                            raise ValueError("A medicine in this sale is no longer available.")
                        stock_out(cur, med, qty, "sold", "invoice", invoice_id, invoice_id)
                    total = recalculate(cur, invoice_id)
                audit("sale", "invoice", invoice_id, {"invoice_no": invoice_no})
                flash(f"Sale recorded on invoice {invoice_no}. Total {total:,.2f}. "
                      "Send the customer to the cashier to pay.", "ok")
                return redirect(url_for("pharmacy.sale"))
            except (StockError, ValueError) as e:
                errors.append(str(e))
    return render_template("pharmacy/sale.html", tab="sale", meds=meds, form=form, errors=errors,
                           rows=range(SALE_ROWS))


# ----------------------------------------------------- restock and movers

@bp.route("/restock")
@roles_required(*ROLES)
def restock():
    meds = fetch_all(STOCK_SQL.format(where="WHERE med.is_active = 1"))
    low = [m for m in meds if m["min_stock_level"] and m["sellable"] <= m["min_stock_level"]]
    movers = fetch_all(
        "SELECT med.id, med.name, med.strength, med.form, "
        "COALESCE(o.units_out, 0) AS units_out, COALESCE(s.on_hand, 0) AS on_hand "
        "FROM medicines med "
        "LEFT JOIN (SELECT medicine_id, -SUM(quantity_change) AS units_out FROM stock_movements "
        "           WHERE movement_type IN ('sold','dispensed') "
        "AND created_at >= CURRENT_TIMESTAMP - INTERVAL '90 days' "
        "           GROUP BY medicine_id) o ON o.medicine_id = med.id "
        "LEFT JOIN (SELECT medicine_id, SUM(quantity_change) AS on_hand FROM stock_movements "
        "           GROUP BY medicine_id) s ON s.medicine_id = med.id "
        "WHERE med.is_active = 1")
    fast = sorted([m for m in movers if m["units_out"] > 0], key=lambda m: -m["units_out"])[:10]
    slow = sorted([m for m in movers if m["on_hand"] > 0], key=lambda m: m["units_out"])[:10]
    return render_template("pharmacy/restock.html", tab="restock", low=low, fast=fast, slow=slow)
