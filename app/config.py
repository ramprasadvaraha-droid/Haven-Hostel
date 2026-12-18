import os
from pathlib import Path

from dotenv import load_dotenv

from app.setup import ensure_environment_file

ROOT_DIR = Path(__file__).resolve().parent.parent
VERCEL_DEPLOYMENT = os.environ.get("VERCEL", "").lower() == "1"


def _load_environment_files(root_dir: Path, vercel_deployment: bool) -> None:
    environment_files = (
        (".env.production.local", ".env.local", ".env")
        if vercel_deployment
        else (".env.local", ".env")
    )
    for environment_file in environment_files:
        load_dotenv(root_dir / environment_file, override=False)


_load_environment_files(ROOT_DIR, VERCEL_DEPLOYMENT)

DEFAULT_DATA_DIR = Path("/tmp/hostel-data") if VERCEL_DEPLOYMENT else ROOT_DIR / "data"
DATA_DIR = Path(os.environ.get("HOSTEL_DATA_DIR", DEFAULT_DATA_DIR)).resolve()
DATABASE_PATH = DATA_DIR / "hostel.sqlite3"
DOCUMENTS_DIR = DATA_DIR / "documents"
BACKUPS_DIR = DATA_DIR / "backups"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
BLOB_READ_WRITE_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN", "").strip()
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()
COOKIE_NAME = "hostel_session"
PLATFORM_COOKIE_NAME = "hostel_platform_session"
COOKIE_SECURE = os.environ.get("HOSTEL_COOKIE_SECURE", "true" if VERCEL_DEPLOYMENT else "false").lower() == "true"
SESSION_HOURS = 12
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_BACKUPS = 14
WHATSAPP_VERIFY_TOKEN = os.environ.get("WHATSAPP_VERIFY_TOKEN", "").strip()
WHATSAPP_ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "1505392035989739").strip()
WHATSAPP_BROADCAST_TEMPLATE = os.environ.get("WHATSAPP_BROADCAST_TEMPLATE", "campuskavach_announcement_v3").strip()
WHATSAPP_BROADCAST_LANGUAGE = os.environ.get("WHATSAPP_BROADCAST_LANGUAGE", "en").strip()
WHATSAPP_PAYMENT_REMINDER_TEMPLATE = os.environ.get("WHATSAPP_PAYMENT_REMINDER_TEMPLATE", "campuskavach_fee_reminder_v2").strip()
WHATSAPP_PAYMENT_REMINDER_LANGUAGE = os.environ.get("WHATSAPP_PAYMENT_REMINDER_LANGUAGE", "en_US").strip()
WHATSAPP_REGISTRATION_TEMPLATE = os.environ.get("WHATSAPP_REGISTRATION_TEMPLATE", "").strip()
WHATSAPP_REGISTRATION_LANGUAGE = os.environ.get("WHATSAPP_REGISTRATION_LANGUAGE", "en_US").strip()
WHATSAPP_MONTHLY_REPORT_TEMPLATE = os.environ.get("WHATSAPP_MONTHLY_REPORT_TEMPLATE", "").strip()
WHATSAPP_MONTHLY_REPORT_LANGUAGE = os.environ.get("WHATSAPP_MONTHLY_REPORT_LANGUAGE", "en").strip()
WHATSAPP_APP_SECRET = os.environ.get("WHATSAPP_APP_SECRET", "").strip()
WHATSAPP_BUSINESS_NUMBER = os.environ.get("WHATSAPP_BUSINESS_NUMBER", "919963038969").strip().lstrip("+")
WHATSAPP_API_VERSION = os.environ.get("WHATSAPP_API_VERSION", "v25.0").strip()
HOSTEL_SMTP_HOST = os.environ.get("HOSTEL_SMTP_HOST", os.environ.get("SMTP_HOST", "")).strip()
try:
    HOSTEL_SMTP_PORT = int(
        os.environ.get("HOSTEL_SMTP_PORT", os.environ.get("SMTP_PORT", "587"))
    )
