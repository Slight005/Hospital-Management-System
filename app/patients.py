from datetime import date, datetime

from flask import (Blueprint, abort, flash, g, redirect, render_template,
                   request, url_for)
import psycopg

from .auth import audit, roles_required
from .db import fetch_all, fetch_one, transaction
from .numbering import next_doc_no

bp = Blueprint("patients", __name__, url_prefix="/patients")

FRONT_DESK = ("receptionist", "clinical_officer")   # admin is always allowed
CLINICAL = ("clinical_officer",)
SEXES = ("male", "female", "other")

# (column, label, lowest, highest, whole number?)
VITALS = [
    ("temperature_c", "Temperature", 25, 45, False),
    ("bp_systolic", "Blood pressure (top number)", 40, 300, True),
    ("bp_diastolic", "Blood pressure (bottom number)", 20, 200, True),
    ("pulse_bpm", "Pulse", 20, 250, True),
    ("resp_rate", "Respiratory rate", 5, 80, True),
    ("spo2_percent", "Oxygen saturation", 50, 100, True),
    ("weight_kg", "Weight", 0.3, 400, False),
    ("height_cm", "Height", 20, 250, False),
]
VISIT_TEXT = ("presenting_complaints", "clinical_history", "examination_findings",
              "local_examination", "diagnosis", "treatment_plan",
              "consult_past_surgical_history", "triage_assessment",
              "triage_medical_history", "triage_immediate_assistance",
              "triage_destination", "triage_monitoring", "consult_allergies",
              "consult_past_illnesses", "consult_current_medications",
              "consult_family_history", "consult_onset", "consult_severity",
              "consult_duration", "consult_aggravating_factors",
              "consult_relieving_factors", "consult_investigations",
              "consult_patient_education", "consult_referral_follow_up")
TRIAGE_CATEGORIES = ("yellow", "green")
VISIT_SECTIONS = ("all", "triage", "consultation")
TRIAGE_VITALS = tuple(vital for vital in VITALS if vital[0] != "bp_diastolic")


def can_see_clinical():
    return g.user["role"] in ("clinical_officer", "admin")


@bp.app_template_global()
def patient_age(p):
    dob = p.get("date_of_birth")
    if dob:
        today = date.today()
        years = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if years >= 1:
            return f"{years} yrs"
        months = (today.year - dob.year) * 12 + today.month - dob.month - (today.day < dob.day)
        return f"{max(months, 0)} months"
    if p.get("age_years") is not None:
        return f"{p['age_years']} yrs"
    return "unknown"


def get_patient(patient_id):
    patient = fetch_one("SELECT * FROM patients WHERE id = %s", (patient_id,))
    if patient is None:
        abort(404)
    return patient


def _placeholders(values):
    return ", ".join(["%s"] * len(values))


