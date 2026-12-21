from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .auth import audit, roles_required
from .db import fetch_all, fetch_one, transaction
from .numbering import next_doc_no

bp = Blueprint("finance", __name__, url_prefix="/finance")

EXPENSE_CATEGORIES = ("salaries", "rent", "utilities", "transport", "supplies", "other")
PAYMENT_METHODS = ("cash", "mpesa", "card", "other")
EXPENSE_METHODS = ("cash", "mpesa", "card", "bank", "other")
INCOME_TYPES = ("consultation", "medicine", "lab_test", "service")
CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("9999999999.99")
MEDICINE_STATUSES = ("ready", "awaiting", "cleared")
SALE_DATE_SQL = (
    "COALESCE((SELECT MIN(sm.created_at) FROM stock_movements sm "
    "WHERE sm.movement_type = 'sold' AND sm.reference_type = 'invoice' "
    "AND sm.reference_id = i.id AND sm.batch_id = ii.batch_id "
    "AND sm.medicine_id = ii.medicine_id AND sm.quantity_change = -ii.quantity), "
    "(SELECT MIN(sm.created_at) FROM stock_movements sm "
    "JOIN prescriptions rx ON rx.id = sm.reference_id "
    "WHERE sm.movement_type = 'dispensed' AND sm.reference_type = 'prescription' "
    "AND rx.visit_id = i.visit_id AND rx.medicine_id = ii.medicine_id "
    "AND sm.batch_id = ii.batch_id AND sm.quantity_change = -ii.quantity), "
    "i.created_at)"
)
MEDICINE_SQL = (
    "SELECT ii.id, ii.invoice_id, ii.clearance_id, ii.quantity, ii.unit_price, ii.line_total, "
    + SALE_DATE_SQL
    + " AS sale_at, i.invoice_no, i.status AS invoice_status, "
    "COALESCE(p.full_name, i.walk_in_name, 'Walk-in') AS customer_name, "
    "med.name AS medicine_name, med.strength, med.form, b.batch_no, b.purchase_price, "
    "CASE WHEN ii.clearance_id IS NOT NULL THEN 'Cleared' "
    "WHEN i.status = 'paid' THEN 'Ready to clear' ELSE 'Awaiting payment' END AS sale_status, "
    "CASE WHEN EXISTS ("
    " SELECT 1 FROM stock_movements sm "
    " WHERE sm.movement_type = 'dispensed' AND sm.reference_type = 'prescription' "
    " AND sm.reference_id IN (SELECT rx.id FROM prescriptions rx "
    "                         WHERE rx.visit_id = i.visit_id AND rx.medicine_id = ii.medicine_id) "
    " AND sm.batch_id = ii.batch_id AND sm.quantity_change = -ii.quantity"
    ") THEN 'Dispensed' ELSE 'Over the counter' END AS source "
    "FROM invoice_items ii "
    "JOIN invoices i ON i.id = ii.invoice_id "
    "LEFT JOIN patients p ON p.id = i.patient_id "
    "JOIN medicines med ON med.id = ii.medicine_id "
    "LEFT JOIN medicine_batches b ON b.id = ii.batch_id "
)


def parse_date(raw):
    try:
        return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def parse_amount(raw):
    try:
        amount = Decimal((raw or "").replace(",", "").strip())
        if not amount.is_finite() or amount <= 0 or amount > MAX_AMOUNT:
            return None
        amount = amount.quantize(CENT)
        return amount if amount > 0 else None
    except (InvalidOperation, ValueError):
        return None


def _request_value(key, default=""):
    source = request.form if request.method == "POST" else request.args
    return (source.get(key) or default).strip()


def _medicine_filters():
    errors = []
    status = _request_value("status")
    if status not in MEDICINE_STATUSES:
        status = ""
    raw_from, raw_to = _request_value("date_from"), _request_value("date_to")
    date_from = parse_date(raw_from) if raw_from else None
    date_to = parse_date(raw_to) if raw_to else None
    if raw_from and date_from is None:
        errors.append("Enter a valid start date.")
    if raw_to and date_to is None:
        errors.append("Enter a valid end date.")
    if date_from and date_to and date_from > date_to:
        errors.append("The start date must be on or before the end date.")
        date_from, date_to = None, None
    medicine_id = _request_value("medicine_id")
    if medicine_id and not medicine_id.isdigit():
        errors.append("Choose a valid medicine.")
        medicine_id = ""
    q = _request_value("q")[:120]
    return {
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
        "medicine_id": medicine_id,
        "q": q,
        "errors": errors,
    }


