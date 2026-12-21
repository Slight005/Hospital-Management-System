from decimal import Decimal, InvalidOperation

from flask import (Blueprint, abort, flash, g, redirect, render_template,
                   request, url_for)

from .auth import audit, roles_required
from .db import fetch_all, fetch_one, transaction
from .invoicing import add_item, get_or_create_visit_invoice, recalculate
from .numbering import next_doc_no

bp = Blueprint("billing", __name__, url_prefix="/billing")
ROLES = ("cashier", "receptionist")
CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("9999999999.99")
STATUSES = ("unpaid", "partial", "paid", "void")


def parse_money(raw, label, errors, allow_zero=True):
    try:
        value = Decimal((raw or "").replace(",", "").strip()).quantize(CENT)
    except (InvalidOperation, ValueError):
        errors.append(f"{label} must be an amount, for example 150.00.")
        return None
    if not value.is_finite() or value > MAX_AMOUNT or value < 0:
        errors.append(f"{label} is not a valid amount.")
        return None
    if not allow_zero and value == 0:
        errors.append(f"{label} must be greater than zero.")
        return None
    return value


def invoice_or_404(invoice_id):
    invoice = fetch_one(
        "SELECT i.*, p.patient_no, p.full_name AS patient_name, p.phone "
        "FROM invoices i LEFT JOIN patients p ON p.id = i.patient_id WHERE i.id = %s",
        (invoice_id,),
    )
    if invoice is None:
        abort(404)
    return invoice


def invoice_redirect(invoice_id):
    return redirect(url_for("billing.detail", invoice_id=invoice_id))


@bp.route("/")
@roles_required(*ROLES)
def index():
    status = (request.args.get("status") or "").strip()
    q = (request.args.get("q") or "").strip()
    clauses, params = [], []
    if status:
        if status not in STATUSES:
            flash("Choose a valid invoice status.", "error")
            status = ""
        else:
            clauses.append("i.status = %s")
            params.append(status)
    if q:
        clauses.append(
            "(i.invoice_no LIKE %s OR p.full_name LIKE %s OR p.patient_no LIKE %s "
            "OR i.walk_in_name LIKE %s)"
        )
        params.extend([f"%{q}%"] * 4)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    invoices = fetch_all(
        "SELECT i.id, i.invoice_no, i.walk_in_name, i.subtotal, i.total, i.amount_paid, "
        "i.balance, i.status, i.created_at, p.patient_no, p.full_name AS patient_name "
        "FROM invoices i LEFT JOIN patients p ON p.id = i.patient_id" + where +
        " ORDER BY i.created_at DESC, i.id DESC LIMIT 100",
        params,
    )
    return render_template("billing/index.html", invoices=invoices, status=status, q=q)


@bp.route("/visits/<int:visit_id>/start", methods=["POST"])
@roles_required(*ROLES)
def start_visit_invoice(visit_id):
    with transaction() as cur:
        cur.execute("SELECT id, patient_id FROM visits WHERE id = %s FOR UPDATE", (visit_id,))
        visit = cur.fetchone()
        if visit is None:
            abort(404)
        cur.execute(
            "SELECT id, invoice_no FROM invoices WHERE visit_id = %s AND status <> 'void' "
            "ORDER BY id DESC LIMIT 1 FOR UPDATE",
            (visit_id,),
        )
        existing = cur.fetchone()
        if existing:
            invoice_id = existing["id"]
            invoice_no = existing["invoice_no"]
            created = False
        else:
            cur.execute(
                "INSERT INTO clinic_settings (setting_key, setting_value) VALUES (%s, %s) "
                "ON CONFLICT (setting_key) DO NOTHING",
                ("consultation_fee", "0"),
            )
            invoice_id = get_or_create_visit_invoice(
                cur, visit["patient_id"], visit_id, g.user["id"]
            )
            cur.execute("SELECT invoice_no FROM invoices WHERE id = %s", (invoice_id,))
            invoice_no = cur.fetchone()["invoice_no"]
            created = True
    if created:
        audit("create", "invoice", invoice_id, {"invoice_no": invoice_no, "visit_id": visit_id})
        flash(f"Invoice {invoice_no} started for this visit.", "ok")
    else:
        flash(f"Invoice {invoice_no} already exists for this visit.", "ok")
    return invoice_redirect(invoice_id)