def _delete_patient_history(cur, patient_id):
    """Remove one patient's dependent records in foreign-key-safe order."""
    cur.execute("SELECT id FROM visits WHERE patient_id = %s FOR UPDATE", (patient_id,))
    visit_ids = [row["id"] for row in cur.fetchall()]
    visit_filter = _placeholders(visit_ids)

    prescription_ids = []
    if visit_ids:
        cur.execute(
            f"SELECT id FROM prescriptions WHERE visit_id IN ({visit_filter}) FOR UPDATE",
            visit_ids,
        )
        prescription_ids = [row["id"] for row in cur.fetchall()]

    cur.execute("SELECT id FROM lab_requests WHERE patient_id = %s FOR UPDATE", (patient_id,))
    lab_request_ids = [row["id"] for row in cur.fetchall()]

    invoice_query = "SELECT id FROM invoices WHERE patient_id = %s"
    invoice_params = [patient_id]
    if visit_ids:
        invoice_query += f" OR visit_id IN ({visit_filter})"
        invoice_params.extend(visit_ids)
    cur.execute(invoice_query + " FOR UPDATE", invoice_params)
    invoice_ids = list({row["id"] for row in cur.fetchall()})
    invoice_filter = _placeholders(invoice_ids)

    invoice_item_ids = []
    payment_ids = []
    receipt_ids = []
    if invoice_ids:
        cur.execute(
            f"SELECT id FROM invoice_items WHERE invoice_id IN ({invoice_filter}) FOR UPDATE",
            invoice_ids,
        )
        invoice_item_ids = [row["id"] for row in cur.fetchall()]
        cur.execute(
            f"SELECT id FROM payments WHERE invoice_id IN ({invoice_filter}) FOR UPDATE",
            invoice_ids,
        )
        payment_ids = [row["id"] for row in cur.fetchall()]
        if payment_ids:
            payment_filter = _placeholders(payment_ids)
            cur.execute(
                f"SELECT id FROM receipts WHERE payment_id IN ({payment_filter}) FOR UPDATE",
                payment_ids,
            )
            receipt_ids = [row["id"] for row in cur.fetchall()]

    if prescription_ids:
        prescription_filter = _placeholders(prescription_ids)
        cur.execute(
            f"DELETE FROM stock_movements WHERE reference_type = 'prescription' "
            f"AND reference_id IN ({prescription_filter})",
            prescription_ids,
        )
    if invoice_ids:
        cur.execute(f"DELETE FROM mpesa_transactions WHERE invoice_id IN ({invoice_filter})", invoice_ids)
        if payment_ids:
            cur.execute(f"DELETE FROM receipts WHERE payment_id IN ({payment_filter})", payment_ids)
        cur.execute(f"DELETE FROM payments WHERE invoice_id IN ({invoice_filter})", invoice_ids)
        cur.execute(f"DELETE FROM invoices WHERE id IN ({invoice_filter})", invoice_ids)
    if lab_request_ids:
        cur.execute(
            f"DELETE FROM lab_requests WHERE id IN ({_placeholders(lab_request_ids)})",
            lab_request_ids,
        )
    if visit_ids:
        cur.execute(f"DELETE FROM prescriptions WHERE visit_id IN ({visit_filter})", visit_ids)
        cur.execute(f"DELETE FROM visits WHERE id IN ({visit_filter})", visit_ids)
    cur.execute("DELETE FROM patients WHERE id = %s", (patient_id,))

    return {
        "patient": [patient_id],
        "visit": visit_ids,
        "prescription": prescription_ids,
        "lab_request": lab_request_ids,
        "invoice": invoice_ids,
        "invoice_item": invoice_item_ids,
        "payment": payment_ids,
        "receipt": receipt_ids,
    }


def _delete_patient_audit_records(cur, record_ids):
    criteria, params = [], []
    for entity, ids in record_ids.items():
        if ids:
            placeholders = _placeholders(ids)
            criteria.append(f"(entity = %s AND entity_id IN ({placeholders}))")
            params.extend((entity, *ids))
    if criteria:
        cur.execute("DELETE FROM audit_log WHERE " + " OR ".join(criteria), params)


def clean_phone(raw):
    raw = (raw or "").strip().replace(" ", "").replace("-", "")
    if not raw:
        return None, None
    digits = raw[1:] if raw.startswith("+") else raw
    if not digits.isdigit() or not 9 <= len(digits) <= 15:
        return None, "Enter a valid phone number, for example 0712345678."
    return raw, None