def _medicine_conditions(filters):
    clauses = ["ii.item_type = 'medicine'", "i.status <> 'void'"]
    params = []
    if filters["status"] == "ready":
        clauses.append("ii.clearance_id IS NULL AND i.status = 'paid'")
    elif filters["status"] == "awaiting":
        clauses.append("ii.clearance_id IS NULL AND i.status IN ('unpaid', 'partial')")
    elif filters["status"] == "cleared":
        clauses.append("ii.clearance_id IS NOT NULL")
    if filters["date_from"]:
        clauses.append(SALE_DATE_SQL + " >= %s")
        params.append(filters["date_from"])
    if filters["date_to"]:
        clauses.append(SALE_DATE_SQL + " < %s")
        params.append(filters["date_to"] + timedelta(days=1))
    if filters["medicine_id"]:
        clauses.append("ii.medicine_id = %s")
        params.append(int(filters["medicine_id"]))
    if filters["q"]:
        clauses.append("(i.invoice_no LIKE %s OR p.full_name LIKE %s OR i.walk_in_name LIKE %s)")
        params.extend([f"%{filters['q']}%"] * 3)
    return " AND ".join(clauses), params


def _medicine_sales_page(filters, preview=None):
    clauses, params = _medicine_conditions(filters)
    totals = fetch_one(
        "SELECT COUNT(*) AS line_count, COALESCE(SUM(ii.quantity), 0) AS units, "
        "COALESCE(SUM(ii.line_total), 0) AS revenue, "
        "COALESCE(SUM(ii.quantity * COALESCE(b.purchase_price, 0)), 0) AS cost "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "LEFT JOIN patients p ON p.id = i.patient_id "
        "LEFT JOIN medicine_batches b ON b.id = ii.batch_id WHERE " + clauses,
        params,
    )
    rows = fetch_all(
        MEDICINE_SQL + "WHERE " + clauses + " ORDER BY sale_at DESC, ii.id DESC LIMIT 200",
        params,
    )
    medicines = fetch_all("SELECT id, name, strength, form FROM medicines ORDER BY name")
    totals["gross_profit"] = totals["revenue"] - totals["cost"]
    return render_template(
        "finance/medicine_sales.html",
        tab="medicine_sales",
        filters=filters,
        errors=filters["errors"],
        medicines=medicines,
        rows=rows,
        totals=totals,
        preview=preview,
    )


def _eligible_medicine_lines(cur, cutoff, lock=False):
    sql = (
        "SELECT ii.id, ii.invoice_id, ii.quantity, ii.line_total, ii.medicine_id, ii.batch_id, "
        "i.status AS invoice_status, b.purchase_price "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "LEFT JOIN medicine_batches b ON b.id = ii.batch_id "
        "WHERE ii.item_type = 'medicine' AND ii.clearance_id IS NULL "
        "AND i.status = 'paid' AND i.status <> 'void' AND "
        + SALE_DATE_SQL
        + " < %s "
        "ORDER BY i.id, ii.id"
    )
    if lock:
        sql += " FOR UPDATE OF ii"
    cur.execute(sql, (cutoff,))
    return cur.fetchall()


def _line_totals(rows):
    revenue = sum((row["line_total"] for row in rows), Decimal("0.00"))
    cost = sum(
        (Decimal(row["quantity"]) * row["purchase_price"] for row in rows),
        Decimal("0.00"),
    )
    return revenue.quantize(CENT), cost.quantize(CENT)


