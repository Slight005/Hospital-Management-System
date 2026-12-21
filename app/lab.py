from decimal import Decimal, InvalidOperation

from flask import (Blueprint, abort, flash, g, redirect, render_template, request,
                   url_for)

from .auth import audit, roles_required
from .db import fetch_all, fetch_one, transaction
from .invoicing import add_item, get_or_create_visit_invoice, recalculate
from .numbering import next_doc_no

bp = Blueprint("lab", __name__, url_prefix="/lab")
ROLES = ("lab_technician", "clinical_officer")
MAX_PRICE = Decimal("9999999999.99")


def parse_price(raw):
    try:
        price = Decimal((raw or "").replace(",", "").strip())
        if not price.is_finite() or price < 0 or price > MAX_PRICE:
            return None
        return price.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def lab_request_or_404(request_id):
    row = fetch_one(
        "SELECT lr.*, p.patient_no, p.full_name AS patient_name, "
        "v.visit_datetime, u.full_name AS requested_by_name, "
        "release_user.full_name AS released_by_name "
        "FROM lab_requests lr JOIN patients p ON p.id = lr.patient_id "
        "LEFT JOIN visits v ON v.id = lr.visit_id "
        "JOIN users u ON u.id = lr.requested_by "
        "LEFT JOIN users release_user ON release_user.id = lr.released_by "
        "WHERE lr.id = %s",
        (request_id,),
    )
    if row is None:
        abort(404)
    return row


@bp.route("/")
@roles_required(*ROLES)
def index():
    status = (request.args.get("status") or "").strip()
    allowed_statuses = ("pending", "in_progress", "completed", "released")
    if status and status not in allowed_statuses:
        flash("Choose a valid laboratory request status.", "error")
        status = ""
    visits = []
    tests = []
    if g.user["role"] in ("admin", "clinical_officer"):
        visits = fetch_all(
            "SELECT v.id, v.visit_datetime, p.patient_no, p.full_name AS patient_name "
            "FROM visits v JOIN patients p ON p.id = v.patient_id "
            "WHERE v.status = 'open' ORDER BY v.visit_datetime DESC LIMIT 100"
        )
        tests = fetch_all(
            "SELECT id, name, price, sample_type FROM lab_tests "
            "WHERE is_active = 1 ORDER BY name"
        )
    clauses, params = [], []
    if status:
        clauses.append("lr.status = %s")
        params.append(status)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    requests = fetch_all(
        "SELECT lr.id, lr.request_no, lr.status, lr.created_at, p.patient_no, "
        "p.full_name AS patient_name, u.full_name AS requested_by_name, "
        "(SELECT COUNT(*) FROM lab_request_tests lrt WHERE lrt.lab_request_id = lr.id) "
        "AS test_count FROM lab_requests lr JOIN patients p ON p.id = lr.patient_id "
        "JOIN users u ON u.id = lr.requested_by" + where
        + " ORDER BY lr.created_at DESC, lr.id DESC LIMIT 100",
        params,
    )
    return render_template(
        "lab/index.html", requests=requests, visits=visits, tests=tests, status=status,
        statuses=allowed_statuses,
    )