def parse_patient_form(form):
    errors, data = [], {}
    data["full_name"] = (form.get("full_name") or "").strip()
    if not data["full_name"]:
        errors.append("Enter the patient's full name.")
    elif len(data["full_name"]) > 120:
        errors.append("The name is too long.")

    data["sex"] = form.get("sex")
    if data["sex"] not in SEXES:
        errors.append("Choose the patient's sex.")

    data["date_of_birth"], data["age_years"] = None, None
    dob_raw = (form.get("date_of_birth") or "").strip()
    age_raw = (form.get("age_years") or "").strip()
    if dob_raw:
        try:
            dob = datetime.strptime(dob_raw, "%Y-%m-%d").date()
            if dob > date.today() or dob.year < 1900:
                errors.append("The date of birth is not valid.")
            else:
                data["date_of_birth"] = dob
        except ValueError:
            errors.append("The date of birth is not valid.")
    elif age_raw:
        if age_raw.isdigit() and 0 <= int(age_raw) <= 120:
            data["age_years"] = int(age_raw)
        else:
            errors.append("Age must be a whole number from 0 to 120.")
    else:
        errors.append("Enter the date of birth, or the age if the date is not known.")

    data["phone"], err = clean_phone(form.get("phone"))
    if err:
        errors.append(err)
    data["next_of_kin_phone"], err = clean_phone(form.get("next_of_kin_phone"))
    if err:
        errors.append("Next of kin phone: " + err[0].lower() + err[1:])

    data["email"] = (form.get("email") or "").strip() or None
    if data["email"] and "@" not in data["email"]:
        errors.append("Enter a valid email address.")
    data["address"] = (form.get("address") or "").strip() or None
    data["next_of_kin_name"] = (form.get("next_of_kin_name") or "").strip() or None
    return data, errors


def parse_visit_form(form, section="all"):
    errors, data = [], {}
    vital_fields = TRIAGE_VITALS if section == "triage" else VITALS
    text_fields = VISIT_TEXT if section in ("all", "consultation") else ()
    blood_pressure = form.get("blood_pressure")
    if blood_pressure is not None:
        raw_pressure = blood_pressure.strip()
        if not raw_pressure:
            data["bp_systolic"] = data["bp_diastolic"] = None
        else:
            pressure_parts = raw_pressure.split("/")
            if (len(pressure_parts) != 2
                    or not all(part.strip().isdigit() for part in pressure_parts)):
                errors.append("Enter blood pressure as systolic/diastolic, for example 120/80.")
            else:
                systolic, diastolic = (int(part.strip()) for part in pressure_parts)
                data["bp_systolic"], data["bp_diastolic"] = systolic, diastolic
                if not 40 <= systolic <= 300:
                    errors.append("Blood pressure (top number) should be between 40 and 300.")
                if not 20 <= diastolic <= 200:
                    errors.append("Blood pressure (bottom number) should be between 20 and 200.")
                if systolic <= diastolic:
                    errors.append("The top blood pressure number must be higher than the bottom one.")
    for key, label, low, high, whole in vital_fields:
        if blood_pressure is not None and key in ("bp_systolic", "bp_diastolic"):
            continue
        raw = (form.get(key) or "").strip()
        if not raw:
            data[key] = None
            continue
        try:
            value = int(raw) if whole else round(float(raw), 1)
        except ValueError:
            errors.append(f"{label} must be a number.")
            continue
        if not low <= value <= high:
            errors.append(f"{label} should be between {low} and {high}.")
            continue
        data[key] = value
    sys_, dia = data.get("bp_systolic"), data.get("bp_diastolic")
    if blood_pressure is None and sys_ and dia and dia >= sys_:
        errors.append("The top blood pressure number must be higher than the bottom one.")
    for key in text_fields:
        data[key] = (form.get(key) or "").strip() or None
        if key in ("consult_onset", "consult_severity", "consult_duration"):
            if data[key] and len(data[key]) > 255:
                errors.append("Onset, severity and duration entries must be 255 characters or fewer.")
    if section in ("triage", "consultation", "all"):
        data["triage_category"] = (form.get("triage_category") or "").strip() or None
        if data["triage_category"] and data["triage_category"] not in TRIAGE_CATEGORIES:
            errors.append("Choose a valid triage category.")
    return data, errors


# ---------------------------------------------------------------- patients

@bp.route("/")
@roles_required(*FRONT_DESK)
def index():
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        patients = fetch_all(
            "SELECT * FROM patients WHERE full_name LIKE %s OR patient_no LIKE %s OR phone LIKE %s "
            "ORDER BY full_name LIMIT 50", (like, like, like))
    else:
        patients = fetch_all("SELECT * FROM patients ORDER BY created_at DESC LIMIT 50")
    return render_template("patients/list.html", patients=patients, q=q)


