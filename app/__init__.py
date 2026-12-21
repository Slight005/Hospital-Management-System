import click
from hashlib import sha256
from pathlib import Path
from flask import Flask, g, render_template, request, url_for
from flask_wtf.csrf import CSRFError, CSRFProtect
import psycopg
from werkzeug.security import generate_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix

from .auth import ROLES, login_required
from .config import Config
from .db import close_db

csrf = CSRFProtect()

# (label, endpoint, roles that see it in the menu; admin sees everything)
MODULES = [
    ("Patients", "patients.index", {"receptionist", "clinical_officer"}),
    ("Triage", "triage.index", {"clinical_officer"}),
    ("Consultation", "consultation.index", {"clinical_officer"}),
    ("Pharmacy", "pharmacy.index", {"pharmacist"}),
    ("Laboratory", "lab.index", {"lab_technician", "clinical_officer"}),
    ("Billing", "billing.index", {"cashier", "receptionist"}),
    ("Finance", "finance.index", set()),
    ("Staff & audit", "admin.staff", set()),
]


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    app.jinja_env.globals["style_version"] = sha256(
        Path(app.static_folder, "style.css").read_bytes()
    ).hexdigest()[:12]
    if not app.config.get("SECRET_KEY"):
        raise RuntimeError("SECRET_KEY must be configured before starting the application")
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    csrf.init_app(app)
    app.teardown_appcontext(close_db)

    if not app.config["DATABASE_URL"]:
        raise RuntimeError("DATABASE_URL must be configured")
    with psycopg.connect(app.config["DATABASE_URL"]) as connection:
        connection.execute("SELECT 1")

    app.logger.info(
        "Session cookie config: name=%s secure=%s samesite=%s",
        app.config["SESSION_COOKIE_NAME"],
        app.config["SESSION_COOKIE_SECURE"],
        app.config["SESSION_COOKIE_SAMESITE"],
    )

    @app.before_request
    def warn_if_secure_cookie_over_http():
        # A Secure cookie is dropped by the browser on http://. If Flask sees
        # plain HTTP here, either the user is on http:// or the proxy is not
        # forwarding X-Forwarded-Proto.
        if (
            app.config["SESSION_COOKIE_SECURE"]
            and not request.is_secure
            and request.path.startswith("/login")
        ):
            app.logger.warning(
                "Secure session cookie is enabled but request to %s is not HTTPS "
                "(X-Forwarded-Proto=%r). Browser will drop the session cookie.",
                request.path,
                request.headers.get("X-Forwarded-Proto"),
            )

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        app.logger.warning(
            "CSRF failure on %s %s: %s | session cookie sent: %s | is_secure: %s "
            "| host: %s | X-Forwarded-Proto: %r",
            request.method,
            request.path,
            error.description,
            app.config["SESSION_COOKIE_NAME"] in request.cookies,
            request.is_secure,
            request.host,
            request.headers.get("X-Forwarded-Proto"),
        )
        return (
            "<h1>Session could not be verified</h1>"
            "<p>Your session may have expired, or cookies are blocked. "
            "Please make sure you are on the https:// address, "
            '<a href="/login">reload the login page</a> and try again.</p>',
            400,
        )

    @app.after_request
    def prevent_dynamic_response_caching(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    from . import admin, auth, billing, consultation, finance, lab, patients, pharmacy, triage
    for module in (auth, patients, triage, consultation, pharmacy, lab, billing, finance, admin):
        app.register_blueprint(module.bp)

    @app.context_processor
    def inject_nav():
        role = g.user["role"] if g.get("user") else None
        items = [(label, url_for(endpoint)) for label, endpoint, roles in MODULES
                 if role == "admin" or role in roles]
        return {"nav_items": items, "clinic_name": app.config["CLINIC_NAME"]}

    @app.route("/")
    @login_required
    def dashboard():
        return render_template("dashboard.html")

    @app.cli.command("create-user")
    @click.argument("username")
    @click.argument("full_name")
    @click.argument("role", type=click.Choice(ROLES))
    @click.password_option()
    def create_user(username, full_name, role, password):
        """Create a staff account:  flask --app run create-user jane "Jane Wanjiru" admin"""
        try:
            with psycopg.connect(app.config["DATABASE_URL"]) as connection:
                connection.execute(
                    "INSERT INTO users (full_name, username, password_hash, role) "
                    "VALUES (%s, %s, %s, %s)",
                    (full_name, username, generate_password_hash(password), role),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise click.ClickException("That username already exists.") from exc
        click.echo(f"Created {role} account '{username}'.")

    return app