@bp.route("/", methods=["GET", "POST"])
@roles_required()
def index():
    today = date.today()
    default_start = today.replace(day=1)
    raw_date_from = _request_value("date_from")
    raw_date_to = _request_value("date_to")
    date_from = parse_date(raw_date_from) if raw_date_from else default_start
    date_to = parse_date(raw_date_to) if raw_date_to else today
    if date_from is None or date_to is None:
        flash("Enter valid dates for the finance report.", "error")
        date_from, date_to = default_start, today

    if request.method == "POST" and request.form.get("action") == "dates":
        if date_from is None or date_to is None:
            flash("Enter valid dates for the finance report.", "error")
            date_from, date_to = default_start, today
        elif date_from > date_to:
            flash("The start date must be on or before the end date.", "error")
            date_from, date_to = default_start, today
        else:
            return redirect(url_for(
                "finance.index",
                date_from=date_from.isoformat(),
                date_to=date_to.isoformat(),
            ))

    if request.method == "POST" and request.form.get("action", "expense") == "expense":
        category = (request.form.get("category") or "").strip()
        description = (request.form.get("description") or "").strip()
        amount = parse_amount(request.form.get("amount"))
        expense_date = parse_date(request.form.get("expense_date"))
        payment_method = (request.form.get("payment_method") or "").strip()
        errors = []
        if category not in EXPENSE_CATEGORIES:
            errors.append("Choose a valid expense category.")
        if not description or len(description) > 255:
            errors.append("Enter an expense description of up to 255 characters.")
        if amount is None:
            errors.append("Amount must be greater than zero and no more than 9,999,999,999.99.")
        if expense_date is None:
            errors.append("Enter a valid expense date.")
        if payment_method not in PAYMENT_METHODS:
            errors.append("Choose a valid payment method.")
        if errors:
            for error in errors:
                flash(error, "error")
        else:
            with transaction() as cur:
                cur.execute(
                    "INSERT INTO expenses (category, description, amount, expense_date, "
                    "payment_method, recorded_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (category, description, amount, expense_date, payment_method, g.user["id"]),
                )
                expense_id = cur.fetchone()["id"]
            audit(
                "create", "expense", expense_id,
                {"category": category, "amount": str(amount), "expense_date": expense_date.isoformat()},
            )
            flash("Expense recorded.", "ok")
            return redirect(url_for("finance.index", date_from=date_from.isoformat(),
                                    date_to=date_to.isoformat()))

    if date_from > date_to:
        flash("The start date must be on or before the end date.", "error")
        date_from, date_to = default_start, today
    day_after = date_to + timedelta(days=1)
    period = (date_from, day_after)

    invoices = fetch_one(
        "SELECT COUNT(*) AS invoice_count, COALESCE(SUM(i.total), 0) AS invoiced, "
        "COALESCE(SUM(i.discount_amount), 0) AS discounts "
        "FROM invoices i WHERE i.status <> 'void' AND i.created_at >= %s AND i.created_at < %s",
        period,
    )
    income_rows = fetch_all(
        "SELECT ii.item_type, COALESCE(SUM(ii.line_total), 0) AS amount "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "LEFT JOIN medicine_clearances mc ON mc.id = ii.clearance_id "
        "WHERE i.status <> 'void' AND ((ii.item_type = 'medicine' "
        "AND mc.clearing_date >= %s AND mc.clearing_date < %s) OR "
        "(ii.item_type <> 'medicine' AND i.created_at >= %s AND i.created_at < %s)) "
        "GROUP BY ii.item_type",
        (date_from, day_after, date_from, day_after),
    )
    income = {kind: Decimal("0.00") for kind in INCOME_TYPES}
    for row in income_rows:
        income[row["item_type"]] = row["amount"]

    payment_rows = fetch_all(
        "SELECT method, COUNT(*) AS payment_count, COALESCE(SUM(amount), 0) AS amount "
        "FROM payments WHERE paid_at >= %s AND paid_at < %s GROUP BY method",
        period,
    )
    payment_methods = {method: {"payment_count": 0, "amount": Decimal("0.00")}
                       for method in PAYMENT_METHODS}
    for row in payment_rows:
        payment_methods[row["method"]] = row

    expenses = fetch_one(
        "SELECT COUNT(*) AS expense_count, COALESCE(SUM(amount), 0) AS amount "
        "FROM expenses WHERE expense_date >= %s AND expense_date < %s",
        period,
    )
    recent_expenses = fetch_all(
        "SELECT e.id, e.category, e.description, e.amount, e.expense_date, "
        "e.payment_method, u.full_name AS recorded_by "
        "FROM expenses e JOIN users u ON u.id = e.recorded_by "
        "WHERE e.expense_date >= %s AND e.expense_date < %s "
        "ORDER BY e.expense_date DESC, e.id DESC LIMIT 50",
        period,
    )
    purchases = fetch_one(
        "SELECT COALESCE(SUM(ABS(sm.quantity_change) * b.purchase_price), 0) AS amount "
        "FROM stock_movements sm JOIN medicine_batches b ON b.id = sm.batch_id "
        "WHERE sm.movement_type = 'received' AND sm.created_at >= %s AND sm.created_at < %s",
        period,
    )
    cost_of_goods_sold = fetch_one(
        "SELECT COALESCE(SUM(ABS(sm.quantity_change) * b.purchase_price), 0) AS amount "
        "FROM stock_movements sm JOIN medicine_batches b ON b.id = sm.batch_id "
        "WHERE sm.movement_type IN ('sold', 'dispensed') "
        "AND sm.created_at >= %s AND sm.created_at < %s",
        period,
    )
    stock = fetch_one(
        "SELECT COALESCE(SUM(bs.quantity_on_hand * b.purchase_price), 0) AS value "
        "FROM v_batch_stock bs JOIN medicine_batches b ON b.id = bs.batch_id",
    )
    credit = fetch_one(
        "SELECT COALESCE(SUM(balance), 0) AS amount FROM invoices "
        "WHERE status IN ('unpaid', 'partial')",
    )
    supplier_payables = fetch_one(
        "SELECT COALESCE(SUM(amount - amount_paid), 0) AS amount FROM supplier_bills",
    )

    ready = fetch_one(
        "SELECT COUNT(*) AS line_count, COALESCE(SUM(ii.line_total), 0) AS revenue "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "WHERE ii.item_type = 'medicine' AND ii.clearance_id IS NULL AND i.status = 'paid'",
    )
    awaiting = fetch_one(
        "SELECT COUNT(*) AS line_count, COALESCE(SUM(ii.line_total), 0) AS revenue "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "WHERE ii.item_type = 'medicine' AND ii.clearance_id IS NULL "
        "AND i.status IN ('unpaid', 'partial')",
    )
    next_month = (default_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    cleared_month = fetch_one(
        "SELECT COALESCE(SUM(lines_cleared), 0) AS line_count, "
        "COALESCE(SUM(revenue), 0) AS revenue, COALESCE(SUM(cost), 0) AS cost "
        "FROM medicine_clearances WHERE clearing_date >= %s AND clearing_date < %s",
        (default_start, next_month),
    )
    cleared_month["gross_profit"] = cleared_month["revenue"] - cleared_month["cost"]
    recent_clearances = fetch_all(
        "SELECT c.id, c.clearance_no, c.clearing_date, c.lines_cleared, c.revenue, c.cost, "
        "u.full_name AS cleared_by_name FROM medicine_clearances c "
        "JOIN users u ON u.id = c.cleared_by "
        "ORDER BY c.cleared_at DESC, c.id DESC LIMIT 10",
    )

    revenue = invoices["invoiced"]
    estimated_profit = revenue - cost_of_goods_sold["amount"] - expenses["amount"]
    return render_template(
        "finance/index.html",
        date_from=date_from,
        date_to=date_to,
        today=today,
        invoices=invoices,
        income=income,
        payment_methods=payment_methods,
        expenses=expenses,
        recent_expenses=recent_expenses,
        purchases=purchases,
        cost_of_goods_sold=cost_of_goods_sold,
        stock=stock,
        credit=credit,
        supplier_payables=supplier_payables,
        estimated_profit=estimated_profit,
        categories=EXPENSE_CATEGORIES,
        methods=EXPENSE_METHODS,
        tab="overview",
        ready=ready,
        awaiting=awaiting,
        cleared_month=cleared_month,
        recent_clearances=recent_clearances,
    )


@bp.route("/medicine-sales", methods=["GET", "POST"])
@roles_required()
def medicine_sales():
    filters = _medicine_filters()
    if filters["errors"]:
        for error in filters["errors"]:
            flash(error, "error")
        filters.update(date_from=None, date_to=None)
    return _medicine_sales_page(filters)


@bp.route("/medicine-sales/preview", methods=["POST"])
@roles_required()
def preview_clearance():
    filters = _medicine_filters()
    clearing_date = parse_date(request.form.get("clearing_date"))
    if filters["errors"]:
        for error in filters["errors"]:
            flash(error, "error")
    if clearing_date is None:
        flash("Enter a valid clearance date.", "error")
        return redirect(url_for("finance.medicine_sales"))

    cutoff = clearing_date + timedelta(days=1)
    eligible = fetch_all(
        MEDICINE_SQL +
        "WHERE ii.item_type = 'medicine' AND ii.clearance_id IS NULL "
        "AND i.status = 'paid' AND i.status <> 'void' AND " +
        SALE_DATE_SQL + " < %s ORDER BY sale_at, ii.id",
        (cutoff,),
    )
    excluded = fetch_one(
        "SELECT COUNT(*) AS line_count, COALESCE(SUM(ii.line_total), 0) AS revenue "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "WHERE ii.item_type = 'medicine' AND ii.clearance_id IS NULL "
        "AND i.status IN ('unpaid', 'partial') AND " + SALE_DATE_SQL + " < %s",
        (cutoff,),
    )
    preview = {
        "clearing_date": clearing_date,
        "rows": eligible,
        "excluded": excluded,
        "revenue": Decimal("0.00"),
        "cost": Decimal("0.00"),
        "gross_profit": Decimal("0.00"),
        "error": None,
    }
    if any(row["purchase_price"] is None for row in eligible):
        preview["error"] = "A medicine sale is missing its batch cost and cannot be cleared."
    else:
        preview["revenue"], preview["cost"] = _line_totals(eligible)
        preview["gross_profit"] = preview["revenue"] - preview["cost"]
    return _medicine_sales_page(filters, preview)


@bp.route("/medicine-sales/clear", methods=["POST"])
@roles_required()
def clear_medicine_sales():
    clearing_date = parse_date(request.form.get("clearing_date"))
    notes = (request.form.get("notes") or "").strip() or None
    if clearing_date is None:
        flash("Enter a valid clearance date.", "error")
        return redirect(url_for("finance.medicine_sales"))
    if notes and len(notes) > 255:
        flash("The note must be 255 characters or fewer.", "error")
        return redirect(url_for("finance.medicine_sales"))

    try:
        with transaction() as cur:
            lines = _eligible_medicine_lines(cur, clearing_date + timedelta(days=1), lock=True)
            if not lines:
                raise ValueError("No medicine sales are ready to clear for that date.")
            if any(
                row["invoice_status"] != "paid"
                or row["batch_id"] is None
                or row["purchase_price"] is None
                for row in lines
            ):
                raise ValueError("A medicine sale is no longer eligible or is missing its batch cost.")

            line_ids = [row["id"] for row in lines]
            placeholders = ", ".join(["%s"] * len(line_ids))
            cur.execute(
                "SELECT ii.id, ii.clearance_id, ii.item_type, i.status AS invoice_status, "
                + SALE_DATE_SQL + " AS sale_at, ii.batch_id, b.purchase_price "
                "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
                "LEFT JOIN medicine_batches b ON b.id = ii.batch_id "
                f"WHERE ii.id IN ({placeholders}) FOR UPDATE OF ii",
                line_ids,
            )
            locked_lines = cur.fetchall()
            if (
                len(locked_lines) != len(lines)
                or any(
                    row["item_type"] != "medicine"
                    or row["clearance_id"] is not None
                    or row["invoice_status"] != "paid"
                    or row["sale_at"].date() > clearing_date
                    or row["batch_id"] is None
                    or row["purchase_price"] is None
                    for row in locked_lines
                )
            ):
                raise ValueError("Some medicine sales are no longer ready to clear. Please preview again.")

            revenue, cost = _line_totals(lines)
            clearance_no = next_doc_no(cur, "clearance")
            cur.execute(
                "INSERT INTO medicine_clearances "
                "(clearance_no, clearing_date, lines_cleared, revenue, cost, notes, cleared_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    clearance_no, clearing_date, len(lines), revenue, cost,
                    notes, g.user["id"],
                ),
            )
            clearance_id = cur.fetchone()["id"]
            cur.execute(
                f"UPDATE invoice_items SET clearance_id = %s WHERE id IN ({placeholders}) "
                "AND clearance_id IS NULL AND item_type = 'medicine'",
                [clearance_id, *line_ids],
            )
            if cur.rowcount != len(lines):
                raise ValueError("Some medicine sales are no longer ready to clear. Please preview again.")
            audit(
                "clear",
                "medicine_clearance",
                clearance_id,
                {
                    "clearance_no": clearance_no,
                    "clearing_date": clearing_date.isoformat(),
                    "lines_cleared": len(lines),
                    "revenue": str(revenue),
                    "cost": str(cost),
                },
                cur=cur,
            )
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("finance.medicine_sales"))

    line_word = "line" if len(lines) == 1 else "lines"
    flash(f"Cleared {len(lines)} medicine {line_word} in {clearance_no}.", "ok")
    return redirect(url_for("finance.clearance_detail", clearance_id=clearance_id))


