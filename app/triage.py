from flask import Blueprint, render_template, request

from .auth import roles_required
from .db import fetch_all

bp = Blueprint("triage", __name__, url_prefix="/triage")


@bp.route("/")
@roles_required("clinical_officer")
def index():
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        patients = fetch_all(
            "SELECT id, patient_no, full_name FROM patients "
            "WHERE patient_no LIKE %s OR full_name LIKE %s "
            "ORDER BY full_name LIMIT 50", (like, like))
    else:
        patients = fetch_all(
            "SELECT id, patient_no, full_name FROM patients "
            "ORDER BY created_at DESC LIMIT 20")
    return render_template("triage/index.html", patients=patients, q=q)