@bp.route("/new", methods=["GET", "POST"])
@roles_required(*FRONT_DESK)
def new():
    values, errors, duplicate = {}, [], None
    if request.method == "POST":
        values = request.form.to_dict()
        data, errors = parse_patient_form(request.form)
        if not errors and data["phone"] and not request.form.get("confirm_duplicate"):
            duplicate = fetch_one(
                "SELECT id, patient_no, full_name FROM patients "
                "WHERE phone = %s AND LOWER(full_name) = LOWER(%s) LIMIT 1",
                (data["phone"], data["full_name"]))
        if not errors and not duplicate:
            with transaction() as cur:
                patient_no = next_doc_no(cur, "patient")
                cur.execute(
                    "INSERT INTO patients (patient_no, full_name, date_of_birth, age_years, sex, phone, "
                    "email, address, next_of_kin_name, next_of_kin_phone, created_by) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (patient_no, data["full_name"], data["date_of_birth"], data["age_years"],
                     data["sex"], data["phone"], data["email"], data["address"],
                     data["next_of_kin_name"], data["next_of_kin_phone"], g.user["id"]))
                patient_id = cur.fetchone()["id"]
            audit("create", "patient", patient_id, {"patient_no": patient_no})
            flash(f"Registered {data['full_name']} with patient number {patient_no}.", "ok")
            return redirect(url_for("patients.detail", patient_id=patient_id))
    return render_template("patients/form.html", title="Register a patient",
                           values=values, errors=errors, duplicate=duplicate,
                           submit_label="Register patient")


@bp.route("/<int:patient_id>")
@roles_required(*FRONT_DESK)
def detail(patient_id):
    patient = get_patient(patient_id)
    visits = fetch_all(
        "SELECT v.id, v.visit_datetime, v.status, v.workflow_status, v.presenting_complaints, v.diagnosis, "
        "u.full_name AS clinician, i.id AS invoice_id, i.invoice_no "
        "FROM visits v LEFT JOIN users u ON u.id = v.clinician_id "
        "LEFT JOIN invoices i ON i.id = (SELECT MAX(inv.id) FROM invoices inv "
        "WHERE inv.visit_id = v.id AND inv.status <> 'void') "
        "WHERE v.patient_id = %s ORDER BY v.visit_datetime DESC", (patient_id,))
    clinical = can_see_clinical()
    if not clinical:  # reception sees that visits happened, not what was found
        for v in visits:
            v["presenting_complaints"] = v["diagnosis"] = None
    audit("view", "patient", patient_id)
    return render_template("patients/detail.html", patient=patient, visits=visits, clinical=clinical)


@bp.route("/<int:patient_id>/edit", methods=["GET", "POST"])
@roles_required(*FRONT_DESK)
def edit(patient_id):
    patient = get_patient(patient_id)
    values, errors = dict(patient), []
    if request.method == "POST":
        values = request.form.to_dict()
        data, errors = parse_patient_form(request.form)
        if not errors:
            with transaction() as cur:
                cur.execute(
                    "UPDATE patients SET full_name=%s, date_of_birth=%s, age_years=%s, sex=%s, phone=%s, "
                    "email=%s, address=%s, next_of_kin_name=%s, next_of_kin_phone=%s WHERE id=%s",
                    (data["full_name"], data["date_of_birth"], data["age_years"], data["sex"],
                     data["phone"], data["email"], data["address"], data["next_of_kin_name"],
                     data["next_of_kin_phone"], patient_id))
            audit("update", "patient", patient_id)
            flash("Patient details updated.", "ok")
            return redirect(url_for("patients.detail", patient_id=patient_id))
    return render_template("patients/form.html", title=f"Edit {patient['full_name']}",
                           values=values, errors=errors, duplicate=None,
                           submit_label="Save changes")


