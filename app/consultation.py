from flask import Blueprint, render_template, request

from .auth import roles_required
from .db import fetch_all

bp = Blueprint("consultation", __name__, url_prefix="/consultation")

VISIT_STATES = {
    "awaiting_consultation": "Awaiting consultation",
    "awaiting_investigation": "Awaiting investigation",
    "investigation_completed": "Investigation completed",
    "visit_completed": "Visit completed",
}


@bp.route("/")
@roles_required("clinical_officer")
def index():
    q = (request.args.get("q") or "").strip()
    selected_status = (request.args.get("status") or "").strip()
    if selected_status not in VISIT_STATES:
        selected_status = ""
    counts = {row["workflow_status"]: row["total"] for row in fetch_all(
        "SELECT workflow_status, COUNT(*) AS total FROM visits "
        "WHERE workflow_status <> 'visit_completed' OR status = 'closed' "
        "GROUP BY workflow_status")}
    counts = {key: counts.get(key, 0) for key in VISIT_STATES}
    filters, params = [], []
    if selected_status:
        filters.append("v.workflow_status = %s")
        params.append(selected_status)
        if selected_status == "visit_completed":
            filters.append("v.status = 'closed'")
    elif not q:
        filters.append("(v.workflow_status <> 'visit_completed' OR v.status = 'open')")
    if q:
        like = f"%{q}%"
        filters.append("(p.patient_no LIKE %s OR p.full_name LIKE %s)")
        params.extend((like, like))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    visits = fetch_all(
        "SELECT v.id, v.visit_datetime, v.status, v.workflow_status, v.adjustment_reason, "
        "v.triage_category, p.patient_no, p.full_name FROM visits v "
        "JOIN patients p ON p.id = v.patient_id" + where
        + " ORDER BY CASE v.workflow_status "
        "WHEN 'awaiting_consultation' THEN 1 "
        "WHEN 'awaiting_investigation' THEN 2 "
        "WHEN 'investigation_completed' THEN 3 "
        "WHEN 'visit_completed' THEN 4 ELSE 5 END, "
        "v.visit_datetime ASC LIMIT 100", params)
    patients = []
    if q:
        like = f"%{q}%"
        patients = fetch_all(
            "SELECT id, patient_no, full_name FROM patients "
            "WHERE patient_no LIKE %s OR full_name LIKE %s "
            "ORDER BY full_name LIMIT 50", (like, like))
    return render_template("consultation/index.html", patients=patients, visits=visits,
                           q=q, counts=counts, states=VISIT_STATES,
                           selected_status=selected_status)
