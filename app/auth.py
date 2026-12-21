import json
from functools import wraps

from flask import (Blueprint, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash

from .db import execute, fetch_one

bp = Blueprint("auth", __name__)

ROLES = ("admin", "receptionist", "clinical_officer", "pharmacist",
         "lab_technician", "cashier")


def audit(action, entity=None, entity_id=None, details=None, cur=None):
    """Record who did what. Call this after any important change."""
    sql = (
        "INSERT INTO audit_log (user_id, action, entity, entity_id, details, ip_address) "
        "VALUES (%s, %s, %s, %s, %s::jsonb, %s)"
    )
    params = (
        session.get("user_id"),
        action,
        entity,
        entity_id,
        json.dumps(details, sort_keys=True) if details else None,
        request.remote_addr,
    )
    if cur is not None:
        cur.execute(sql, params)
    else:
        execute(sql, params)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def roles_required(*allowed):
    """Allow only the listed roles. Admin can always get in."""
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if g.user["role"] != "admin" and g.user["role"] not in allowed:
                flash("You do not have access to that page.", "error")
                return redirect(url_for("dashboard"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


@bp.before_app_request
def load_user():
    user_id = session.get("user_id")
    g.user = None
    if user_id is not None:
        g.user = fetch_one(
            "SELECT id, full_name, username, role FROM users "
            "WHERE id = %s AND is_active = 1 AND is_deleted = FALSE",
            (user_id,),
        )
        if g.user is None:
            session.clear()


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = fetch_one(
            "SELECT id, password_hash, is_active FROM users WHERE username = %s",
            (username,),
        )
        if user and user["is_active"] and check_password_hash(user["password_hash"], password):
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            audit("login")
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
        flash("Wrong username or password.", "error")
    return render_template("login.html")


@bp.route("/logout", methods=["POST"])
def logout():
    if g.user:
        audit("logout")
    session.clear()
    return redirect(url_for("auth.login"))