@bp.route("/clearances")
@roles_required()
def clearances():
    rows = fetch_all(
        "SELECT c.id, c.clearance_no, c.clearing_date, c.lines_cleared, c.revenue, c.cost, "
        "c.notes, c.cleared_at, u.full_name AS cleared_by_name "
        "FROM medicine_clearances c JOIN users u ON u.id = c.cleared_by "
        "ORDER BY c.clearing_date DESC, c.id DESC LIMIT 200",
    )
    return render_template("finance/clearances.html", tab="clearances", rows=rows)


@bp.route("/clearances/<int:clearance_id>")
@roles_required()
def clearance_detail(clearance_id):
    clearance = fetch_one(
        "SELECT c.*, u.full_name AS cleared_by_name FROM medicine_clearances c "
        "JOIN users u ON u.id = c.cleared_by WHERE c.id = %s",
        (clearance_id,),
    )
    if clearance is None:
        abort(404)
    rows = fetch_all(
        "SELECT ii.id, ii.invoice_id, i.invoice_no, ii.description, ii.quantity, ii.unit_price, "
        "ii.line_total, med.name AS medicine_name, med.strength, med.form, b.batch_no, "
        "ii.quantity * b.purchase_price AS cost "
        "FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        "JOIN medicines med ON med.id = ii.medicine_id "
        "JOIN medicine_batches b ON b.id = ii.batch_id "
        "WHERE ii.clearance_id = %s AND ii.item_type = 'medicine' ORDER BY med.name, ii.id",
        (clearance_id,),
    )
    summary = fetch_all(
        "SELECT med.name AS medicine_name, med.strength, med.form, SUM(ii.quantity) AS units, "
        "SUM(ii.line_total) AS revenue, SUM(ii.quantity * b.purchase_price) AS cost "
        "FROM invoice_items ii JOIN medicines med ON med.id = ii.medicine_id "
        "JOIN medicine_batches b ON b.id = ii.batch_id "
        "WHERE ii.clearance_id = %s AND ii.item_type = 'medicine' "
        "GROUP BY med.id, med.name, med.strength, med.form ORDER BY med.name",
        (clearance_id,),
    )
    clearance["gross_profit"] = clearance["revenue"] - clearance["cost"]
    for item in summary:
        item["gross_profit"] = item["revenue"] - item["cost"]
    return render_template(
        "finance/clearance_detail.html",
        tab="clearances",
        clearance=clearance,
        rows=rows,
        summary=summary,
    )