@bp.route("/<int:patient_id>/delete", methods=["POST"])
@roles_required()
def delete_patient(patient_id):
    patient = get_patient(patient_id)
    confirmation = (request.form.get("confirmation_patient_no") or "").strip().upper()
    if confirmation != patient["patient_no"].upper():
        flash(f"Type {patient['patient_no']} exactly to permanently delete this patient.", "error")
        return redirect(url_for("patients.detail", patient_id=patient_id))
    try:
        with transaction() as cur:
            cur.execute("SELECT id FROM patients WHERE id = %s FOR UPDATE", (patient_id,))
            if cur.fetchone() is None:
                abort(404)
            record_ids = _delete_patient_history(cur, patient_id)
            _delete_patient_audit_records(cur, record_ids)
    except psycopg.IntegrityError:
        flash("The patient history could not be deleted because another protected record still refers to it.", "error")
        return redirect(url_for("patients.detail", patient_id=patient_id))

    flash(f"Patient record for {patient['full_name']} and all linked history deleted.", "ok")
    return redirect(url_for("patients.index"))


# ------------------------------------------------------------------ visits

@bp.route("/<int:patient_id>/visits/new", methods=["POST"])
@roles_required(*FRONT_DESK)
def start_visit(patient_id):
    get_patient(patient_id)
    open_visit = fetch_one("SELECT id FROM visits WHERE patient_id = %s AND status = 'open' "
                           "ORDER BY visit_datetime DESC LIMIT 1", (patient_id,))
    if open_visit:
        flash("This patient already has an open visit.", "error")
        visit_id = open_visit["id"]
    else:
        with transaction() as cur:
            cur.execute("INSERT INTO visits (patient_id, created_by) VALUES (%s, %s) RETURNING id",
                        (patient_id, g.user["id"]))
            visit_id = cur.fetchone()["id"]
        audit("create", "visit", visit_id, {"patient_id": patient_id})
        flash("Visit started. The patient can now see the clinical officer.", "ok")
    if can_see_clinical():
        workflow = request.form.get("workflow")
        section = workflow if workflow in ("triage", "consultation") else "all"
        anchor = f"#{section}" if section != "all" else ""
        return redirect(url_for("patients.visit", visit_id=visit_id, section=section) + anchor)
    return redirect(url_for("patients.detail", patient_id=patient_id))