@bp.route("/<int:invoice_id>")
@roles_required(*ROLES)
def detail(invoice_id):
    invoice = invoice_or_404(invoice_id)
    lines = fetch_all(
        "SELECT id, item_type, description, quantity, unit_price, line_total, clearance_id "
        "FROM invoice_items WHERE invoice_id = %s ORDER BY id",
        (invoice_id,),
    )
    payments = fetch_all(
        "SELECT pay.id, pay.amount, pay.method, pay.reference, pay.paid_at, "
        "u.full_name AS received_by, r.id AS receipt_id, r.receipt_no "
        "FROM payments pay JOIN users u ON u.id = pay.received_by "
        "LEFT JOIN receipts r ON r.payment_id = pay.id "
        "WHERE pay.invoice_id = %s ORDER BY pay.paid_at DESC, pay.id DESC",
        (invoice_id,),
    )
    fee_setting = fetch_one(
        "SELECT setting_value FROM clinic_settings WHERE setting_key = %s",
        ("consultation_fee",),
    )
    fee_errors = []
    consultation_fee = parse_money(
        fee_setting["setting_value"] if fee_setting else "0",
        "The consultation fee setting",
        fee_errors,
    )
    if fee_errors:
        flash(fee_errors[0], "error")
        consultation_fee = Decimal("0.00")
    consultation_added = any(line["item_type"] == "consultation" for line in lines)
    return render_template(
        "billing/detail.html",
        invoice=invoice,
        lines=lines,
        payments=payments,
        consultation_fee=consultation_fee,
        consultation_added=consultation_added,
    )


@bp.route("/<int:invoice_id>/items", methods=["POST"])
@roles_required(*ROLES)
def add_charge(invoice_id):
    item_type = (request.form.get("item_type") or "").strip()
    description = (request.form.get("description") or "").strip()
    errors = []
    if item_type not in ("consultation", "service"):
        errors.append("Choose consultation or service for the charge type.")
    if not description:
        errors.append("Enter a description for the charge.")
    elif len(description) > 255:
        errors.append("The charge description is too long.")
    try:
        quantity = int((request.form.get("quantity") or "").strip())
    except ValueError:
        quantity = 0
    if not 1 <= quantity <= 100000:
        errors.append("Quantity must be a whole number from 1 to 100000.")
    unit_price = parse_money(request.form.get("unit_price"), "Unit price", errors)
    if unit_price is not None and quantity and unit_price * quantity > MAX_AMOUNT:
        errors.append("The line total is too high.")
    if errors:
        for error in errors:
            flash(error, "error")
        return invoice_redirect(invoice_id)

    with transaction() as cur:
        cur.execute(
            "SELECT id, status FROM invoices WHERE id = %s FOR UPDATE",
            (invoice_id,),
        )
        invoice = cur.fetchone()
        if invoice is None:
            abort(404)
        if invoice["status"] not in ("unpaid", "partial"):
            flash("Charges can only be added to an unpaid or partially paid invoice.", "error")
            return invoice_redirect(invoice_id)
        if item_type == "consultation":
            cur.execute(
                "SELECT id FROM invoice_items WHERE invoice_id = %s "
                "AND item_type = 'consultation' LIMIT 1",
                (invoice_id,),
            )
            if cur.fetchone():
                flash("A consultation charge has already been added to this invoice.", "error")
                return invoice_redirect(invoice_id)
        item_id = add_item(cur, invoice_id, item_type, description, quantity, unit_price)
        recalculate(cur, invoice_id)
    audit("create", "invoice_item", item_id, {"invoice_id": invoice_id, "item_type": item_type})
    flash("Charge added to the invoice.", "ok")
    return invoice_redirect(invoice_id)


