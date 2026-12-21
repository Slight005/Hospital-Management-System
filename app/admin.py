import re
from decimal import Decimal

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
import psycopg
from werkzeug.security import generate_password_hash

from .auth import ROLES, audit, roles_required
from .db import fetch_all, fetch_one, transaction

bp = Blueprint("admin", __name__, url_prefix="/admin")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,50}$")
MIN_PASSWORD_LENGTH = 12
ROLE_ACCESS = (
    ("admin", "All modules, staff accounts, activity log, and administrator-only actions."),
    ("receptionist", "Patient registration and records, starting visits, and billing."),
    ("clinical_officer", "Patient records and clinical visits; request lab tests and view reports."),
    ("pharmacist", "Pharmacy stock, prescriptions, dispensing, and over-the-counter sales."),
    ("lab_technician", "Laboratory requests, results, reports, and test catalog."),
    ("cashier", "Billing, payments, and receipt printing."),
)


@bp.route("/")
@roles_required()
def staff():
    users = fetch_all(
        "SELECT id, full_name, username, role, is_active, created_at, "
        "price_review_status, price_review_request_id FROM users "
        "WHERE is_deleted = FALSE ORDER BY is_active DESC, full_name, id"
    )
    pending_price_requests = fetch_one(
        "SELECT COUNT(*) AS count FROM medicine_price_requests WHERE status = 'pending'"
    )["count"]
    return render_template("admin/staff.html", users=users, roles=ROLES, role_access=ROLE_ACCESS,
                           pending_price_requests=pending_price_requests)


@bp.route("/staff", methods=["POST"])
@roles_required()
def create_staff():
    full_name = (request.form.get("full_name") or "").strip()
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    role = (request.form.get("role") or "").strip()
    errors = []
    if not 2 <= len(full_name) <= 120:
        errors.append("Enter a staff name between 2 and 120 characters.")
    if not USERNAME_RE.fullmatch(username):
        errors.append("Username must be 3 to 50 characters using letters, numbers, dots, underscores, or hyphens.")
    if not MIN_PASSWORD_LENGTH <= len(password) <= 128:
        errors.append(f"Password must be between {MIN_PASSWORD_LENGTH} and 128 characters.")
    if role not in ROLES:
        errors.append("Choose a valid staff role.")
    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("admin.staff"))

    password_hash = generate_password_hash(password)
    try:
        with transaction() as cur:
            cur.execute(
                "INSERT INTO users (full_name, username, password_hash, role) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (full_name, username, password_hash, role),
            )
            user_id = cur.fetchone()["id"]
    except psycopg.errors.UniqueViolation:
        flash("That username is already in use.", "error")
        return redirect(url_for("admin.staff"))

    audit("create", "user", user_id, {"username": username, "role": role})
    flash(f"Staff account for {full_name} created.", "ok")
    return redirect(url_for("admin.staff"))