@bp.route("/reconciliation", methods=["GET", "POST"])
@roles_required()
def reconciliation():
    today = date.today()
    default_start = today.replace(day=1)
    raw_from, raw_to = _request_value("date_from"), _request_value("date_to")
    date_from = parse_date(raw_from) if raw_from else default_start
    date_to = parse_date(raw_to) if raw_to else today
    errors = []
    if raw_from and date_from is None:
        errors.append("Enter a valid start date.")
    if raw_to and date_to is None:
        errors.append("Enter a valid end date.")
    if date_from and date_to and date_from > date_to:
        errors.append("The start date must be on or before the end date.")
    if errors:
        for error in errors:
            flash(error, "error")
        date_from, date_to = default_start, today

    day_after = date_to + timedelta(days=1)
    rows = fetch_all(
        "WITH stock_totals AS ("
        " SELECT medicine_id, SUM(ABS(quantity_change)) AS stock_units "
        " FROM stock_movements WHERE movement_type IN ('sold', 'dispensed') "
        " AND created_at >= %s AND created_at < %s GROUP BY medicine_id"
        "), invoice_totals AS ("
        " SELECT ii.medicine_id, SUM(ii.quantity) AS invoice_units "
        " FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id "
        " WHERE ii.item_type = 'medicine' AND " + SALE_DATE_SQL + " >= %s "
        " AND " + SALE_DATE_SQL + " < %s "
        " GROUP BY ii.medicine_id"
        ") SELECT med.id, med.name, med.strength, med.form, "
        "COALESCE(s.stock_units, 0) AS stock_units, "
        "COALESCE(v.invoice_units, 0) AS invoice_units, "
        "COALESCE(s.stock_units, 0) - COALESCE(v.invoice_units, 0) AS difference "
        "FROM medicines med LEFT JOIN stock_totals s ON s.medicine_id = med.id "
        "LEFT JOIN invoice_totals v ON v.medicine_id = med.id "
        "WHERE s.medicine_id IS NOT NULL OR v.medicine_id IS NOT NULL "
        "ORDER BY med.name",
        (date_from, day_after, date_from, day_after),
    )
    mismatches = [row for row in rows if row["difference"] != 0]
    return render_template(
        "finance/reconciliation.html",
        tab="reconciliation",
        date_from=date_from,
        date_to=date_to,
        rows=rows,
        mismatches=mismatches,
    )