@bp.route("/<int:invoice_id>/consultation", methods=["POST"])
@roles_required(*ROLES)
def add_consultation(invoice_id):
    with transaction() as cur:
        cur.execute(
            "SELECT id, visit_id, status FROM invoices WHERE id = %s FOR UPDATE",
            (invoice_id,),
        )
        invoice = cur.fetchone()
        if invoice is None:
            abort(404)
        if invoice["status"] not in ("unpaid", "partial"):
            flash("A consultation charge can only be added to an unpaid or partially paid invoice.", "error")
            return invoice_redirect(invoice_id)
        if invoice["visit_id"] is None:
            flash("A consultation charge can only be added to a visit invoice.", "error")
            return invoice_redirect(invoice_id)
        cur.execute(
            "SELECT id FROM invoice_items WHERE invoice_id = %s AND item_type = 'consultation' LIMIT 1",
            (invoice_id,),
        )
        if cur.fetchone():
            flash("A consultation charge has already been added to this invoice.", "error")
            return invoice_redirect(invoice_id)
        cur.execute(
            "SELECT setting_value FROM clinic_settings WHERE setting_key = %s",
            ("consultation_fee",),
        )
        setting = cur.fetchone()
        if setting is None:
            cur.execute(
                "INSERT INTO clinic_settings (setting_key, setting_value) VALUES (%s, %s) "
                "ON CONFLICT (setting_key) DO NOTHING",
                ("consultation_fee", "0"),
            )
            cur.execute(
                "SELECT setting_value FROM clinic_settings WHERE setting_key = %s",
                ("consultation_fee",),
            )
            setting = cur.fetchone()
        try:
            fee = Decimal(setting["setting_value"]).quantize(CENT)
        except (InvalidOperation, ValueError):
            flash("The consultation fee setting is not a valid amount.", "error")
            return invoice_redirect(invoice_id)
        if not fee.is_finite() or fee < 0 or fee > MAX_AMOUNT:
            flash("The consultation fee setting is not a valid amount.", "error")
            return invoice_redirect(invoice_id)
        item_id = add_item(cur, invoice_id, "consultation", "Consultation fee", 1, fee)
        recalculate(cur, invoice_id)
    audit("create", "invoice_item", item_id, {"invoice_id": invoice_id, "item_type": "consultation"})
    flash("Consultation fee added to the invoice.", "ok")
    return invoice_redirect(invoice_id)


@bp.route("/<int:invoice_id>/discount", methods=["POST"])
@roles_required()
def apply_discount(invoice_id):
    errors = []
    discount = parse_money(request.form.get("discount_amount"), "Discount", errors)
    if errors:
        flash(errors[0], "error")
        return invoice_redirect(invoice_id)
    with transaction() as cur:
        cur.execute(
            "SELECT id, subtotal, amount_paid, status FROM invoices WHERE id = %s FOR UPDATE",
            (invoice_id,),
        )
        invoice = cur.fetchone()
        if invoice is None:
            abort(404)
        if invoice["status"] not in ("unpaid", "partial"):
            flash("A discount can only be applied to an unpaid or partially paid invoice.", "error")
            return invoice_redirect(invoice_id)
        if discount > invoice["subtotal"]:
            flash("The discount cannot be greater than the invoice subtotal.", "error")
            return invoice_redirect(invoice_id)
        if invoice["subtotal"] - discount < invoice["amount_paid"]:
            flash("The discount cannot reduce the total below the amount already paid.", "error")
            return invoice_redirect(invoice_id)
        cur.execute(
            "UPDATE invoices SET discount_amount = %s, discount_authorized_by = %s WHERE id = %s",
            (discount, g.user["id"], invoice_id),
        )
        recalculate(cur, invoice_id)
    audit("discount", "invoice", invoice_id, {"discount_amount": str(discount)})
    flash("Discount applied to the invoice.", "ok")
    return invoice_redirect(invoice_id)


@bp.route("/<int:invoice_id>/payments", methods=["POST"])
@roles_required(*ROLES)
def record_payment(invoice_id):
    method = (request.form.get("method") or "").strip()
    reference = (request.form.get("reference") or "").strip() or None
    errors = []
    amount = parse_money(request.form.get("amount"), "Payment amount", errors, allow_zero=False)
    if method not in ("cash", "card", "other"):
        errors.append("Choose cash, card, or other as the payment method.")
    if reference and len(reference) > 60:
        errors.append("The payment reference is too long.")
    if errors:
        for error in errors:
            flash(error, "error")
        return invoice_redirect(invoice_id)

    with transaction() as cur:
        cur.execute(
            "SELECT id, invoice_no, total, amount_paid, status FROM invoices WHERE id = %s FOR UPDATE",
            (invoice_id,),
        )
        invoice = cur.fetchone()
        if invoice is None:
            abort(404)
        if invoice["status"] == "void":
            flash("A void invoice cannot receive a payment.", "error")
            return invoice_redirect(invoice_id)
        balance = invoice["total"] - invoice["amount_paid"]
        if amount > balance:
            flash("The payment cannot be greater than the invoice balance.", "error")
            return invoice_redirect(invoice_id)
        cur.execute(
            "INSERT INTO payments (invoice_id, amount, method, reference, received_by) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (invoice_id, amount, method, reference, g.user["id"]),
        )
        payment_id = cur.fetchone()["id"]
        cur.execute(
            "UPDATE invoices SET amount_paid = amount_paid + %s WHERE id = %s",
            (amount, invoice_id),
        )
        recalculate(cur, invoice_id)
        receipt_no = next_doc_no(cur, "receipt")
        cur.execute(
            "INSERT INTO receipts (receipt_no, payment_id, issued_by) VALUES (%s, %s, %s) RETURNING id",
            (receipt_no, payment_id, g.user["id"]),
        )
        receipt_id = cur.fetchone()["id"]
    audit(
        "payment",
        "payment",
        payment_id,
        {"invoice_id": invoice_id, "invoice_no": invoice["invoice_no"], "amount": str(amount)},
    )
    audit("create", "receipt", receipt_id, {"receipt_no": receipt_no, "payment_id": payment_id})
    flash(f"Payment recorded. Receipt {receipt_no} is ready.", "ok")
    return redirect(url_for("billing.receipt", receipt_id=receipt_id))