@bp.route("/staff/<int:user_id>/update", methods=["POST"])
@roles_required()
def update_staff(user_id):
    full_name = (request.form.get("full_name") or "").strip()
    username = (request.form.get("username") or "").strip()
    role = (request.form.get("role") or "").strip()
    is_active = 1 if request.form.get("is_active") == "1" else 0
    errors = []
    if not 2 <= len(full_name) <= 120:
        errors.append("Enter a staff name between 2 and 120 characters.")
    if not USERNAME_RE.fullmatch(username):
        errors.append("Username must be 3 to 50 characters using letters, numbers, dots, underscores, or hyphens.")
    if role not in ROLES:
        errors.append("Choose a valid staff role.")
    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("admin.staff"))
    if user_id == g.user["id"] and (not is_active or role != "admin"):
        flash("You cannot deactivate or remove your own administrator access.", "error")
        return redirect(url_for("admin.staff"))

    try:
        with transaction() as cur:
            cur.execute("SELECT * FROM users WHERE id = %s FOR UPDATE", (user_id,))
            target = cur.fetchone()
            if target is None:
                abort(404)
            if target["is_deleted"]:
                abort(404)
            if target["price_review_status"] == "pending" and is_active:
                raise ValueError("Review the pending medicine price request before reactivating this account.")
            cur.execute(
                "SELECT COUNT(*) AS count FROM users "
                "WHERE role = 'admin' AND is_active = 1 AND is_deleted = FALSE"
            )
            active_admins = cur.fetchone()["count"]
            will_be_active_admin = is_active and role == "admin"
            was_active_admin = target["is_active"] and target["role"] == "admin"
            if was_active_admin and not will_be_active_admin and active_admins <= 1:
                raise ValueError("The clinic must keep at least one active administrator.")
            cur.execute(
                "UPDATE users SET full_name = %s, username = %s, role = %s, "
                "is_active = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (full_name, username, role, is_active, user_id),
            )
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.staff"))
    except psycopg.errors.UniqueViolation:
        flash("That username is already in use.", "error")
        return redirect(url_for("admin.staff"))

    audit(
        "update", "user", user_id,
        {"username": username, "role": role, "is_active": bool(is_active)},
    )
    flash(f"Staff account for {full_name} updated.", "ok")
    return redirect(url_for("admin.staff"))


@bp.route("/price-requests")
@roles_required()
def medicine_price_requests():
    requests = fetch_all(
        "SELECT * FROM medicine_price_requests WHERE status = 'pending' "
        "ORDER BY created_at, id"
    )
    if requests:
        medicine_ids = list({item["medicine_id"] for item in requests})
        placeholders = ", ".join(["%s"] * len(medicine_ids))
        medicines = fetch_all(
            f"SELECT id, selling_price FROM medicines WHERE id IN ({placeholders})",
            tuple(medicine_ids),
        )
        current_prices = {medicine["id"]: medicine["selling_price"] for medicine in medicines}
        for item in requests:
            item["current_price"] = current_prices.get(item["medicine_id"])
    return render_template("admin/price_requests.html", requests=requests)


@bp.route("/price-requests/<int:request_id>/approve", methods=["POST"])
@roles_required()
def approve_medicine_price_request(request_id):
    with transaction() as cur:
        cur.execute(
            "SELECT * FROM medicine_price_requests WHERE id = %s AND status = 'pending' FOR UPDATE",
            (request_id,),
        )
        price_request = cur.fetchone()
        if price_request is None:
            abort(404)
        requested_price = Decimal(price_request["requested_price"])
        cur.execute(
            "UPDATE medicines SET selling_price = %s WHERE id = %s",
            (requested_price, price_request["medicine_id"]),
        )
        if cur.rowcount != 1:
            abort(404)
        cur.execute(
            "UPDATE medicine_price_requests SET status = 'approved', reviewed_by_id = %s, "
            "reviewed_by_name = %s, reviewed_at = CURRENT_TIMESTAMP WHERE id = %s",
            (g.user["id"], g.user["full_name"], request_id),
        )
        cur.execute(
            "UPDATE users SET is_active = 1, price_review_status = 'approved', "
            "price_review_request_id = NULL, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = %s AND price_review_request_id = %s AND price_review_status = 'pending'",
            (price_request["submitted_by_id"], request_id),
        )
        reactivated = cur.rowcount > 0
        audit(
            "price_change_approved", "medicine", price_request["medicine_id"],
            {"request_id": request_id, "requested_price": str(requested_price)}, cur=cur,
        )
    if reactivated:
        flash("Price request approved, price updated, and the staff account reactivated.", "ok")
    else:
        flash("Price request approved and price updated. The submitting account was not reactivated; check staff management.", "warn")
    return redirect(url_for("admin.medicine_price_requests"))