@bp.route("/visits/<int:visit_id>", methods=["GET", "POST"])
@roles_required(*CLINICAL)
def visit(visit_id):
    v = fetch_one("SELECT * FROM visits WHERE id = %s", (visit_id,))
    if v is None:
        abort(404)
    patient = get_patient(v["patient_id"])
    section = request.args.get("section", request.form.get("section", "all"))
    if section not in VISIT_SECTIONS:
        abort(400)
    values, errors = dict(v), []

    if request.method == "POST":
        if v["status"] != "open":
            flash("This visit is closed and can no longer be changed.", "error")
            return redirect(url_for("patients.visit", visit_id=visit_id, section=section))
        values.update(request.form.to_dict())
        data, errors = parse_visit_form(request.form, section)
        action = (request.form.get("action") or "save").strip()
        workflow_status = v.get("workflow_status", "awaiting_consultation")
        closing = action == "complete_visit" or action == "close"
        if action in ("send_for_investigation", "complete_investigation", "complete_visit", "close") \
                and section not in ("all", "consultation"):
            errors.append("Visit workflow changes must be made from the consultation section.")
        if action == "send_for_investigation":
            if workflow_status != "awaiting_consultation":
                errors.append("Only visits awaiting consultation can be sent for investigation.")
            if not (data.get("consult_investigations") or v.get("consult_investigations")
                    or fetch_one("SELECT id FROM lab_requests WHERE visit_id = %s LIMIT 1", (visit_id,))):
                errors.append("Create a laboratory request before sending this visit for investigation.")
            workflow_status = "awaiting_investigation"
        elif action == "complete_investigation":
            if workflow_status != "awaiting_investigation":
                errors.append("Only visits awaiting investigation can be marked completed.")
            workflow_status = "investigation_completed"
        elif closing:
            if workflow_status == "awaiting_investigation":
                errors.append("Complete the investigation stage before completing this visit.")
            workflow_status = "visit_completed"
        elif action != "save":
            errors.append("Choose a valid visit action.")
        if closing and not (data.get("diagnosis") or v.get("diagnosis")):
            errors.append("Enter a diagnosis before closing the visit.")
        if not errors:
            if section == "triage":
                columns = [k for k, *_ in TRIAGE_VITALS]
                if "bp_diastolic" in data:
                    columns.append("bp_diastolic")
                columns.append("triage_category")
            elif section == "consultation":
                columns = [k for k, *_ in VITALS] + list(VISIT_TEXT) + ["triage_category"]
            else:
                columns = [k for k, *_ in VITALS] + list(VISIT_TEXT) + ["triage_category"]
            sets = ", ".join(f"{c} = %s" for c in columns)
            clinician = g.user["id"] if g.user["role"] == "clinical_officer" else None
            with transaction() as cur:
                cur.execute("SELECT status, workflow_status FROM visits WHERE id = %s FOR UPDATE", (visit_id,))
                locked = cur.fetchone()
                if locked is None or locked["status"] != "open":
                    flash("This visit was closed by another staff member. Your changes were not saved.", "error")
                    return redirect(url_for("patients.visit", visit_id=visit_id, section=section))
                if locked["workflow_status"] != v.get("workflow_status", "awaiting_consultation"):
                    flash("This visit stage changed while you were editing. Reload and review the latest state.", "error")
                    return redirect(url_for("patients.visit", visit_id=visit_id, section=section))
                if action == "complete_investigation":
                    cur.execute("SELECT COUNT(*) AS pending FROM lab_requests "
                                "WHERE visit_id = %s AND status <> 'released'", (visit_id,))
                    if cur.fetchone()["pending"]:
                        flash("Release every laboratory request before completing investigations.", "error")
                        return redirect(url_for("patients.visit", visit_id=visit_id, section=section))
                cur.execute(
                    f"UPDATE visits SET {sets}, clinician_id = COALESCE(clinician_id, %s), "
                    "status = %s, workflow_status = %s WHERE id = %s AND status = 'open'",
                    [data[c] for c in columns] + [clinician, "closed" if closing else "open",
                                                   workflow_status, visit_id])
            audit("complete" if closing else "update", "visit", visit_id,
                  {"workflow_status": workflow_status})
            flash("Visit completed." if closing else "Visit notes saved.", "ok")
            if closing:
                return redirect(url_for("patients.detail", patient_id=patient["id"]))
            return redirect(url_for("patients.visit", visit_id=visit_id, section=section))
    else:
        audit("view", "visit", visit_id)

    if section == "triage":
        return render_template("patients/triage_visit.html", visit=v, patient=patient,
                               values=values, errors=errors, vitals=TRIAGE_VITALS)
    prescriptions = fetch_all(
        "SELECT rx.id, rx.quantity, rx.dosage_instructions, rx.status, med.name, med.strength, med.form "
        "FROM prescriptions rx JOIN medicines med ON med.id = rx.medicine_id "
        "WHERE rx.visit_id = %s ORDER BY rx.id", (visit_id,))
    medicines = fetch_all(
        "SELECT med.id, med.name, med.strength, med.form, "
        "COALESCE(SUM(CASE WHEN b.expiry_date >= CURRENT_DATE THEN m.quantity_change END), 0) AS in_stock "
        "FROM medicines med LEFT JOIN medicine_batches b ON b.medicine_id = med.id "
        "LEFT JOIN stock_movements m ON m.batch_id = b.id WHERE med.is_active = 1 "
        "GROUP BY med.id, med.name, med.strength, med.form ORDER BY med.name")
    lab_tests = fetch_all(
        "SELECT id, name, price, sample_type FROM lab_tests "
        "WHERE is_active = 1 ORDER BY name"
    )
    lab_requests = fetch_all(
        "SELECT id, request_no, status, created_at FROM lab_requests "
        "WHERE visit_id = %s ORDER BY created_at DESC, id DESC",
        (visit_id,),
    )
    return render_template("patients/visit.html", visit=v, patient=patient, values=values,
                           errors=errors, vitals=VITALS, prescriptions=prescriptions,
                           medicines=medicines, lab_tests=lab_tests, lab_requests=lab_requests,
                           section=section)