@bp.route("/receipts/<int:receipt_id>")
@roles_required(*ROLES)
def receipt(receipt_id):
    row = fetch_one(
        "SELECT r.id, r.receipt_no, r.issued_at, pay.id AS payment_id, pay.amount, pay.method, "
        "pay.reference, pay.paid_at, pay.invoice_id, i.invoice_no, i.total, i.discount_amount, "
        "i.walk_in_name, p.patient_no, p.full_name AS patient_name, u.full_name AS staff_name "
        "FROM receipts r JOIN payments pay ON pay.id = r.payment_id "
        "JOIN invoices i ON i.id = pay.invoice_id "
        "LEFT JOIN patients p ON p.id = i.patient_id "
        "JOIN users u ON u.id = pay.received_by WHERE r.id = %s",
        (receipt_id,),
    )
    if row is None:
        abort(404)
    lines = fetch_all(
        "SELECT description, quantity, unit_price, line_total, clearance_id FROM invoice_items "
        "WHERE invoice_id = %s ORDER BY id",
        (row["invoice_id"],),
    )
    paid_through = fetch_one(
        "SELECT COALESCE(SUM(amount), 0) AS paid FROM payments "
        "WHERE invoice_id = %s AND (paid_at < %s OR (paid_at = %s AND id <= %s))",
        (row["invoice_id"], row["paid_at"], row["paid_at"], row["payment_id"]),
    )["paid"]
    audit("view", "receipt", receipt_id)
    view_count = fetch_one(
        "SELECT COUNT(*) AS views FROM audit_log "
        "WHERE action = %s AND entity = %s AND entity_id = %s",
        ("view", "receipt", receipt_id),
    )["views"]
    duplicate = view_count > 1
    balance_after = row["total"] - paid_through
    return render_template(
        "billing/receipt.html",
        receipt=row,
        lines=lines,
        balance_after=balance_after,
        duplicate=duplicate,
    )


@bp.route("/<int:invoice_id>/void", methods=["POST"])
@roles_required()
def void_invoice(invoice_id):
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("Enter a reason for voiding this invoice.", "error")
        return invoice_redirect(invoice_id)
    if len(reason) > 500:
        flash("The reason must be 500 characters or fewer.", "error")
        return invoice_redirect(invoice_id)
    with transaction() as cur:
        cur.execute(
            "SELECT id, status FROM invoices WHERE id = %s FOR UPDATE",
            (invoice_id,),
        )
        invoice = cur.fetchone()
        if invoice is None:
            abort(404)
        if invoice["status"] == "void":
            flash("This invoice is already void.", "error")
            return invoice_redirect(invoice_id)
        cur.execute(
            "SELECT id FROM invoice_items WHERE invoice_id = %s "
            "AND item_type = 'medicine' AND clearance_id IS NOT NULL LIMIT 1",
            (invoice_id,),
        )
        if cur.fetchone():
            flash("An invoice with cleared medicine sales cannot be voided.", "error")
            return invoice_redirect(invoice_id)
        cur.execute("SELECT id FROM payments WHERE invoice_id = %s LIMIT 1", (invoice_id,))
        if cur.fetchone():
            flash("An invoice with payments cannot be voided.", "error")
            return invoice_redirect(invoice_id)
        cur.execute(
            "SELECT id FROM invoice_items WHERE invoice_id = %s AND item_type = 'medicine' LIMIT 1",
            (invoice_id,),
        )
        if cur.fetchone():
            flash("An invoice with medicine charges cannot be voided.", "error")
            return invoice_redirect(invoice_id)
        cur.execute("UPDATE invoices SET status = 'void' WHERE id = %s", (invoice_id,))
    audit("void", "invoice", invoice_id, {"reason": reason})
    flash("Invoice voided.", "ok")
    return invoice_redirect(invoice_id)