@bp.route("/price-requests/<int:request_id>/reject", methods=["POST"])
@roles_required()
def reject_medicine_price_request(request_id):
    with transaction() as cur:
        cur.execute(
            "SELECT * FROM medicine_price_requests WHERE id = %s AND status = 'pending' FOR UPDATE",
            (request_id,),
        )
        price_request = cur.fetchone()
        if price_request is None:
            abort(404)
        cur.execute(
            "UPDATE medicine_price_requests SET status = 'rejected', reviewed_by_id = %s, "
            "reviewed_by_name = %s, reviewed_at = CURRENT_TIMESTAMP WHERE id = %s",
            (g.user["id"], g.user["full_name"], request_id),
        )
        cur.execute(
            "UPDATE users SET price_review_status = 'rejected', updated_at = CURRENT_TIMESTAMP "
            "WHERE id = %s AND price_review_request_id = %s AND price_review_status = 'pending'",
            (price_request["submitted_by_id"], request_id),
        )
        audit(
            "price_change_rejected", "medicine", price_request["medicine_id"],
            {"request_id": request_id, "requested_price": price_request["requested_price"]}, cur=cur,
        )
    flash("Price request rejected. The account remains inactive; you can reactivate it from staff management.", "ok")
    return redirect(url_for("admin.medicine_price_requests"))


@bp.route("/staff/<int:user_id>/delete", methods=["POST"])
@roles_required()
def delete_staff(user_id):
    if user_id == g.user["id"]:
        flash("You cannot delete your own account.", "error")
        return redirect(url_for("admin.staff"))

    try:
        with transaction() as cur:
            cur.execute("SELECT * FROM users WHERE id = %s FOR UPDATE", (user_id,))
            target = cur.fetchone()
            if target is None or target["is_deleted"]:
                abort(404)
            cur.execute(
                "SELECT COUNT(*) AS count FROM users "
                "WHERE role = 'admin' AND is_active = 1 AND is_deleted = FALSE"
            )
            active_admins = cur.fetchone()["count"]
            if target["role"] == "admin" and target["is_active"] and active_admins <= 1:
                raise ValueError("The clinic must keep at least one active administrator.")
            cur.execute(
                "UPDATE users SET is_active = 0, is_deleted = TRUE, "
                "deleted_at = CURRENT_TIMESTAMP, password_hash = NULL WHERE id = %s",
                (user_id,),
            )
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.staff"))

    audit("delete", "user", user_id, {"username": target["username"], "role": target["role"]})
    flash(f"Staff account for {target['full_name']} deleted.", "ok")
    return redirect(url_for("admin.staff"))


@bp.route("/staff/<int:user_id>/password", methods=["POST"])
@roles_required()
def reset_password(user_id):
    password = request.form.get("password") or ""
    if not MIN_PASSWORD_LENGTH <= len(password) <= 128:
        flash(f"Password must be between {MIN_PASSWORD_LENGTH} and 128 characters.", "error")
        return redirect(url_for("admin.staff"))
    password_hash = generate_password_hash(password)
    with transaction() as cur:
        cur.execute(
            "SELECT id, username FROM users WHERE id = %s AND is_deleted = FALSE",
            (user_id,),
        )
        target = cur.fetchone()
        if target is None:
            abort(404)
        cur.execute(
            "UPDATE users SET password_hash = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (password_hash, user_id),
        )
    audit("password_reset", "user", user_id, {"username": target["username"]})
    flash(f"Password reset for {target['username']}.", "ok")
    return redirect(url_for("admin.staff"))


@bp.route("/audit")
@roles_required()
def audit_log():
    action = (request.args.get("action") or "").strip()[:60]
    entity = (request.args.get("entity") or "").strip()[:40]
    conditions = []
    params = []
    if action:
        conditions.append("a.action = %s")
        params.append(action)
    if entity:
        conditions.append("a.entity = %s")
        params.append(entity)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    entries = fetch_all(
        "SELECT a.*, u.full_name AS user_name, u.username FROM audit_log a "
        "LEFT JOIN users u ON u.id = a.user_id "
        f"{where} ORDER BY a.created_at DESC, a.id DESC LIMIT 200",
        tuple(params),
    )
    return render_template("admin/audit.html", entries=entries, action=action, entity=entity)