@bp.route("/requests", methods=["POST"])
@roles_required("clinical_officer")
def create_request():
    try:
        visit_id = int(request.form.get("visit_id", ""))
    except ValueError:
        flash("Choose a valid patient visit.", "error")
        return redirect(url_for("lab.index"))
    back = redirect(url_for("patients.visit", visit_id=visit_id) + "#laboratory")
    try:
        test_ids = list(dict.fromkeys(int(value) for value in request.form.getlist("test_ids")))
    except ValueError:
        flash("Choose valid laboratory tests.", "error")
        return back
    if not test_ids or len(test_ids) > 30:
        flash("Choose between 1 and 30 laboratory tests.", "error")
        return back

    try:
        with transaction() as cur:
            cur.execute(
                "SELECT id, patient_id, status, workflow_status FROM visits WHERE id = %s FOR UPDATE",
                (visit_id,),
            )
            visit = cur.fetchone()
            if visit is None:
                abort(404)
            if visit["status"] != "open":
                raise ValueError("Laboratory tests can only be requested for an open visit.")
            if visit["workflow_status"] == "awaiting_consultation":
                cur.execute("UPDATE visits SET workflow_status = 'awaiting_investigation' WHERE id = %s",
                            (visit_id,))

            selected_tests = []
            for test_id in test_ids:
                cur.execute(
                    "SELECT id, name, price FROM lab_tests WHERE id = %s AND is_active = 1 FOR UPDATE",
                    (test_id,),
                )
                test = cur.fetchone()
                if test is None:
                    raise ValueError("One of the selected laboratory tests is no longer available.")
                selected_tests.append(test)

            request_no = next_doc_no(cur, "lab_request")
            cur.execute(
                "INSERT INTO lab_requests (request_no, patient_id, visit_id, requested_by) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (request_no, visit["patient_id"], visit_id, g.user["id"]),
            )
            request_id = cur.fetchone()["id"]
            cur.execute(
                "SELECT id FROM invoices WHERE visit_id = %s AND status <> 'void' "
                "ORDER BY id DESC LIMIT 1 FOR UPDATE",
                (visit_id,),
            )
            existing_invoice = cur.fetchone()
            invoice_id = get_or_create_visit_invoice(
                cur, visit["patient_id"], visit_id, g.user["id"]
            )
            cur.execute("SELECT id, status FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
            invoice = cur.fetchone()
            if invoice is None or invoice["status"] == "void":
                raise ValueError("A valid invoice could not be prepared for these laboratory charges.")
            if existing_invoice is None:
                cur.execute("SELECT invoice_no FROM invoices WHERE id = %s", (invoice_id,))
                invoice_no = cur.fetchone()["invoice_no"]

            for test in selected_tests:
                cur.execute(
                    "INSERT INTO lab_request_tests (lab_request_id, lab_test_id, price_charged) "
                    "VALUES (%s, %s, %s) RETURNING id",
                    (request_id, test["id"], test["price"]),
                )
                request_test_id = cur.fetchone()["id"]
                add_item(
                    cur, invoice_id, "lab_test", test["name"], 1, test["price"],
                    lab_request_test_id=request_test_id,
                )
            recalculate(cur, invoice_id)
    except ValueError as exc:
        flash(str(exc), "error")
        return back

    audit(
        "create", "lab_request", request_id,
        {"request_no": request_no, "visit_id": visit_id, "test_count": len(test_ids)},
    )
    if existing_invoice is None:
        audit("create", "invoice", invoice_id, {"invoice_no": invoice_no, "visit_id": visit_id})
    flash(f"Laboratory request {request_no} created and charges added to the visit invoice.", "ok")
    return redirect(url_for("lab.detail", request_id=request_id))


@bp.route("/catalog", methods=["GET", "POST"])
@roles_required("lab_technician")
def catalog():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        sample_type = (request.form.get("sample_type") or "").strip() or None
        reference = (request.form.get("default_reference_range") or "").strip() or None
        price = parse_price(request.form.get("price"))
        errors = []
        if not name or len(name) > 120:
            errors.append("Enter a test name of up to 120 characters.")
        if price is None:
            errors.append("Enter a valid price from 0 to 9,999,999,999.99.")
        if sample_type and len(sample_type) > 50:
            errors.append("Sample type must be no more than 50 characters.")
        if reference and len(reference) > 100:
            errors.append("Reference range must be no more than 100 characters.")
        if errors:
            for error in errors:
                flash(error, "error")
        else:
            with transaction() as cur:
                cur.execute(
                    "INSERT INTO lab_tests (name, price, sample_type, default_reference_range) "
                    "VALUES (%s, %s, %s, %s) RETURNING id",
                    (name, price, sample_type, reference),
                )
                test_id = cur.fetchone()["id"]
            audit("create", "lab_test", test_id, {"name": name, "price": str(price)})
            flash("Laboratory test added.", "ok")
            return redirect(url_for("lab.catalog"))
    tests = fetch_all(
        "SELECT id, name, price, sample_type, default_reference_range, is_active, "
        "EXISTS (SELECT 1 FROM lab_request_tests WHERE lab_test_id = lab_tests.id) AS has_history "
        "FROM lab_tests ORDER BY is_active DESC, name"
    )
    return render_template("lab/catalog.html", tests=tests)


@bp.route("/catalog/<int:test_id>/delete", methods=["POST"])
@roles_required("lab_technician")
def delete_catalog_test(test_id):
    with transaction() as cur:
        cur.execute("SELECT id, name, is_active FROM lab_tests WHERE id = %s FOR UPDATE", (test_id,))
        test = cur.fetchone()
        if test is None:
            abort(404)
        cur.execute("SELECT id FROM lab_request_tests WHERE lab_test_id = %s LIMIT 1", (test_id,))
        has_history = cur.fetchone() is not None
        if has_history and test["is_active"]:
            cur.execute("UPDATE lab_tests SET is_active = 0 WHERE id = %s", (test_id,))
        elif not has_history:
            cur.execute("DELETE FROM lab_tests WHERE id = %s", (test_id,))

    if has_history:
        if test["is_active"]:
            audit("deactivate", "lab_test", test_id, {"name": test["name"], "reason": "has lab history"})
            flash(f"{test['name']} has existing lab results, so it was made inactive instead of deleted.", "ok")
        else:
            flash(f"{test['name']} is already inactive and retained for lab history.", "ok")
    else:
        audit("delete", "lab_test", test_id, {"name": test["name"]})
        flash(f"{test['name']} deleted.", "ok")
    return redirect(url_for("lab.catalog"))


@bp.route("/catalog/clear", methods=["POST"])
@roles_required("lab_technician")
def clear_catalog():
    with transaction() as cur:
        cur.execute("SELECT COUNT(*) AS count FROM lab_tests")
        total = cur.fetchone()["count"]
        cur.execute(
            "UPDATE lab_tests SET is_active = 0 "
            "WHERE is_active = 1 AND EXISTS ("
            "SELECT 1 FROM lab_request_tests WHERE lab_test_id = lab_tests.id)"
        )
        archived = cur.rowcount
        cur.execute(
            "DELETE FROM lab_tests WHERE NOT EXISTS ("
            "SELECT 1 FROM lab_request_tests WHERE lab_request_tests.lab_test_id = lab_tests.id)"
        )
        deleted = cur.rowcount

    if total:
        audit("clear", "lab_test", None, {"deleted": deleted, "archived": archived})
        flash(f"Catalog cleared: {deleted} test(s) deleted; {archived} with lab history kept inactive.", "ok")
    else:
        flash("The laboratory catalog is already empty.", "ok")
    return redirect(url_for("lab.catalog"))


@bp.route("/<int:request_id>", methods=["GET", "POST"])
@roles_required(*ROLES)
def detail(request_id):
    lab_request = lab_request_or_404(request_id)
    # Smaller clinics often have a clinical officer enter results before a
    # dedicated laboratory technician is available. Keep catalog management
    # restricted, but permit those clinical users to record and release the
    # result that advances the visit workflow.
    is_lab_staff = g.user["role"] in ("admin", "lab_technician", "clinical_officer")
    if request.method == "POST":
        if not is_lab_staff:
            abort(403)
        action = (request.form.get("action") or "").strip()
        try:
            with transaction() as cur:
                cur.execute(
                    "SELECT id, status, visit_id FROM lab_requests WHERE id = %s FOR UPDATE",
                    (request_id,),
                )
                locked_request = cur.fetchone()
                if locked_request is None:
                    abort(404)
                if locked_request["status"] == "released":
                    raise ValueError("This laboratory report has already been released.")
                if action == "start":
                    if locked_request["status"] != "pending":
                        raise ValueError("Only pending laboratory requests can be started.")
                    cur.execute(
                        "UPDATE lab_requests SET status = 'in_progress' WHERE id = %s",
                        (request_id,),
                    )
                elif action in ("save_results", "release"):
                    cur.execute(
                        "SELECT id, result_value, result_unit, reference_range, remarks "
                        "FROM lab_request_tests WHERE lab_request_id = %s ORDER BY id FOR UPDATE",
                        (request_id,),
                    )
                    result_rows = cur.fetchall()
                    if not result_rows:
                        raise ValueError("This request has no laboratory tests.")
                    for row in result_rows:
                        value = (request.form.get(f"result_value_{row['id']}") or "").strip()
                        unit = (request.form.get(f"result_unit_{row['id']}") or "").strip()
                        reference = (request.form.get(f"reference_range_{row['id']}") or "").strip()
                        remarks = (request.form.get(f"remarks_{row['id']}") or "").strip()
                        if len(value) > 255 or len(unit) > 30 or len(reference) > 100 or len(remarks) > 255:
                            raise ValueError("One or more result fields exceed the allowed length.")
                        if action == "release" and not value:
                            raise ValueError("Enter a result for every test before releasing the report.")
                        cur.execute(
                            "UPDATE lab_request_tests SET result_value = %s, result_unit = %s, "
                            "reference_range = %s, remarks = %s, resulted_by = %s, "
                            "resulted_at = CURRENT_TIMESTAMP WHERE id = %s",
                            (value or None, unit or None, reference or None, remarks or None,
                             g.user["id"], row["id"]),
                        )
                    new_status = "released" if action == "release" else "completed"
                    if action == "release":
                        cur.execute(
                            "UPDATE lab_requests SET status = %s, released_by = %s, "
                            "released_at = CURRENT_TIMESTAMP WHERE id = %s",
                            (new_status, g.user["id"], request_id),
                        )
                        if locked_request["visit_id"] is not None:
                            cur.execute(
                                "SELECT COUNT(*) AS pending FROM lab_requests "
                                "WHERE visit_id = %s AND status <> 'released'",
                                (locked_request["visit_id"],),
                            )
                            if cur.fetchone()["pending"] == 0:
                                cur.execute(
                                    "UPDATE visits SET workflow_status = 'investigation_completed' "
                                    "WHERE id = %s AND status = 'open' "
                                    "AND workflow_status = 'awaiting_investigation'",
                                    (locked_request["visit_id"],),
                                )
                    else:
                        cur.execute(
                            "UPDATE lab_requests SET status = %s WHERE id = %s",
                            (new_status, request_id),
                        )
                else:
                    raise ValueError("Choose a valid laboratory action.")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("lab.detail", request_id=request_id))
        audit(action, "lab_request", request_id)
        flash(
            "Request moved to in progress." if action == "start"
            else "Laboratory report released." if action == "release"
            else "Laboratory results saved.",
            "ok",
        )
        return redirect(url_for("lab.detail", request_id=request_id))

    tests = fetch_all(
        "SELECT lrt.id, lt.name, lt.sample_type, lt.default_reference_range, "
        "lrt.price_charged, lrt.result_value, lrt.result_unit, "
        "COALESCE(lrt.reference_range, lt.default_reference_range) AS reference_range, "
        "lrt.remarks, u.full_name AS resulted_by_name "
        "FROM lab_request_tests lrt JOIN lab_tests lt ON lt.id = lrt.lab_test_id "
        "LEFT JOIN users u ON u.id = lrt.resulted_by "
        "WHERE lrt.lab_request_id = %s ORDER BY lrt.id",
        (request_id,),
    )
    if lab_request["status"] == "released":
        return redirect(url_for("lab.report", request_id=request_id))
    return render_template(
        "lab/detail.html", lab_request=lab_request, tests=tests, is_lab_staff=is_lab_staff,
    )


@bp.route("/<int:request_id>/report")
@roles_required(*ROLES)
def report(request_id):
    lab_request = lab_request_or_404(request_id)
    if lab_request["status"] != "released":
        abort(404)
    tests = fetch_all(
        "SELECT lt.name, lt.sample_type, lrt.result_value, lrt.result_unit, "
        "COALESCE(lrt.reference_range, lt.default_reference_range) AS reference_range, "
        "lrt.remarks "
        "FROM lab_request_tests lrt JOIN lab_tests lt ON lt.id = lrt.lab_test_id "
        "WHERE lrt.lab_request_id = %s ORDER BY lrt.id",
        (request_id,),
    )
    return render_template("lab/report.html", lab_request=lab_request, tests=tests)