@bp.route("/visits/<int:visit_id>/adjust", methods=["POST"])
@roles_required(*CLINICAL)
def reopen_for_adjustment(visit_id):
    reason = (request.form.get("reason") or "").strip()
    visit = fetch_one("SELECT id, status FROM visits WHERE id = %s", (visit_id,))
    if visit is None:
        abort(404)
    if len(reason) < 10 or len(reason) > 500:
        flash("Give an adjustment reason between 10 and 500 characters.", "error")
        return redirect(url_for("patients.visit", visit_id=visit_id))
    with transaction() as cur:
        cur.execute("SELECT id, status FROM visits WHERE id = %s FOR UPDATE", (visit_id,))
        locked = cur.fetchone()
        if locked is None:
            abort(404)
        if locked["status"] != "closed":
            flash("Only a completed visit can be reopened for adjustment.", "error")
            return redirect(url_for("patients.visit", visit_id=visit_id))
        cur.execute("UPDATE visits SET status = 'open', adjustment_reason = %s WHERE id = %s",
                    (reason, visit_id))
    audit("reopen_for_adjustment", "visit", visit_id, {"reason": reason})
    flash("Visit reopened. Changes are recorded in the audit log.", "ok")
    return redirect(url_for("patients.visit", visit_id=visit_id))


@bp.route("/visits/<int:visit_id>/prescriptions", methods=["POST"])
@roles_required(*CLINICAL)
def add_prescription(visit_id):
    v = fetch_one("SELECT id, status FROM visits WHERE id = %s", (visit_id,))
    if v is None:
        abort(404)
    back = redirect(url_for("patients.visit", visit_id=visit_id) + "#prescriptions")
    if v["status"] != "open":
        flash("This visit is closed. Medicines cannot be added.", "error")
        return back
    try:
        medicine_id = int(request.form.get("medicine_id", ""))
        quantity = int((request.form.get("quantity") or "").strip())
    except ValueError:
        flash("Choose a medicine and enter the quantity.", "error")
        return back
    med = fetch_one("SELECT id FROM medicines WHERE id = %s AND is_active = 1", (medicine_id,))
    if med is None or not 1 <= quantity <= 1000:
        flash("Choose a medicine and enter a quantity from 1 to 1000.", "error")
        return back
    dosage = (request.form.get("dosage_instructions") or "").strip()[:255] or None
    with transaction() as cur:
        cur.execute("INSERT INTO prescriptions (visit_id, medicine_id, quantity, dosage_instructions, "
                    "prescribed_by) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (visit_id, medicine_id, quantity, dosage, g.user["id"]))
        rx_id = cur.fetchone()["id"]
    audit("prescribe", "prescription", rx_id, {"visit_id": visit_id})
    flash("Medicine added. It now appears in the pharmacy queue.", "ok")
    return back


@bp.route("/prescriptions/<int:rx_id>/cancel", methods=["POST"])
@roles_required(*CLINICAL)
def cancel_prescription(rx_id):
    rx = fetch_one("SELECT id, visit_id, status FROM prescriptions WHERE id = %s", (rx_id,))
    if rx is None:
        abort(404)
    if rx["status"] == "pending":
        with transaction() as cur:
            cur.execute("UPDATE prescriptions SET status = 'cancelled' WHERE id = %s AND status = 'pending'", (rx_id,))
        audit("cancel", "prescription", rx_id)
        flash("Medicine removed from the prescription.", "ok")
    else:
        flash("Only medicines still waiting at the pharmacy can be removed.", "error")
    return redirect(url_for("patients.visit", visit_id=rx["visit_id"]) + "#prescriptions")