except (TypeError, ValueError):
    HOSTEL_SMTP_PORT = 587
HOSTEL_SMTP_USERNAME = os.environ.get(
    "HOSTEL_SMTP_USERNAME",
    os.environ.get("SMTP_USERNAME", ""),
).strip()
HOSTEL_SMTP_PASSWORD = os.environ.get(
    "HOSTEL_SMTP_PASSWORD",
    os.environ.get("SMTP_PASSWORD", ""),
)
HOSTEL_SMTP_OAUTH_CLIENT_ID = os.environ.get("HOSTEL_SMTP_OAUTH_CLIENT_ID", "").strip()
HOSTEL_SMTP_OAUTH_CLIENT_SECRET = os.environ.get("HOSTEL_SMTP_OAUTH_CLIENT_SECRET", "").strip()
HOSTEL_SMTP_OAUTH_REFRESH_TOKEN = os.environ.get("HOSTEL_SMTP_OAUTH_REFRESH_TOKEN", "").strip()
HOSTEL_SMTP_FROM = os.environ.get(
    "HOSTEL_SMTP_FROM",
    os.environ.get("SMTP_FROM", ""),
).strip()
HOSTEL_SMTP_USE_SSL = os.environ.get(
    "HOSTEL_SMTP_USE_SSL",
    os.environ.get("SMTP_USE_SSL", "false"),
).lower() == "true"


def smtp_configuration_error() -> str | None:
    if not HOSTEL_SMTP_HOST:
        return "HOSTEL_SMTP_HOST is missing."
    if not HOSTEL_SMTP_FROM:
        return "HOSTEL_SMTP_FROM is missing."
    if not 1 <= HOSTEL_SMTP_PORT <= 65535:
        return "HOSTEL_SMTP_PORT must be between 1 and 65535."

    oauth_values = (
        HOSTEL_SMTP_OAUTH_CLIENT_ID,
        HOSTEL_SMTP_OAUTH_CLIENT_SECRET,
        HOSTEL_SMTP_OAUTH_REFRESH_TOKEN,
    )
    placeholder_values = (
        "nee_gmail@gmail.com",
        "nee_app_password",
        "your-email@example.com",
        "your-smtp-host",
    )
    if (
        HOSTEL_SMTP_HOST.casefold() in placeholder_values
        or HOSTEL_SMTP_USERNAME.casefold() in placeholder_values
        or (
            HOSTEL_SMTP_USERNAME
            and not any(oauth_values)
            and HOSTEL_SMTP_PASSWORD.casefold() in placeholder_values
        )
        or HOSTEL_SMTP_FROM.casefold() in placeholder_values
    ):
        return "SMTP contains placeholder values. Configure real credentials in the production environment."

    if any(oauth_values) and not all(oauth_values):
        return "All HOSTEL_SMTP_OAUTH_CLIENT_ID, HOSTEL_SMTP_OAUTH_CLIENT_SECRET, and HOSTEL_SMTP_OAUTH_REFRESH_TOKEN values are required."
    if HOSTEL_SMTP_USERNAME and not any(oauth_values) and not HOSTEL_SMTP_PASSWORD:
        return "HOSTEL_SMTP_PASSWORD is missing or SMTP OAuth is incomplete."
    return None


def encryption_key() -> bytes:
    key = os.environ.get("HOSTEL_ENCRYPTION_KEY", "").strip()
    if not key:
        ensure_environment_file()
        key = os.environ.get("HOSTEL_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("HOSTEL_ENCRYPTION_KEY is missing. Run `python -m app.setup` first.")
    try:
        from cryptography.fernet import Fernet

        Fernet(key)
    except ValueError as error:
        raise RuntimeError(
            "HOSTEL_ENCRYPTION_KEY must be a valid 32-byte Fernet key. Run `python -m app.setup` to generate one."
        ) from error
    return key.encode("ascii")