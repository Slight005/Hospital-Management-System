import os
from datetime import timedelta
from dotenv import load_dotenv

load_dotenv()


def _env_bool(name, default):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


_IS_PRODUCTION = (
    os.environ.get("APP_ENV") == "production"
    or os.environ.get("FLASK_ENV") == "production"
)


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY")
    DATABASE_URL = os.environ.get("DATABASE_URL", "")
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024 + 256 * 1024

    # Sessions: log staff out after 30 minutes without activity
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=30)
    SESSION_COOKIE_NAME = "hc_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Set SESSION_COOKIE_SECURE=true/false in .env to override.
    # Defaults to true in production (site must be served over HTTPS).
    SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", _IS_PRODUCTION)
    SESSION_COOKIE_DOMAIN = None
    PREFERRED_URL_SCHEME = "https" if SESSION_COOKIE_SECURE else "http"

    # CSRF token lives as long as the session (the session expiry governs it)
    WTF_CSRF_TIME_LIMIT = None

    CLINIC_NAME = "SLIGHT MEDICAL CENTRE"