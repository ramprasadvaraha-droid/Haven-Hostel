import asyncio
import json
import hashlib
import hmac
import html
import ipaddress
import logging
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import uuid
import urllib.request
from calendar import monthrange
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from email.utils import parseaddr
from io import BytesIO
from typing import Any, Literal, TypedDict
from zoneinfo import ZoneInfo

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, field_validator
from urllib.parse import quote, urlencode, urlparse

from app import config, database
from app.accounting import add_one_month, next_future_due_date
from app.backup import create_backup
from app.monthly_reports import MONTHS, REPORT_MIME_TYPE, build_annual_workbook
from app.security import (
    decrypt_csrf_token,
    decrypt_text,
    encrypt_bytes,
    encrypt_csrf_token,
    encrypt_text,
    hash_address,
    hash_password,
    hash_session_token,
    new_token,
    password_hasher,
    password_policy_error,
    verify_password,
)
from app.storage import (
    document_storage_ready,
    read_document,
    remove_encrypted_document,
    save_encrypted_document,
)
from app.retention import purge_expired_records


IMAGE_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
MAX_HOSTEL_PHOTOS = 10
MAX_HOSTEL_PHOTO_TOTAL_BYTES = 100 * 1024 * 1024
FAMILY_RELATIONSHIPS = frozenset({"Parent", "Spouse", "Sibling", "Guardian", "Relative", "Friend", "Other"})
DOCUMENT_EXTENSIONS = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
REGISTRATION_TERMS_VERSION = "hostel-rules-v1"
DEFAULT_REGISTRATION_TERMS = """JUST FEEL LIKE HOME

1. Please submit your photo ID and address proof when joining the PG.
2. Management is not responsible for residents' personal belongings. Keep valuables such as mobile phones, cash, gold, and laptops safely secured.
3. Give management at least 15 days' notice before leaving the hostel; otherwise, the advance will not be refunded.
4. Rent is due on or before the 5th of each calendar month. Late payment may attract a penalty based on the number of calendar days late.
5. All visitors must enter their name, address, and mobile number in the register. Visitors are not allowed after 12:00 a.m. Residents working night shifts must inform management in advance.
6. Token advance rent is non-refundable once paid.
7. Inform management in advance about guest arrivals. Guest accommodation costs INR 500 per day, with or without food.
8. Use dustbins and keep your surroundings neat and clean.
9. Liquor consumption and smoking are strictly prohibited inside rooms and the PG.
10. Iron boxes are not allowed inside the PG. Submit your iron box to management before joining and collect it when vacating.
11. Please avoid wasting electricity, food, and water.
12. Maintain silence in and around the PG, as families live nearby.
13. Management may inspect rooms through wardens or supervisors at any time.
14. If misconduct is observed, management may ask you to vacate the PG within five days.
15. A maintenance charge of INR 1,000 will be collected when vacating the PG.
16. CCTV cameras are used to monitor the PG premises.
17. Close the main gates and doors properly, especially when returning during night shifts.
18. Do not mistreat other residents. Management may take appropriate action if this rule is violated.
19. Return your room keys to the key board when leaving. Charges may apply for lost keys."""
RESIDENT_PAGE_SIZE = 50
RESIDENT_PAGE_MAX = 100
PUBLIC_BOOKING_RATE_WINDOW = timedelta(minutes=15)
PUBLIC_BOOKING_IP_RATE_LIMIT = 10
PUBLIC_BOOKING_PHONE_RATE_LIMIT = 3
PUBLIC_BOOKING_MAX_ACTIVE_PER_IP = 5
PUBLIC_BOOKING_MAX_ACTIVE_PER_PHONE = 1
PUBLIC_VACANCY_RATE_WINDOW = timedelta(minutes=1)
PUBLIC_VACANCY_RATE_LIMIT = 60
PUBLIC_GUEST_DIRECTORY_RATE_LIMIT = 30
PUBLIC_REGISTRATION_VIEW_RATE_WINDOW = timedelta(minutes=1)
PUBLIC_REGISTRATION_VIEW_RATE_LIMIT = 60
PUBLIC_REGISTRATION_SUBMIT_RATE_WINDOW = timedelta(minutes=15)
PUBLIC_REGISTRATION_SUBMIT_RATE_LIMIT = 10
MAX_WHATSAPP_WEBHOOK_BYTES = 1024 * 1024
MAX_IMAGE_PIXELS = 12_000_000
SUBSCRIPTION_TRIAL_DAYS = 15
SUBSCRIPTION_MONTHLY_PRICE_PAISE = 50_000


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class ResidentOtpRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email_address(cls, email: str) -> str:
        return _normalize_owner_email(email)


class ResidentOtpVerifyRequest(BaseModel):
    challenge_id: str = Field(min_length=36, max_length=36, pattern=r"^[0-9a-fA-F-]{36}$")
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")


class ResidentContext(TypedDict):
    id: str
    owner_id: str
    hostel_id: str
    hostel_name: str
    name: str
    has_password: bool
    authentication_method: Literal["email_code", "password"]


class ResidentPasswordLoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=200)

    @field_validator("email")
    @classmethod
    def validate_email_address(cls, email: str) -> str:
        return _normalize_owner_email(email)


class ResidentPasswordSetRequest(BaseModel):
    current_password: str = Field(default="", max_length=200)
    password: str = Field(min_length=8, max_length=200)


class ResidentComplaintRequest(BaseModel):
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=5, max_length=2000)


class ResidentVacateRequest(BaseModel):
    planned_checkout_date: date
    reason: str = Field(default="", max_length=500)


class ResidentServicePostRequest(BaseModel):
    hostel_id: str = Field(min_length=1, max_length=64)
    kind: Literal["menu", "announcement"]
    title: str = Field(min_length=2, max_length=120)
    body: str = Field(min_length=1, max_length=4000)
    service_date: date | None = None

    @field_validator("service_date")
    @classmethod
    def menu_requires_date(cls, service_date: date | None, info) -> date | None:
        if info.data.get("kind") == "menu" and service_date is None:
            raise ValueError("Choose a date for the food menu.")
        return service_date


class ResidentComplaintStatusRequest(BaseModel):
    status: Literal["open", "in_progress", "resolved"]
    owner_note: str = Field(default="", max_length=1000)


class ResidentVacateStatusRequest(BaseModel):
    status: Literal["approved", "rejected"]
    owner_response: str = Field(default="", max_length=1000)


class StrongPasswordRequest(BaseModel):
    password: str = Field(min_length=8, max_length=200)

    @field_validator("password")
    @classmethod
    def password_meets_policy(cls, password: str) -> str:
        error = password_policy_error(password)
        if error:
            raise ValueError(error)
        return password


class InitialAdminRequest(StrongPasswordRequest):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")


class StaffRequest(StrongPasswordRequest):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")
    role: Literal["admin", "warden"]


class PlatformLoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=1, max_length=200)


class PlatformPasswordChangeRequest(StrongPasswordRequest):
    current_password: str = Field(min_length=1, max_length=200)


class PlatformPasswordResetRequest(BaseModel):
    username: str = Field(min_length=3, max_length=254)


class PlatformPasswordResetConfirmRequest(StrongPasswordRequest):
    username: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=8, max_length=8, pattern=r"^[0-9]{8}$")


def _normalize_owner_email(email: str) -> str:
    normalized = email.strip()
    if not re.fullmatch(
        r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
        r"(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+",
        normalized,
        flags=re.IGNORECASE,
    ):
        raise ValueError("Enter a valid email address.")
    return normalized.casefold()


def _normalize_optional_email(email: str) -> str:
    email = email.strip()
    if not email:
        return ""
    try:
        return _normalize_owner_email(email)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def document_download_filename(kind: str, media_type: str) -> str:
    label = "person-photo" if kind == "person_photo" else "aadhaar-document"
    extension = DOCUMENT_EXTENSIONS.get(media_type, "bin")
    return f"{label}.{extension}"


class OwnerEmailVerificationRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email_address(cls, email: str) -> str:
        return _normalize_owner_email(email)


class OwnerEmailVerificationCodeRequest(BaseModel):
    code: str = Field(min_length=8, max_length=8, pattern=r"^[0-9]{8}$")


class OwnerSignupRequest(StrongPasswordRequest):
    owner_name: str = Field(min_length=2, max_length=100)
    hostel_name: str = Field(min_length=2, max_length=100)
    hostel_address: str = Field(min_length=5, max_length=300)
    location: str | None = Field(default=None, max_length=160)
    mobile: str = Field(min_length=10, max_length=20, pattern=r"^\+?[0-9\s().-]{10,20}$")
    email: str = Field(min_length=5, max_length=254)
    referral_code: str | None = Field(default=None, max_length=40)

    @field_validator("owner_name", "hostel_name")
    @classmethod
    def clean_required_names(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("This field cannot be blank.")
        return normalized

    @field_validator("hostel_address")
    @classmethod
    def clean_hostel_address(cls, hostel_address: str) -> str:
        normalized = hostel_address.strip()
        if not normalized:
            raise ValueError("Enter the hostel address.")
        return normalized

    @field_validator("location")
    @classmethod
    def clean_location(cls, location: str | None) -> str | None:
        return location.strip() or None if location else None

    @field_validator("email")
    @classmethod
    def clean_signup_email(cls, email: str) -> str:
        return _normalize_owner_email(email)

    @field_validator("referral_code")
    @classmethod
    def clean_referral_code(cls, referral_code: str | None) -> str | None:
        normalized = referral_code.strip() if referral_code else ""
        return normalized.upper() or None


class OwnerSignupConfirmRequest(OwnerEmailVerificationRequest):
    code: str = Field(min_length=8, max_length=8, pattern=r"^[0-9]{8}$")


class OwnerPasswordResetCodeRequest(BaseModel):
    username: str = Field(min_length=3, max_length=254)


class OwnerPasswordResetConfirmRequest(StrongPasswordRequest):
    username: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=8, max_length=8, pattern=r"^[0-9]{8}$")


class PlatformClientRequest(StrongPasswordRequest):
    client_name: str = Field(min_length=2, max_length=100)
    owner_username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")
    owner_email: str = Field(min_length=5, max_length=254)
    hostel_name: str = Field(min_length=2, max_length=100)
    hostel_address: str = Field(min_length=5, max_length=300)
    location: str | None = Field(default=None, max_length=160)
    owner_mobile: str = Field(min_length=10, max_length=20, pattern=r"^\+?[0-9\s().-]{10,20}$")

    @field_validator("client_name")
    @classmethod
    def clean_client_name(cls, client_name: str) -> str:
        normalized = client_name.strip()
        if not normalized:
            raise ValueError("Enter the client name.")
        return normalized

    @field_validator("owner_email")
    @classmethod
    def clean_owner_email(cls, owner_email: str) -> str:
        return _normalize_owner_email(owner_email)

    @field_validator("hostel_address")
    @classmethod
    def address_is_not_blank(cls, address: str) -> str:
        if not address.strip():
            raise ValueError("Enter the hostel address.")
        return address.strip()

    @field_validator("location")
    @classmethod
    def clean_optional_location(cls, location: str | None) -> str | None:
        return location.strip() or None if location else None


class MarketingReferralCodeRequest(BaseModel):
    influencer_name: str = Field(min_length=2, max_length=100)
    code: str | None = Field(default=None, max_length=40)

    @field_validator("influencer_name")
    @classmethod
    def clean_influencer_name(cls, influencer_name: str) -> str:
        normalized = influencer_name.strip()
        if not normalized:
            raise ValueError("Enter the influencer name or handle.")
        return normalized

    @field_validator("code")
    @classmethod
    def clean_marketing_code(cls, code: str | None) -> str | None:
        normalized = code.strip().upper() if code else ""
        if normalized and not re.fullmatch(r"[A-Z0-9_-]{4,40}", normalized):
            raise ValueError("Use 4–40 letters, numbers, hyphens, or underscores.")
        return normalized or None


class PlatformHostelRequest(BaseModel):
    owner_id: str
    name: str = Field(min_length=2, max_length=100)


class OwnerHostelRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)

    @field_validator("name")
    @classmethod
    def clean_name(cls, name: str) -> str:
        normalized = name.strip()
        if len(normalized) < 2:
            raise ValueError("Enter a hostel name.")
        return normalized


class PlatformHostelSetupRequest(BaseModel):
    ac_type: Literal["ac", "mixed"]
    floor_types: list[Literal["basement", "ground", "penthouse"]] = Field(default_factory=list, max_length=3)
    upper_floor_count: int = Field(ge=0, le=99)

    @field_validator("floor_types")
    @classmethod
    def floor_types_are_unique(cls, floor_types: list[str]) -> list[str]:
        if len(floor_types) != len(set(floor_types)):
            raise ValueError("Choose each floor type only once.")
        return floor_types


class PlatformSubscriptionRequest(BaseModel):
    owner_id: str
    billing_period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    amount: Decimal = Field(gt=0, le=1000000)
    due_date: date


class HostelRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)


class FloorRequest(BaseModel):
    floor_number: int = Field(ge=1, le=99)
    floor_type: Literal["basement", "ground", "standard", "penthouse"] = "standard"


class FloorBatchRequest(BaseModel):
    floor_count: int = Field(ge=1, le=99)
    floor_type: Literal["basement", "ground", "standard", "penthouse"] = "standard"


class RoomRequest(BaseModel):
    room_number: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    share_count: int = Field(ge=1, le=20)
    ac_type: Literal["ac", "non_ac"] | None = None
    monthly_rent: Decimal = Field(default=Decimal("0"), ge=0, le=1000000)


class RoomNumberUpdateRequest(BaseModel):
    room_number: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class RoomBedCountUpdateRequest(BaseModel):
    share_count: int = Field(ge=1, le=20)


class CopyFloorRoomLayoutRequest(BaseModel):
    source_floor_id: str = Field(min_length=1, max_length=64)


class RoomRentRequest(BaseModel):
    monthly_rent: Decimal = Field(ge=0, le=1000000)


class RoomTypeChargeItem(BaseModel):
    floor_type: Literal["basement", "ground", "standard", "penthouse"] = "standard"
    share_count: int = Field(ge=1, le=20)
    ac_type: Literal["ac", "non_ac"] | None = None
    monthly_rent: Decimal = Field(ge=0, le=1000000)


class RoomTypeChargesRequest(BaseModel):
    charges: list[RoomTypeChargeItem] = Field(min_length=1, max_length=160)


class BookingCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    phone: str = Field(min_length=10, max_length=20)
    sharing_needed: int | None = Field(default=None, ge=1, le=20)
    budget: Decimal | None = Field(default=None, gt=0, le=1000000)
    visit_time: str = Field(min_length=1, max_length=100)
    hostel_id: str | None = None


class PublicListingUpdateRequest(BaseModel):
    public_listing: bool
    location: str = Field(default="", max_length=160)
    contact_phone: str = Field(default="", max_length=20)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)


class RegistrationInviteRequest(BaseModel):
    hostel_id: str = Field(min_length=1, max_length=64)
    whatsapp_number: str = Field(min_length=10, max_length=20, pattern=r"^\+?[0-9\s().-]{10,20}$")
    whatsapp_consent: bool = False
    expires_in_minutes: int = Field(default=10, ge=1, le=60)

    @field_validator("whatsapp_number")
    @classmethod
    def normalize_whatsapp_number(cls, number: str) -> str:
        digits = re.sub(r"\D", "", number)
        if digits.startswith("00"):
            digits = digits[2:]
        if len(digits) == 10:
            digits = f"91{digits}"
        elif digits.startswith("0") and len(digits) == 11:
            digits = f"91{digits[1:]}"
        if not 10 <= len(digits) <= 15:
            raise ValueError("Enter a WhatsApp number with 10 to 15 digits.")
        return digits


class HostelTermsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    terms_text: str = Field(min_length=1, max_length=10000)

    @field_validator("terms_text")
    @classmethod
    def clean_terms_text(cls, terms_text: str) -> str:
        normalized = terms_text.strip()
        if not normalized:
            raise ValueError("Enter at least one hostel rule.")
        return normalized


class RegistrationApprovalRequest(BaseModel):
    room_id: str = Field(min_length=1, max_length=64)
    bed_number: int = Field(ge=1, le=20)
    joining_date: str = Field(min_length=1, max_length=10)
    payment_status: Literal["paid", "unpaid"]
    amount_due: Decimal = Field(default=Decimal("0"), ge=0, le=1000000)
    monthly_rent: Decimal | None = Field(default=None, ge=0, le=1000000)
    advance_amount: Decimal = Field(default=Decimal("0"), ge=0, le=1000000)
    refundable_amount: Decimal = Field(default=Decimal("0"), ge=0, le=1000000)


class WhatsAppConsentRequest(BaseModel):
    enabled: bool


class WhatsAppBroadcastRequest(BaseModel):
    hostel_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=1024)


class RosterImportResident(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    room_number: str = Field(min_length=1, max_length=20)
    mobile: str = Field(min_length=10, max_length=20)
    payment_due_date: date
    emergency_contact: str | None = Field(default=None, min_length=10, max_length=20)
    whatsapp_opt_in: bool = False


class RosterImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hostel_id: str = Field(min_length=1, max_length=64)
    rows: list[RosterImportResident] = Field(min_length=1, max_length=1000)


class PaymentBalanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_due: Decimal = Field(gt=0, le=1000000)


class ResidentProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(default="", max_length=254)
    family_member_name: str = Field(default="", max_length=80)
    emergency_contact: str = Field(max_length=20)
    emergency_contact_relationship: str = Field(max_length=80)
    aadhaar: str | None = Field(default=None, max_length=14)
    purpose_of_stay: str = Field(max_length=120)
    purpose_other: str = Field(default="", max_length=120)
    office_address: str = Field(max_length=300)

    @field_validator("email")
    @classmethod
    def validate_resident_email(cls, email: str) -> str:
        return _normalize_owner_email(email) if email.strip() else ""

class ResidentPlannedCheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    planned_checkout_date: date | None = None


class ResidentCheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refund_amount: Decimal = Field(ge=0, le=1000000, max_digits=9, decimal_places=2)
    settlement_confirmed: Literal[True]


class MonthlyReportSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email_recipients: str = Field(min_length=3, max_length=1000)
    whatsapp_number: str = Field(min_length=10, max_length=20)


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_vercel_configuration()
    if config.DATABASE_URL:
        if not config.BLOB_READ_WRITE_TOKEN:
            raise RuntimeError("BLOB_READ_WRITE_TOKEN is required when DATABASE_URL is configured.")
    else:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        config.DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
    database.initialize_database()
    encrypt_bytes(b"key-check")
    yield


app = FastAPI(title="Haven Hostel", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=config.ROOT_DIR / "static"), name="static")
templates = Jinja2Templates(directory=config.ROOT_DIR / "templates")
logger = logging.getLogger(__name__)


def _cleanup_uploaded_documents(paths: list[str]) -> None:
    for path in paths:
        try:
            remove_encrypted_document(path)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError):
            logger.exception("Could not remove an uploaded document after its database transaction failed.")


def validate_vercel_configuration() -> None:
    if not config.VERCEL_DEPLOYMENT:
        return
    required_settings = {
        "DATABASE_URL": config.DATABASE_URL,
        "BLOB_READ_WRITE_TOKEN": config.BLOB_READ_WRITE_TOKEN,
        "HOSTEL_ENCRYPTION_KEY": os.environ.get("HOSTEL_ENCRYPTION_KEY", "").strip(),
        "CRON_SECRET": config.CRON_SECRET,
    }
    missing_settings = [name for name, value in required_settings.items() if not value]
    if config.DATABASE_URL and urlparse(config.DATABASE_URL).scheme not in {"postgres", "postgresql"}:
        missing_settings.append("DATABASE_URL (PostgreSQL URL)")
    if config.CRON_SECRET and len(config.CRON_SECRET) < 32:
        missing_settings.append("CRON_SECRET (at least 32 characters)")
    if not config.COOKIE_SECURE:
        missing_settings.append("HOSTEL_COOKIE_SECURE=true")
    if missing_settings:
        raise RuntimeError(
            "Vercel deployment requires configured persistent storage, encryption, cron, and secure-cookie "
            f"settings: {', '.join(missing_settings)}."
        )
    smtp_error = config.smtp_configuration_error()
    if smtp_error:
        logger.warning("Vercel SMTP delivery is not ready: %s", smtp_error)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    rate_limit = _public_endpoint_rate_limit(request)
    if rate_limit:
        scope, window, limit = rate_limit
        try:
            ip_hash = _public_request_ip_hash(request, f"public-api:{scope}")
            retry_after = await asyncio.to_thread(
                _consume_public_ip_rate_limit,
                ip_hash,
                window,
                limit,
            )
        except HTTPException as error:
            response = JSONResponse(
                status_code=error.status_code,
                content={"detail": error.detail},
                headers=error.headers,
            )
        else:
            if retry_after is None:
                response = await call_next(request)
            else:
                response = JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests. Please try again later."},
                    headers={"Retry-After": str(retry_after)},
                )
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(self)"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'wasm-unsafe-eval' "
        "https://cdn.jsdelivr.net/npm/tesseract.js@7.0.0/dist/ "
        "https://cdn.jsdelivr.net/npm/tesseract.js-core@7.0.0/; "
        "worker-src 'self' blob:; style-src 'self' 'unsafe-inline' "
        "https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https://images.unsplash.com; "
        "connect-src 'self' https://cdn.jsdelivr.net/npm/tesseract.js-core@7.0.0/ "
        "https://tessdata.projectnaptha.com/4.0.0/; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def _main_page_response(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request=request, name="index.html", context={})


PUBLIC_SITE_URL = "https://havenhostels.arvzen.com"


@app.get("/robots.txt")
@app.get("/api/robots.txt", include_in_schema=False)
def robots_txt() -> PlainTextResponse:
    return PlainTextResponse(
        f"User-agent: *\nDisallow: /api/\n"
        "Allow: /api/guest/hostels\n"
        f"Sitemap: {PUBLIC_SITE_URL}/sitemap.xml\n",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sitemap.xml")
@app.get("/api/sitemap.xml", include_in_schema=False)
def sitemap_xml() -> Response:
    public_paths = ("/", "/privacy-policy")
    urls = "".join(
        f"  <url><loc>{html.escape(PUBLIC_SITE_URL + path)}</loc></url>\n"
        for path in public_paths
    )
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}</urlset>\n"
    )
    return Response(
        content=sitemap,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/")
def index(request: Request) -> HTMLResponse:
    return _main_page_response(request)


@app.get("/owner/app")
@app.get("/api/pages/owner/app", include_in_schema=False)
def owner_app(request: Request) -> HTMLResponse:
    response = _main_page_response(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.get("/manifest.webmanifest")
@app.get("/api/pages/manifest.webmanifest", include_in_schema=False)
def web_app_manifest() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/guest")
@app.get("/guest/")
@app.get("/api/pages/guest", include_in_schema=False)
def guest_page() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "static" / "guest.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/guest/manifest.webmanifest")
@app.get("/api/pages/guest/manifest.webmanifest", include_in_schema=False)
def guest_web_app_manifest() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "guest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/guest/service-worker.js")
@app.get("/api/pages/guest/service-worker.js", include_in_schema=False)
def guest_service_worker() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "static" / "guest-service-worker.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/guest/"},
    )


@app.get("/resident")
@app.get("/resident/")
@app.get("/api/pages/resident", include_in_schema=False)
def resident_page() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "static" / "resident.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/resident/manifest.webmanifest")
@app.get("/api/pages/resident/manifest.webmanifest", include_in_schema=False)
def resident_web_app_manifest() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "resident.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/resident/service-worker.js")
@app.get("/api/pages/resident/service-worker.js", include_in_schema=False)
def resident_service_worker() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "static" / "resident-service-worker.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/resident/"},
    )


@app.get("/privacy-policy")
@app.get("/api/pages/privacy-policy", include_in_schema=False)
def privacy_policy_page() -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "static" / "privacy-policy.html",
        media_type="text/html",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _auth_page(filename: str) -> FileResponse:
    return FileResponse(
        config.ROOT_DIR / "static" / filename,
        media_type="text/html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/owner/sign-in")
@app.get("/api/pages/owner/sign-in", include_in_schema=False)
def owner_sign_in_page() -> FileResponse:
    return _auth_page("owner-sign-in.html")


@app.get("/owner/sign-up")
@app.get("/api/pages/owner/sign-up", include_in_schema=False)
def owner_sign_up_page() -> FileResponse:
    return _auth_page("owner-sign-up.html")


@app.get("/owner/verify-email")
@app.get("/api/pages/owner/verify-email", include_in_schema=False)
def owner_verify_email_page() -> FileResponse:
    return _auth_page("owner-verify-email.html")


@app.get("/owner/forgot-password")
@app.get("/api/pages/owner/forgot-password", include_in_schema=False)
def owner_forgot_password_page() -> FileResponse:
    return _auth_page("owner-forgot-password.html")


@app.get("/owner/reset-password")
@app.get("/api/pages/owner/reset-password", include_in_schema=False)
def owner_reset_password_page() -> FileResponse:
    return _auth_page("owner-reset-password.html")


@app.get("/owner/setup")
@app.get("/api/pages/owner/setup", include_in_schema=False)
def owner_setup_page() -> FileResponse:
    return _auth_page("owner-setup.html")


@app.get("/platform/sign-in")
@app.get("/api/pages/platform/sign-in", include_in_schema=False)
def platform_sign_in_page() -> FileResponse:
    return _auth_page("platform-sign-in.html")


@app.get("/platform/forgot-password")
@app.get("/api/pages/platform/forgot-password", include_in_schema=False)
def platform_forgot_password_page() -> FileResponse:
    return _auth_page("platform-forgot-password.html")


@app.get("/platform/reset-password")
@app.get("/api/pages/platform/reset-password", include_in_schema=False)
def platform_reset_password_page() -> FileResponse:
    return _auth_page("platform-reset-password.html")


@app.get("/platform/change-password")
@app.get("/api/pages/platform/change-password", include_in_schema=False)
def platform_change_password_page() -> FileResponse:
    return _auth_page("platform-change-password.html")


@app.get("/api/index")
def api_index(request: Request) -> HTMLResponse:
    return _main_page_response(request)


@app.get("/register/{token}")
def registration_page(token: str) -> FileResponse:
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise HTTPException(status_code=404, detail="Registration link not found.")
    return FileResponse(
        config.ROOT_DIR / "static" / "registration.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def authorize_cron_request(request: Request) -> None:
    if not config.CRON_SECRET:
        raise HTTPException(status_code=503, detail="CRON_SECRET is not configured.")
    if not hmac.compare_digest(
        request.headers.get("authorization", ""),
        f"Bearer {config.CRON_SECRET}",
    ):
        raise HTTPException(status_code=401, detail="Invalid cron authorization.")


@app.get("/api/cron/retention")
def run_retention_cleanup(request: Request) -> dict[str, object]:
    authorize_cron_request(request)
    result = purge_expired_records()
    if result["cleanup_failures"]:
        logger.error(
            "Retention cleanup left %s expired record(s) pending document deletion.",
            result["cleanup_failures"],
        )
        raise HTTPException(
            status_code=503,
            detail="Some expired documents could not be deleted; the next scheduled run will retry.",
        )
    return result


@app.get("/api/cron/backup")
def run_scheduled_backup(request: Request) -> dict[str, str]:
    authorize_cron_request(request)
    if not config.DATABASE_URL or not config.BLOB_READ_WRITE_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="Scheduled backups require persistent Postgres and private Blob storage.",
        )
    create_backup()
    logger.info("Scheduled encrypted Postgres backup completed and verified.")
    return {"status": "ok"}


def post_due_monthly_rent(today: date | None = None) -> dict[str, int | str]:
    billing_day = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    charged_residents = 0
    charge_count = 0
    total_charged_paise = 0
    with database.transaction() as connection:
        residents = connection.execute(
            "SELECT resident.id, resident.amount_due_paise, resident.next_rent_charge_date, "
            "COALESCE(resident.monthly_rent_paise, room.monthly_rent_paise) AS monthly_rent_paise "
            "FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NULL AND resident.next_rent_charge_date IS NOT NULL "
            "AND resident.next_rent_charge_date <= ? AND hostel.active = 1 "
            "ORDER BY resident.next_rent_charge_date, resident.id",
            (billing_day.isoformat(),),
        ).fetchall()
        for resident in residents:
            next_due = date.fromisoformat(resident["next_rent_charge_date"])
            balance = int(resident["amount_due_paise"])
            rent = int(resident["monthly_rent_paise"])
            resident_charged = False
            while next_due <= billing_day:
                if rent > 0:
                    inserted = _record_resident_account_entry(
                        connection,
                        resident["id"],
                        "charge",
                        rent,
                        rent,
                        next_due,
                        None,
                        "Scheduled monthly rent",
                        idempotency_key=f"monthly-rent:{resident['id']}:{next_due.isoformat()}",
                        payment_due_date=next_due.isoformat(),
                    )
                    if inserted:
                        balance += rent
                        connection.execute(
                            "UPDATE residents SET payment_status = 'unpaid', amount_due_paise = ?, "
                            "payment_due_date = ? WHERE id = ?",
                            (balance, next_due.isoformat(), resident["id"]),
                        )
                        database.write_audit(
                            connection,
                            None,
                            "payment.rent_charged",
                            "resident",
                            resident["id"],
                            {"amount_paise": rent, "billing_period": next_due.strftime("%Y-%m")},
                        )
                        charge_count += 1
                        total_charged_paise += rent
                        resident_charged = True
                next_due = add_one_month(next_due)
            connection.execute(
                "UPDATE residents SET next_rent_charge_date = ? WHERE id = ?",
                (next_due.isoformat(), resident["id"]),
            )
            charged_residents += int(resident_charged)
    return {
        "status": "ok",
        "charged_residents": charged_residents,
        "charge_count": charge_count,
        "total_charged_paise": total_charged_paise,
    }


@app.get("/api/cron/monthly-charges")
def run_scheduled_monthly_charges(request: Request) -> dict[str, int | str]:
    authorize_cron_request(request)
    return post_due_monthly_rent()


@app.get("/api/cron/payment-reminders")
async def run_scheduled_payment_reminders(request: Request) -> dict[str, object]:
    authorize_cron_request(request)
    result = await _dispatch_whatsapp_payment_reminders(None, None)
    if result["failed_count"]:
        logger.error(
            "Scheduled WhatsApp payment reminders had %s delivery failure(s).",
            result["failed_count"],
        )
        raise HTTPException(
            status_code=503,
            detail="Some payment reminders could not be sent; check the application logs.",
        )
    return {
        "status": "ok",
        "eligible_count": result["eligible_count"],
        "sent_count": result["sent_count"],
        "skipped_count": result["skipped_count"],
        "failed_count": result["failed_count"],
    }


def is_loopback_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@app.get("/api/setup-status")
def setup_status(request: Request) -> dict[str, bool]:
    with database.read_connection() as connection:
        account_count = connection.execute("SELECT COUNT(*) FROM staff").fetchone()[0]
    return {"setup_required": account_count == 0 and is_loopback_request(request)}


@app.post("/api/setup-admin", status_code=201)
def setup_admin(payload: InitialAdminRequest, request: Request, response: Response) -> dict[str, object]:
    if not is_loopback_request(request):
        raise HTTPException(status_code=403, detail="Initial sign-up is only available from the local machine.")

    password_hash = hash_password(payload.password)
    staff_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    session_token, csrf_token = new_token(), new_token()
    try:
        with database.transaction() as connection:
            account_count = connection.execute("SELECT COUNT(*) FROM staff").fetchone()[0]
            if account_count:
                raise HTTPException(status_code=409, detail="Initial setup is already complete. Sign in instead.")
            connection.execute(
                "INSERT INTO staff "
                "(id, owner_id, username, owner_referral_code, password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'admin', ?)",
                (
                    staff_id,
                    staff_id,
                    payload.username,
                    database.new_owner_referral_code(connection),
                    password_hash,
                    now.isoformat(),
                ),
            )
            database.write_audit(
                connection,
                staff_id,
                "staff.initial_signup",
                "staff",
                staff_id,
                {"username": payload.username, "role": "admin"},
            )
            connection.execute(
                "INSERT INTO sessions (token_hash, csrf_token, staff_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    hash_session_token(session_token),
                    encrypt_csrf_token(csrf_token),
                    staff_id,
                    (now + timedelta(hours=config.SESSION_HOURS)).isoformat(),
                    now.isoformat(),
                ),
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That username is already in use.") from error

    response.set_cookie(
        config.COOKIE_NAME,
        session_token,
        max_age=config.SESSION_HOURS * 60 * 60,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return {"user": {"username": payload.username, "role": "admin"}, "csrf_token": csrf_token}


def _subscription_status(
    owner_id: str,
    subscription_required: bool,
    trial_started_at: str | None,
) -> dict[str, object]:
    if not subscription_required:
        return {
            "required": False,
            "active": True,
            "status": "grandfathered",
            "trial_ends_at": None,
            "days_remaining": None,
        }
    now = datetime.now(timezone.utc)
    trial_started = datetime.fromisoformat(trial_started_at.replace("Z", "+00:00")) if trial_started_at else now
    if trial_started.tzinfo is None:
        trial_started = trial_started.replace(tzinfo=timezone.utc)
    trial_ends_at = trial_started + timedelta(days=SUBSCRIPTION_TRIAL_DAYS)
    if now < trial_ends_at:
        seconds_remaining = max(0, (trial_ends_at - now).total_seconds())
        return {
            "required": True,
            "active": True,
            "status": "trial",
            "trial_ends_at": trial_ends_at.isoformat(),
            "days_remaining": max(1, int((seconds_remaining + 86399) // 86400)),
        }
    current_period = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m")
    with database.read_connection() as connection:
        payment = connection.execute(
            "SELECT 1 FROM subscription_payments "
            "WHERE owner_id = ? AND status = 'received' AND amount_paise = ? "
            "AND billing_period >= ? LIMIT 1",
            (owner_id, SUBSCRIPTION_MONTHLY_PRICE_PAISE, current_period),
        ).fetchone()
    if payment:
        return {
            "required": True,
            "active": True,
            "status": "active",
            "trial_ends_at": trial_ends_at.isoformat(),
            "days_remaining": 0,
        }
    return {
        "required": True,
        "active": False,
        "status": "expired",
        "trial_ends_at": trial_ends_at.isoformat(),
        "days_remaining": 0,
    }


def current_staff(request: Request) -> dict[str, str]:
    raw_token = request.cookies.get(config.COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    now = datetime.now(timezone.utc).isoformat()
    token_hash = hash_session_token(raw_token)
    with database.read_connection() as connection:
        row = connection.execute(
            "SELECT s.id, s.owner_id, s.username, s.role, s.active, s.email_verified_at, "
            "s.email_ciphertext, s.password_reset_required, owner.subscription_required, "
            "owner.trial_started_at, ss.csrf_token, ss.expires_at "
            "FROM sessions ss JOIN staff s ON s.id = ss.staff_id "
            "JOIN staff owner ON owner.id = s.owner_id WHERE ss.token_hash = ?",
            (token_hash,),
        ).fetchone()
    if not row or not row["active"] or row["expires_at"] <= now:
        raise HTTPException(status_code=401, detail="Your session has expired. Sign in again.")
    onboarding_required = bool(row["password_reset_required"])
    request.state.owner_onboarding_required = onboarding_required
    request.state.owner_email_verified = bool(row["email_verified_at"])
    allowed_onboarding_paths = {
        "/api/session",
        "/api/session/logout",
        "/api/session/email/verification/request",
        "/api/session/email/verification/confirm",
    }
    if onboarding_required and request.url.path not in allowed_onboarding_paths:
        raise HTTPException(
            status_code=403,
            detail="Verify your email and reset your temporary password to continue.",
        )
    subscription = _subscription_status(
        row["owner_id"],
        bool(row["subscription_required"]),
        row["trial_started_at"],
    )
    request.state.subscription = subscription
    allowed_subscription_paths = {
        "/api/dashboard",
        "/api/session",
        "/api/session/logout",
        "/api/session/email/verification/request",
        "/api/session/email/verification/confirm",
    }
    if not subscription["active"] and request.url.path not in allowed_subscription_paths:
        raise HTTPException(
            status_code=402,
            detail="Your free trial has ended. A ₹500 monthly subscription is required to continue.",
        )
    csrf_token, needs_encryption = decrypt_csrf_token(row["csrf_token"])
    if needs_encryption:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE sessions SET csrf_token = ? WHERE token_hash = ? AND csrf_token = ?",
                (encrypt_csrf_token(csrf_token), token_hash, row["csrf_token"]),
            )
    request.state.csrf_token = csrf_token
    return {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "username": row["username"],
        "role": row["role"],
        "email": decrypt_text(row["email_ciphertext"]) if row["email_ciphertext"] else "",
    }


def require_write(request: Request, staff: dict[str, str] = Depends(current_staff)) -> dict[str, str]:
    provided = request.headers.get("x-csrf-token", "")
    if not provided or not secrets.compare_digest(provided, request.state.csrf_token):
        raise HTTPException(status_code=403, detail="Refresh your session before making changes.")
    return staff


def current_resident(request: Request) -> ResidentContext:
    raw_token = request.cookies.get("resident_session", "")
    if not raw_token:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    token_hash = hash_session_token(raw_token)
    now = datetime.now(timezone.utc).isoformat()
    with database.read_connection() as connection:
        row = connection.execute(
            "SELECT resident.id, resident.owner_id, resident.name_ciphertext, resident.password_hash, "
            "hostel.id AS hostel_id, hostel.name AS hostel_name, session.csrf_token, session.expires_at, "
            "session.authentication_method "
            "FROM resident_login_sessions session "
            "JOIN residents resident ON resident.id = session.resident_id "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE session.token_hash = ? AND resident.checked_out_at IS NULL "
            "AND resident.retention_purging_at IS NULL AND hostel.active = 1",
            (token_hash,),
        ).fetchone()
    if not row or row["expires_at"] <= now:
        raise HTTPException(status_code=401, detail="Your session has expired. Sign in again.")
    request.state.resident_csrf_token = decrypt_csrf_token(row["csrf_token"])[0]
    return {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "hostel_id": row["hostel_id"],
        "hostel_name": row["hostel_name"],
        "name": decrypt_text(row["name_ciphertext"]),
        "has_password": bool(row["password_hash"]),
        "authentication_method": row["authentication_method"],
    }


def require_resident_write(
    request: Request,
    resident: ResidentContext = Depends(current_resident),
) -> ResidentContext:
    provided = request.headers.get("x-csrf-token", "")
    if not provided or not secrets.compare_digest(provided, request.state.resident_csrf_token):
        raise HTTPException(status_code=403, detail="Refresh your session before making changes.")
    return resident


def _consume_resident_login_rate_limit(
    scope: Literal["ip", "email"],
    subject_hash: str,
    limit: int,
    now: datetime,
) -> None:
    window_seconds = 15 * 60
    window_epoch = int(now.timestamp()) // window_seconds * window_seconds
    window_start = datetime.fromtimestamp(window_epoch, timezone.utc).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM resident_login_rate_limits WHERE window_start < ?",
            ((now - timedelta(days=1)).isoformat(),),
        )
        connection.execute(
            "INSERT INTO resident_login_rate_limits (scope, subject_hash, window_start, request_count) "
            "VALUES (?, ?, ?, 1) ON CONFLICT(scope, subject_hash, window_start) "
            "DO UPDATE SET request_count = resident_login_rate_limits.request_count + 1",
            (scope, subject_hash, window_start),
        )
        row = connection.execute(
            "SELECT request_count FROM resident_login_rate_limits "
            "WHERE scope = ? AND subject_hash = ? AND window_start = ?",
            (scope, subject_hash, window_start),
        ).fetchone()
    if row["request_count"] > limit:
        retry_after = max(
            1,
            int((datetime.fromisoformat(window_start) + timedelta(seconds=window_seconds) - now).total_seconds()) + 1,
        )
        raise HTTPException(
            status_code=429,
            detail="Too many sign-in requests. Try again after the rate limit resets.",
            headers={"Retry-After": str(retry_after)},
        )


def require_admin(staff: dict[str, str] = Depends(require_write)) -> dict[str, str]:
    if staff["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return staff


def require_admin_read(staff: dict[str, str] = Depends(current_staff)) -> dict[str, str]:
    if staff["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return staff


def require_staff_or_platform(request: Request) -> dict[str, str]:
    if request.cookies.get(config.PLATFORM_COOKIE_NAME):
        account = current_platform_user(request)
        if account.get("role") != "developer":
            raise HTTPException(status_code=403, detail="Administrator access is required.")
        return account
    staff = current_staff(request)
    if staff.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    return staff


def current_platform_user(request: Request) -> dict[str, str]:
    raw_token = request.cookies.get(config.PLATFORM_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Sign in to the employer portal.")
    now = datetime.now(timezone.utc).isoformat()
    with database.read_connection() as connection:
        row = connection.execute(
            "SELECT account.id, account.username, account.active, session.csrf_token, session.expires_at "
            "FROM platform_sessions session JOIN platform_accounts account ON account.id = session.account_id "
            "WHERE session.token_hash = ?",
            (hash_session_token(raw_token),),
        ).fetchone()
    if not row or not row["active"] or row["expires_at"] <= now:
        raise HTTPException(status_code=401, detail="Your employer session has expired. Sign in again.")
    csrf_token, needs_encryption = decrypt_csrf_token(row["csrf_token"])
    if needs_encryption:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE platform_sessions SET csrf_token = ? WHERE token_hash = ? AND csrf_token = ?",
                (encrypt_csrf_token(csrf_token), hash_session_token(raw_token), row["csrf_token"]),
            )
    request.state.platform_csrf_token = csrf_token
    return {"id": row["id"], "username": row["username"], "role": "developer"}


def require_platform_write(
    request: Request,
    account: dict[str, str] = Depends(current_platform_user),
) -> dict[str, str]:
    provided = request.headers.get("x-csrf-token", "")
    if not provided or not secrets.compare_digest(provided, request.state.platform_csrf_token):
        raise HTTPException(status_code=403, detail="Refresh your employer session before making changes.")
    return account


@app.post("/api/platform/session")
def platform_login(payload: PlatformLoginRequest, request: Request, response: Response) -> dict[str, object]:
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    username_key = f"platform:{payload.username.casefold()}"
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    with database.read_connection() as connection:
        failures = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (username_key, address_hash, cutoff),
        ).fetchone()[0]
        account = connection.execute(
            "SELECT id, username, password_hash, active FROM platform_accounts WHERE username = ?",
            (payload.username,),
        ).fetchone()
    if failures >= 8:
        raise HTTPException(status_code=429, detail="Too many employer sign-in attempts. Try again in 15 minutes.")
    if account:
        valid_password = verify_password(account["password_hash"], payload.password)
    else:
        password_hasher.hash(payload.password)
        valid_password = False
    if not account or not account["active"] or not valid_password:
        record_failed_login(username_key, address_hash)
        raise HTTPException(status_code=401, detail="Employer username or password is incorrect.")
    token, csrf_token = new_token(), new_token()
    now = datetime.now(timezone.utc)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO platform_sessions (token_hash, csrf_token, account_id, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                hash_session_token(token),
                encrypt_csrf_token(csrf_token),
                account["id"],
                (now + timedelta(hours=config.SESSION_HOURS)).isoformat(),
                now.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 1, ?)",
            (username_key, address_hash, now.isoformat()),
        )
    response.set_cookie(
        config.PLATFORM_COOKIE_NAME,
        token,
        max_age=config.SESSION_HOURS * 60 * 60,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="strict",
        path="/",
    )
    return {"user": {"username": account["username"], "role": "developer"}, "csrf_token": csrf_token}


@app.get("/api/platform/session")
def platform_session_info(request: Request, account: dict[str, str] = Depends(current_platform_user)) -> dict[str, object]:
    return {"user": account, "csrf_token": request.state.platform_csrf_token}


@app.post("/api/platform/session/logout")
def platform_logout(
    request: Request,
    response: Response,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, bool]:
    raw_token = request.cookies.get(config.PLATFORM_COOKIE_NAME, "")
    with database.transaction() as connection:
        connection.execute("DELETE FROM platform_sessions WHERE token_hash = ?", (hash_session_token(raw_token),))
    response.delete_cookie(
        config.PLATFORM_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="strict",
    )
    return {"ok": True}


def record_failed_login(username: str, address_hash: str) -> None:
    attempted_at = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 0, ?)",
            (username.casefold(), address_hash, attempted_at),
        )
        database.write_audit(connection, None, "auth.login_failed", "staff", None, {"username": username[:40]})
        connection.execute(
            "DELETE FROM login_attempts WHERE attempted_at < ?",
            ((datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),),
        )


@app.post("/api/platform/session/password")
def change_platform_password(
    payload: PlatformPasswordChangeRequest,
    request: Request,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, str]:
    with database.transaction() as connection:
        account_row = connection.execute(
            "SELECT password_hash FROM platform_accounts WHERE id = ? AND active = 1",
            (account["id"],),
        ).fetchone()
        if not account_row or not verify_password(account_row["password_hash"], payload.current_password):
            raise HTTPException(status_code=400, detail="Current password is incorrect.")
        connection.execute(
            "UPDATE platform_accounts SET password_hash = ? WHERE id = ?",
            (hash_password(payload.password), account["id"]),
        )
        current_token = hash_session_token(request.cookies.get(config.PLATFORM_COOKIE_NAME, ""))
        connection.execute(
            "DELETE FROM platform_sessions WHERE account_id = ? AND token_hash <> ?",
            (account["id"], current_token),
        )
        database.write_audit(connection, None, "platform.password_change", "platform_account", account["id"])
    return {"status": "updated"}


@app.post("/api/platform/password/forgot")
def request_platform_password_reset(payload: PlatformPasswordResetRequest, request: Request) -> dict[str, str]:
    if not config.HOSTEL_SMTP_HOST or not config.HOSTEL_SMTP_FROM:
        raise HTTPException(status_code=503, detail="Employer password recovery is not configured. Contact the platform administrator.")

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    cutoff = (now - timedelta(minutes=15)).isoformat()
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    username_key = f"platform:reset:{payload.username.casefold()}"
    code = f"{secrets.randbelow(100_000_000):08d}"
    reset_id = str(uuid.uuid4())
    recovery_email = None
    with database.transaction() as connection:
        failures = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (username_key, address_hash, cutoff),
        ).fetchone()[0]
        if failures < 5:
            connection.execute(
                "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 0, ?)",
                (username_key, address_hash, now_text),
            )
            account_row = find_platform_account_by_username_or_recovery_email(connection, payload.username)
            if account_row and account_row["recovery_email"]:
                recent_resets = connection.execute(
                    "SELECT COUNT(*) FROM platform_password_resets WHERE account_id = ? AND created_at > ?",
                    (account_row["id"], (now - timedelta(hours=1)).isoformat()),
                ).fetchone()[0]
                if recent_resets < 3:
                    recovery_email = account_row["recovery_email"]
                    connection.execute("DELETE FROM platform_password_resets WHERE account_id = ?", (account_row["id"],))
                    connection.execute(
                        "INSERT INTO platform_password_resets (id, account_id, code_hash, attempts, expires_at, created_at) "
                        "VALUES (?, ?, ?, 0, ?, ?)",
                        (
                            reset_id,
                            account_row["id"],
                            hash_password(code),
                            (now + timedelta(minutes=15)).isoformat(),
                            now_text,
                        ),
                    )
    if not recovery_email:
        password_hasher.hash(payload.username)
        return {"message": "If an active Employer account has a recovery email, a code has been sent."}
    try:
        send_platform_password_reset_code(recovery_email, code)
    except (OSError, smtplib.SMTPException, RuntimeError) as error:
        logger.exception("Failed to send an Employer password reset email")
        with database.transaction() as connection:
            connection.execute("DELETE FROM platform_password_resets WHERE id = ?", (reset_id,))
        raise HTTPException(
            status_code=503,
            detail="Email delivery is temporarily unavailable. Try again later or contact the platform administrator.",
        ) from error
    return {"message": "If an active Employer account has a recovery email, a code has been sent."}


@app.post("/api/platform/password/reset")
def reset_platform_password(payload: PlatformPasswordResetConfirmRequest) -> dict[str, str]:
    now_text = datetime.now(timezone.utc).isoformat()
    reset_succeeded = False
    reset_username = ""
    lock_clause = " FOR UPDATE" if config.DATABASE_URL else ""
    with database.transaction() as connection:
        account = find_platform_account_by_username_or_recovery_email(connection, payload.username)
        reset = connection.execute(
            "SELECT id, code_hash, attempts FROM platform_password_resets "
            "WHERE account_id = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1" + lock_clause,
            (account["id"], now_text),
        ).fetchone() if account else None
        if reset and reset["attempts"] < 5 and verify_password(reset["code_hash"], payload.code):
            connection.execute(
                "UPDATE platform_accounts SET password_hash = ? WHERE id = ?",
                (hash_password(payload.password), account["id"]),
            )
            connection.execute("DELETE FROM platform_sessions WHERE account_id = ?", (account["id"],))
            connection.execute("DELETE FROM platform_password_resets WHERE account_id = ?", (account["id"],))
            database.write_audit(connection, None, "platform.password_reset", "platform_account", account["id"])
            reset_succeeded = True
            reset_username = account["username"]
        elif reset:
            connection.execute(
                "UPDATE platform_password_resets SET attempts = attempts + 1 WHERE id = ?",
                (reset["id"],),
            )
    if not reset_succeeded:
        raise HTTPException(status_code=400, detail="The reset code is invalid or expired.")
    return {"status": "reset", "username": reset_username}


def find_platform_account_by_username_or_recovery_email(connection, identity: str):
    account = connection.execute(
        "SELECT id, username, recovery_email FROM platform_accounts WHERE username = ? AND active = 1",
        (identity,),
    ).fetchone()
    if account:
        return account
    email_matches = connection.execute(
        "SELECT id, username, recovery_email FROM platform_accounts "
        "WHERE lower(recovery_email) = lower(?) AND active = 1 LIMIT 2",
        (identity,),
    ).fetchall()
    return email_matches[0] if len(email_matches) == 1 else None


def send_platform_password_reset_code(email_address: str, code: str) -> None:
    smtp_error = config.smtp_configuration_error()
    if smtp_error:
        raise RuntimeError(f"Employer password recovery email is not configured: {smtp_error}")
    message = EmailMessage()
    message["Subject"] = "Your Haven Hostel password reset code"
    message["From"] = config.HOSTEL_SMTP_FROM
    message["To"] = email_address
    message.set_content(
        f"Your Haven Hostel Employer password reset code is {code}. "
        "It expires in 15 minutes. If you did not request this code, you can ignore this email."
    )
    smtp_class = smtplib.SMTP_SSL if config.HOSTEL_SMTP_USE_SSL else smtplib.SMTP
    smtp_options = {"timeout": 10}
    if config.HOSTEL_SMTP_USE_SSL:
        smtp_options["context"] = ssl.create_default_context()
    with smtp_class(config.HOSTEL_SMTP_HOST, config.HOSTEL_SMTP_PORT, **smtp_options) as smtp:
        if not config.HOSTEL_SMTP_USE_SSL:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        _authenticate_smtp(smtp)
        smtp.send_message(message)


def send_resident_login_code(email_address: str, code: str) -> None:
    smtp_error = config.smtp_configuration_error()
    if smtp_error:
        raise RuntimeError(f"Resident email sign-in is not configured: {smtp_error}")
    message = EmailMessage()
    message["Subject"] = "Your Haven Hostel resident verification code"
    message["From"] = config.HOSTEL_SMTP_FROM
    message["To"] = email_address
    message.set_content(
        f"Your Haven Hostel resident verification code is {code}. "
        "Use it to sign in or set/reset your portal password. It expires in 5 minutes. "
        "If you did not request this code, you can ignore this email."
    )
    smtp_class = smtplib.SMTP_SSL if config.HOSTEL_SMTP_USE_SSL else smtplib.SMTP
    smtp_options = {"timeout": 10}
    if config.HOSTEL_SMTP_USE_SSL:
        smtp_options["context"] = ssl.create_default_context()
    with smtp_class(config.HOSTEL_SMTP_HOST, config.HOSTEL_SMTP_PORT, **smtp_options) as smtp:
        if not config.HOSTEL_SMTP_USE_SSL:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        _authenticate_smtp(smtp)
        smtp.send_message(message)


def _google_smtp_access_token() -> str:
    oauth_values = (
        config.HOSTEL_SMTP_OAUTH_CLIENT_ID,
        config.HOSTEL_SMTP_OAUTH_CLIENT_SECRET,
        config.HOSTEL_SMTP_OAUTH_REFRESH_TOKEN,
    )
    if not all(oauth_values):
        raise RuntimeError("All Google SMTP OAuth client settings are required.")
    body = urlencode(
        {
            "client_id": oauth_values[0],
            "client_secret": oauth_values[1],
            "refresh_token": oauth_values[2],
            "grant_type": "refresh_token",
        }
    ).encode("ascii")
    request = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        token_response = json.load(response)
    access_token = token_response.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise RuntimeError("Google OAuth did not return an access token.")
    return access_token


def _authenticate_smtp(smtp: smtplib.SMTP) -> None:
    oauth_values = (
        config.HOSTEL_SMTP_OAUTH_CLIENT_ID,
        config.HOSTEL_SMTP_OAUTH_CLIENT_SECRET,
        config.HOSTEL_SMTP_OAUTH_REFRESH_TOKEN,
    )
    if any(oauth_values):
        if not config.HOSTEL_SMTP_USERNAME:
            raise RuntimeError("HOSTEL_SMTP_USERNAME is required for SMTP OAuth.")
        access_token = _google_smtp_access_token()

        def xoauth2_response(challenge: bytes | None) -> str:
            if challenge is not None:
                return ""
            return f"user={config.HOSTEL_SMTP_USERNAME}\x01auth=Bearer {access_token}\x01\x01"

        smtp.auth("XOAUTH2", xoauth2_response, initial_response_ok=True)
    elif config.HOSTEL_SMTP_USERNAME:
        smtp.login(config.HOSTEL_SMTP_USERNAME, config.HOSTEL_SMTP_PASSWORD)


def send_owner_account_code(
    email_address: str,
    code: str,
    purpose: Literal["email_verification", "password_reset"],
) -> None:
    smtp_error = config.smtp_configuration_error()
    if smtp_error:
        raise RuntimeError(f"Owner account email is not configured: {smtp_error}")
    if purpose == "email_verification":
        subject = "Verify your Haven Hostel email"
        message_text = (
            f"Your Haven Hostel email verification code is {code}. "
            "It expires in 15 minutes. If you did not request this code, you can ignore this email."
        )
    elif purpose == "password_reset":
        subject = "Your Haven Hostel password reset code"
        message_text = (
            f"Your Haven Hostel owner password reset code is {code}. "
            "It expires in 15 minutes. If you did not request this code, you can ignore this email."
        )
    else:
        raise ValueError("Unsupported owner account email code purpose.")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = config.HOSTEL_SMTP_FROM
    message["To"] = email_address
    message.set_content(message_text)
    smtp_class = smtplib.SMTP_SSL if config.HOSTEL_SMTP_USE_SSL else smtplib.SMTP
    smtp_options = {"timeout": 10}
    if config.HOSTEL_SMTP_USE_SSL:
        smtp_options["context"] = ssl.create_default_context()
    with smtp_class(config.HOSTEL_SMTP_HOST, config.HOSTEL_SMTP_PORT, **smtp_options) as smtp:
        if not config.HOSTEL_SMTP_USE_SSL:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        _authenticate_smtp(smtp)
        smtp.send_message(message)


def _owner_email_hash(email: str) -> str:
    return hash_address(f"owner-email:{email.strip().casefold()}")


def _resident_email_hash(email: str) -> str:
    return hash_address(f"resident-email:{email.strip().casefold()}")


def _new_marketing_referral_code(connection: Any) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(25):
        code = f"INFL-{''.join(secrets.choice(alphabet) for _ in range(8))}"
        if not connection.execute(
            "SELECT 1 FROM marketing_referral_codes WHERE code = ?",
            (code,),
        ).fetchone():
            return code
    raise RuntimeError("Could not generate a unique marketing referral code.")


def _validated_report_emails(value: str) -> list[str]:
    addresses = [address.strip() for address in re.split(r"[,;\n]+", value) if address.strip()]
    if not addresses or len(addresses) > 10:
        raise HTTPException(status_code=422, detail="Enter between 1 and 10 report email addresses.")
    for address in addresses:
        display_name, parsed = parseaddr(address)
        if display_name or parsed != address or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
            raise HTTPException(status_code=422, detail="Enter valid report email addresses.")
    return addresses


def _send_monthly_report_email(
    email_addresses: list[str],
    hostel_name: str,
    report_year: int,
    attachment: bytes,
) -> None:
    smtp_error = config.smtp_configuration_error()
    if smtp_error:
        raise RuntimeError(f"Report email delivery is not configured: {smtp_error}")
    filename = f"{hostel_name} Hostel Report - {report_year}.xlsx"
    message = EmailMessage()
    message["Subject"] = f"{hostel_name} Hostel Report - {report_year}"
    message["From"] = config.HOSTEL_SMTP_FROM
    message["To"] = ", ".join(email_addresses)
    message.set_content(
        f"Attached is the {report_year} annual hostel report for {hostel_name}, "
        "with an annual summary and one filterable worksheet for each month."
    )
    message.add_attachment(
        attachment,
        maintype="application",
        subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
    )
    smtp_class = smtplib.SMTP_SSL if config.HOSTEL_SMTP_USE_SSL else smtplib.SMTP
    smtp_options = {"timeout": 20}
    if config.HOSTEL_SMTP_USE_SSL:
        smtp_options["context"] = ssl.create_default_context()
    with smtp_class(config.HOSTEL_SMTP_HOST, config.HOSTEL_SMTP_PORT, **smtp_options) as smtp:
        if not config.HOSTEL_SMTP_USE_SSL:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        _authenticate_smtp(smtp)
        smtp.send_message(message)


async def _send_monthly_report_whatsapp(
    number: str,
    hostel_name: str,
    report_year: int,
    report_month: int,
    attachment: bytes,
) -> None:
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise RuntimeError("WhatsApp Cloud API credentials are not configured.")
    if not config.WHATSAPP_MONTHLY_REPORT_TEMPLATE:
        raise RuntimeError(
            "Configure a Meta-approved WhatsApp document-header report template before sending reports."
        )
    filename = f"{hostel_name} Hostel Report - {report_year}.xlsx"
    base_url = f"https://graph.facebook.com/{config.WHATSAPP_API_VERSION}/{config.WHATSAPP_PHONE_NUMBER_ID}"
    headers = {"Authorization": f"Bearer {config.WHATSAPP_ACCESS_TOKEN}"}
    async with httpx.AsyncClient(timeout=30) as client:
        upload = await client.post(
            f"{base_url}/media",
            headers=headers,
            data={"messaging_product": "whatsapp", "type": REPORT_MIME_TYPE},
            files={"file": (filename, attachment, REPORT_MIME_TYPE)},
        )
        upload.raise_for_status()
        media_id = upload.json().get("id")
        if not media_id:
            raise RuntimeError("WhatsApp did not return a media ID for the report attachment.")
        message = await client.post(
            f"{base_url}/messages",
            headers=headers,
            json={
                "messaging_product": "whatsapp",
                "to": number.lstrip("+"),
                "type": "template",
                "template": {
                    "name": config.WHATSAPP_MONTHLY_REPORT_TEMPLATE,
                    "language": {"code": config.WHATSAPP_MONTHLY_REPORT_LANGUAGE},
                    "components": [
                        {
                            "type": "header",
                            "parameters": [
                                {
                                    "type": "document",
                                    "document": {"id": media_id, "filename": filename},
                                }
                            ],
                        },
                        {
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": f"{MONTHS[report_month - 1]} {report_year}"}
                            ],
                        },
                    ],
                },
            },
        )
        message.raise_for_status()


def _claim_monthly_report_delivery(
    hostel_id: str,
    report_year: int,
    report_month: int,
    channel: str,
) -> bool:
    now = datetime.now(timezone.utc)
    stale_before = (now - timedelta(minutes=15)).isoformat()
    with database.transaction() as connection:
        inserted = connection.execute(
            "INSERT OR IGNORE INTO monthly_report_deliveries "
            "(id, hostel_id, report_year, report_month, channel, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (str(uuid.uuid4()), hostel_id, report_year, report_month, channel, now.isoformat()),
        )
        if inserted.rowcount == 1:
            return True
        existing = connection.execute(
            "SELECT status, created_at FROM monthly_report_deliveries "
            "WHERE hostel_id = ? AND report_year = ? AND report_month = ? AND channel = ?",
            (hostel_id, report_year, report_month, channel),
        ).fetchone()
        if not existing or existing["status"] == "sent":
            return False
        if existing["status"] == "pending" and existing["created_at"] > stale_before:
            return False
        connection.execute(
            "UPDATE monthly_report_deliveries SET status = 'pending', error_message = NULL, "
            "sent_at = NULL, created_at = ? WHERE hostel_id = ? AND report_year = ? "
            "AND report_month = ? AND channel = ?",
            (now.isoformat(), hostel_id, report_year, report_month, channel),
        )
        return True


def _finish_monthly_report_delivery(
    hostel_id: str,
    report_year: int,
    report_month: int,
    channel: str,
    error_message: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE monthly_report_deliveries SET status = ?, error_message = ?, sent_at = ? "
            "WHERE hostel_id = ? AND report_year = ? AND report_month = ? AND channel = ?",
            (
                "failed" if error_message else "sent",
                error_message[:1000] if error_message else None,
                None if error_message else now,
                hostel_id,
                report_year,
                report_month,
                channel,
            ),
        )


async def dispatch_monthly_reports(today: date | None = None) -> dict[str, int | str]:
    report_date = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    if report_date.month == 1:
        report_year, report_month = report_date.year - 1, 12
    else:
        report_year, report_month = report_date.year, report_date.month - 1
    with database.read_connection() as connection:
        hosts = connection.execute(
            "SELECT hostel.id, hostel.name, settings.email_recipients_ciphertext, "
            "settings.whatsapp_number_ciphertext FROM hostels hostel "
            "JOIN monthly_report_settings settings ON settings.hostel_id = hostel.id "
            "WHERE hostel.active = 1 ORDER BY hostel.name"
        ).fetchall()
        configured_count = len(hosts)
        active_count = connection.execute(
            "SELECT COUNT(*) FROM hostels WHERE active = 1"
        ).fetchone()[0]
    result = {
        "status": "ok",
        "sent_count": 0,
        "failed_count": 0,
        "skipped_count": active_count - configured_count,
    }
    for hostel in hosts:
        email_addresses = _validated_report_emails(
            decrypt_text(hostel["email_recipients_ciphertext"])
        )
        whatsapp_number = decrypt_text(hostel["whatsapp_number_ciphertext"])
        with database.read_connection() as connection:
            attachment = build_annual_workbook(
                connection,
                hostel["id"],
                report_year,
                through_month=report_month,
            )
        for channel in ("email", "whatsapp"):
            if not _claim_monthly_report_delivery(hostel["id"], report_year, report_month, channel):
                result["skipped_count"] += 1
                continue
            try:
                if channel == "email":
                    _send_monthly_report_email(
                        email_addresses,
                        hostel["name"],
                        report_year,
                        attachment,
                    )
                else:
                    await _send_monthly_report_whatsapp(
                        whatsapp_number,
                        hostel["name"],
                        report_year,
                        report_month,
                        attachment,
                    )
            except (httpx.HTTPError, OSError, RuntimeError, smtplib.SMTPException, ValueError) as error:
                logger.exception(
                    "Monthly hostel report delivery failed for hostel %s via %s.",
                    hostel["id"],
                    channel,
                )
                _finish_monthly_report_delivery(
                    hostel["id"],
                    report_year,
                    report_month,
                    channel,
                    str(error),
                )
                result["failed_count"] += 1
            else:
                _finish_monthly_report_delivery(
                    hostel["id"],
                    report_year,
                    report_month,
                    channel,
                )
                result["sent_count"] += 1
    return result


@app.get("/api/cron/monthly-reports")
async def run_scheduled_monthly_reports(request: Request) -> dict[str, int | str]:
    authorize_cron_request(request)
    result = await dispatch_monthly_reports()
    if result["failed_count"]:
        logger.error(
            "Scheduled monthly hostel report delivery had %s failure(s).",
            result["failed_count"],
        )
        raise HTTPException(
            status_code=503,
            detail="Some monthly hostel reports could not be delivered; check the report delivery status.",
        )
    return result


def _authenticate_owner(payload: LoginRequest, request: Request, response: Response) -> dict[str, object]:
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    identity_hash = _owner_email_hash(payload.username)
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=15)).isoformat()
    with database.read_connection() as connection:
        failures = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (payload.username.casefold(), address_hash, cutoff),
        ).fetchone()[0]
        row = connection.execute(
            "SELECT id, username, password_hash, role, active, password_reset_required, email_verified_at "
            "FROM staff WHERE username = ?",
            (payload.username,),
        ).fetchone()
        if not row:
            row = connection.execute(
                "SELECT id, username, password_hash, role, active, password_reset_required, email_verified_at "
                "FROM staff WHERE email_hash = ?",
                (identity_hash,),
            ).fetchone()
    if failures >= 8:
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again in 15 minutes.")
    if row:
        valid_password = verify_password(row["password_hash"], payload.password)
    else:
        password_hasher.hash(payload.password)
        valid_password = False
    if not row or not row["active"] or not valid_password:
        record_failed_login(payload.username, address_hash)
        raise HTTPException(status_code=401, detail="Username or password is incorrect.")

    token, csrf_token = new_token(), new_token()
    expires_at = (now + timedelta(hours=config.SESSION_HOURS)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO sessions (token_hash, csrf_token, staff_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (hash_session_token(token), encrypt_csrf_token(csrf_token), row["id"], expires_at, now.isoformat()),
        )
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 1, ?)",
            (payload.username.casefold(), address_hash, now.isoformat()),
        )
        database.write_audit(connection, row["id"], "auth.login", "staff", row["id"])
    response.set_cookie(
        config.COOKIE_NAME,
        token,
        max_age=config.SESSION_HOURS * 60 * 60,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return {
        "user": {
            "username": row["username"],
            "role": row["role"],
            "onboarding_required": bool(row["password_reset_required"]),
            "email_verified": bool(row["email_verified_at"]),
        },
        "csrf_token": csrf_token,
    }


@app.post("/api/owner/sign-up", status_code=201)
def owner_sign_up(payload: OwnerSignupRequest, request: Request) -> dict[str, str]:
    if not config.HOSTEL_SMTP_HOST or not config.HOSTEL_SMTP_FROM:
        raise HTTPException(status_code=503, detail="Email verification is unavailable. Try again later.")

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    email_hash = _owner_email_hash(payload.email)
    owner_id = str(uuid.uuid4())
    hostel_id = str(uuid.uuid4())
    username = f"owner-{uuid.uuid4().hex[:24]}"
    verification_id = str(uuid.uuid4())
    code = f"{secrets.randbelow(100_000_000):08d}"
    owner_mobile = _normalize_phone(payload.mobile)
    hostel_address = payload.hostel_address.strip()
    location = payload.location.strip() if payload.location else ""

    with database.transaction() as connection:
        email_attempts = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (f"owner:signup:{email_hash}", address_hash, (now - timedelta(hours=1)).isoformat()),
        ).fetchone()[0]
        ip_attempts = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = 'owner:signup:ip' "
            "AND address_hash = ? AND succeeded = 0 AND attempted_at > ?",
            (address_hash, (now - timedelta(hours=1)).isoformat()),
        ).fetchone()[0]
        if email_attempts >= 3 or ip_attempts >= 10:
            raise HTTPException(status_code=429, detail="Too many signup attempts. Try again later.")

        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 0, ?)",
            (f"owner:signup:{email_hash}", address_hash, now_text),
        )
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES "
            "('owner:signup:ip', ?, 0, ?)",
            (address_hash, now_text),
        )

        registered_email = connection.execute(
            "SELECT id FROM staff WHERE email_hash = ? OR LOWER(username) = LOWER(?) LIMIT 1",
            (email_hash, payload.email),
        ).fetchone()
        if not registered_email:
            legacy_emails = connection.execute(
                "SELECT email_ciphertext FROM staff WHERE email_ciphertext IS NOT NULL AND email_hash IS NULL"
            ).fetchall()
            registered_email = next(
                (
                    row
                    for row in legacy_emails
                    if decrypt_text(row["email_ciphertext"]).casefold() == payload.email
                ),
                None,
            )
        if registered_email:
            raise HTTPException(
                status_code=409,
                detail="An account already uses this email address. Sign in or reset your password.",
            )
        referred_by_owner_id = None
        marketing_referral_code_id = None
        if payload.referral_code:
            referring_owner = connection.execute(
                "SELECT id FROM staff WHERE owner_referral_code = ? AND role = 'admin' AND active = 1",
                (payload.referral_code,),
            ).fetchone()
            marketing_code = connection.execute(
                "SELECT id FROM marketing_referral_codes WHERE code = ? AND active = 1",
                (payload.referral_code,),
            ).fetchone()
            if not referring_owner and not marketing_code:
                raise HTTPException(status_code=422, detail="That referral code was not found or is inactive.")
            if referring_owner:
                referred_by_owner_id = referring_owner["id"]
            if marketing_code:
                marketing_referral_code_id = marketing_code["id"]

        try:
            owner_referral_code = database.new_owner_referral_code(connection)
            connection.execute(
                "INSERT INTO staff "
                "(id, owner_id, username, client_name_ciphertext, email_ciphertext, email_hash, referral_code, "
                "owner_referral_code, referred_by_owner_id, marketing_referral_code_id, password_reset_required, "
                "subscription_required, trial_started_at, password_hash, role, active, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, 'admin', 0, ?)",
                (
                    owner_id,
                    owner_id,
                    username,
                    encrypt_text(payload.owner_name),
                    encrypt_text(payload.email),
                    email_hash,
                    payload.referral_code,
                    owner_referral_code,
                    referred_by_owner_id,
                    marketing_referral_code_id,
                    now_text,
                    hash_password(payload.password),
                    now_text,
                ),
            )
            connection.execute(
                "INSERT INTO hostels "
                "(id, owner_id, name, address_ciphertext, location_ciphertext, owner_mobile_ciphertext, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    hostel_id,
                    owner_id,
                    payload.hostel_name,
                    encrypt_text(hostel_address),
                    encrypt_text(location) if location else None,
                    encrypt_text(owner_mobile),
                    owner_id,
                    now_text,
                ),
            )
            connection.execute(
                "INSERT INTO staff_email_verifications "
                "(id, staff_id, email_ciphertext, code_hash, attempts, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (
                    verification_id,
                    owner_id,
                    encrypt_text(payload.email),
                    hash_password(code),
                    (now + timedelta(minutes=15)).isoformat(),
                    now_text,
                ),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409,
                detail="That hostel name is already registered. Check the name and try again.",
            ) from error

    try:
        send_owner_account_code(payload.email, code, "email_verification")
    except (OSError, smtplib.SMTPException, RuntimeError) as error:
        logger.exception("Failed to send an owner signup verification code.")
        with database.transaction() as connection:
            connection.execute("DELETE FROM hostels WHERE id = ?", (hostel_id,))
            connection.execute("DELETE FROM staff WHERE id = ?", (owner_id,))
        raise HTTPException(status_code=503, detail="The verification email could not be sent. Try again.") from error

    return {"message": "A verification code has been sent to your email address."}


@app.post("/api/owner/sign-up/resend")
def resend_owner_signup_code(payload: OwnerEmailVerificationRequest, request: Request) -> dict[str, str]:
    if not config.HOSTEL_SMTP_HOST or not config.HOSTEL_SMTP_FROM:
        raise HTTPException(status_code=503, detail="Email verification is unavailable. Try again later.")

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    email_hash = _owner_email_hash(payload.email)
    verification_id = str(uuid.uuid4())
    code = f"{secrets.randbelow(100_000_000):08d}"
    owner_id = None

    with database.transaction() as connection:
        rate_key = f"owner:signup:resend:{email_hash}"
        recent_requests = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (rate_key, address_hash, (now - timedelta(hours=1)).isoformat()),
        ).fetchone()[0]
        if recent_requests >= 3:
            raise HTTPException(status_code=429, detail="Too many verification codes requested. Try again later.")
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 0, ?)",
            (rate_key, address_hash, now_text),
        )
        owner = connection.execute(
            "SELECT id, email_ciphertext FROM staff WHERE email_hash = ? AND role = 'admin' "
            "AND active = 0 AND password_reset_required = 1",
            (email_hash,),
        ).fetchone()
        if owner:
            owner_id = owner["id"]
            connection.execute("DELETE FROM staff_email_verifications WHERE staff_id = ?", (owner_id,))
            connection.execute(
                "INSERT INTO staff_email_verifications "
                "(id, staff_id, email_ciphertext, code_hash, attempts, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (
                    verification_id,
                    owner_id,
                    owner["email_ciphertext"],
                    hash_password(code),
                    (now + timedelta(minutes=15)).isoformat(),
                    now_text,
                ),
            )

    if owner_id:
        try:
            send_owner_account_code(payload.email, code, "email_verification")
        except (OSError, smtplib.SMTPException, RuntimeError) as error:
            logger.exception("Failed to resend an owner signup verification code.")
            with database.transaction() as connection:
                connection.execute("DELETE FROM staff_email_verifications WHERE id = ?", (verification_id,))
            raise HTTPException(status_code=503, detail="The verification email could not be sent. Try again.") from error

    return {"message": "If signup is awaiting verification, a new code has been sent."}


@app.post("/api/owner/sign-up/confirm")
def confirm_owner_signup(
    payload: OwnerSignupConfirmRequest,
    request: Request,
    response: Response,
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    email_hash = _owner_email_hash(payload.email)
    session_token, csrf_token = new_token(), new_token()
    owner_username = ""
    verified = False

    with database.transaction() as connection:
        owner = connection.execute(
            "SELECT id, username FROM staff WHERE email_hash = ? AND role = 'admin' "
            "AND active = 0 AND password_reset_required = 1",
            (email_hash,),
        ).fetchone()
        verification = connection.execute(
            "SELECT id, code_hash, attempts FROM staff_email_verifications "
            "WHERE staff_id = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
            (owner["id"], now_text),
        ).fetchone() if owner else None
        if verification and verification["attempts"] < 5 and verify_password(
            verification["code_hash"], payload.code
        ):
            connection.execute(
                "UPDATE staff SET active = 1, email_verified_at = ?, password_reset_required = 0 WHERE id = ?",
                (now_text, owner["id"]),
            )
            connection.execute("DELETE FROM staff_email_verifications WHERE staff_id = ?", (owner["id"],))
            connection.execute(
                "INSERT INTO sessions (token_hash, csrf_token, staff_id, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    hash_session_token(session_token),
                    encrypt_csrf_token(csrf_token),
                    owner["id"],
                    (now + timedelta(hours=config.SESSION_HOURS)).isoformat(),
                    now_text,
                ),
            )
            database.write_audit(connection, owner["id"], "owner.self_signup", "staff", owner["id"])
            owner_username = owner["username"]
            verified = True
        elif verification:
            connection.execute(
                "UPDATE staff_email_verifications SET attempts = attempts + 1 WHERE id = ?",
                (verification["id"],),
            )

    if not verified:
        raise HTTPException(status_code=400, detail="The verification code is invalid or expired.")

    response.set_cookie(
        config.COOKIE_NAME,
        session_token,
        max_age=config.SESSION_HOURS * 60 * 60,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return {
        "user": {"username": owner_username, "role": "admin", "onboarding_required": False, "email_verified": True},
        "csrf_token": csrf_token,
    }


@app.post("/api/session")
def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, object]:
    return _authenticate_owner(payload, request, response)


@app.post("/api/session/form")
def login_form(
    request: Request,
    response: Response,
    username: str = Form(min_length=3, max_length=254),
    password: str = Form(min_length=1, max_length=200),
) -> RedirectResponse:
    result = _authenticate_owner(LoginRequest(username=username, password=password), request, response)
    destination = "/owner/verify-email" if result["user"]["onboarding_required"] else "/owner/app"
    redirect_response = RedirectResponse(destination, status_code=303)
    if set_cookie := response.headers.get("set-cookie"):
        redirect_response.headers["set-cookie"] = set_cookie
    return redirect_response


@app.get("/api/session")
def session_info(request: Request, staff: dict[str, str] = Depends(current_staff)) -> dict[str, object]:
    return {
        "user": {
            "username": staff["username"],
            "role": staff["role"],
            "onboarding_required": request.state.owner_onboarding_required,
            "email_verified": request.state.owner_email_verified,
            "email": staff["email"],
            "subscription": request.state.subscription,
        },
        "csrf_token": request.state.csrf_token,
    }


@app.post("/api/session/logout")
def logout(request: Request, response: Response, staff: dict[str, str] = Depends(require_write)) -> dict[str, bool]:
    raw_token = request.cookies.get(config.COOKIE_NAME, "")
    with database.transaction() as connection:
        connection.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_session_token(raw_token),))
        database.write_audit(connection, staff["id"], "auth.logout", "staff", staff["id"])
    response.delete_cookie(config.COOKIE_NAME, path="/", httponly=True, secure=config.COOKIE_SECURE, samesite="lax")
    return {"ok": True}


@app.post("/api/session/email/verification/request")
def request_owner_email_verification(
    payload: OwnerEmailVerificationRequest,
    request: Request,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str]:
    if not request.state.owner_onboarding_required:
        raise HTTPException(status_code=409, detail="Email verification is not required for this account.")
    if request.state.owner_email_verified:
        raise HTTPException(status_code=409, detail="Your email is already verified.")
    if not config.HOSTEL_SMTP_HOST or not config.HOSTEL_SMTP_FROM:
        raise HTTPException(status_code=503, detail="Email verification is unavailable. Contact the platform administrator.")
    if staff["email"] and payload.email != staff["email"].casefold():
        raise HTTPException(status_code=422, detail="Use the email address registered for this owner account.")

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    rate_key = f"owner:verify:{staff['id']}"
    verification_id = str(uuid.uuid4())
    code = f"{secrets.randbelow(100_000_000):08d}"
    with database.transaction() as connection:
        recent_requests = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (rate_key, address_hash, (now - timedelta(hours=1)).isoformat()),
        ).fetchone()[0]
        if recent_requests >= 3:
            raise HTTPException(status_code=429, detail="Too many verification codes requested. Try again later.")
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 0, ?)",
            (rate_key, address_hash, now_text),
        )
        connection.execute("DELETE FROM staff_email_verifications WHERE staff_id = ?", (staff["id"],))
        connection.execute(
            "INSERT INTO staff_email_verifications "
            "(id, staff_id, email_ciphertext, code_hash, attempts, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, 0, ?, ?)",
            (
                verification_id,
                staff["id"],
                encrypt_text(payload.email),
                hash_password(code),
                (now + timedelta(minutes=15)).isoformat(),
                now_text,
            ),
        )
    try:
        send_owner_account_code(payload.email, code, "email_verification")
    except (OSError, smtplib.SMTPException, RuntimeError) as error:
        logger.exception("Failed to send an owner email verification code for staff %s.", staff["id"])
        with database.transaction() as connection:
            connection.execute("DELETE FROM staff_email_verifications WHERE id = ?", (verification_id,))
        raise HTTPException(status_code=503, detail="The verification email could not be sent. Try again later.") from error
    return {"message": "A verification code has been sent to your email address."}


@app.post("/api/session/email/verification/confirm")
def confirm_owner_email_verification(
    payload: OwnerEmailVerificationCodeRequest,
    request: Request,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str]:
    if not request.state.owner_onboarding_required:
        raise HTTPException(status_code=409, detail="Email verification is not required for this account.")
    now_text = datetime.now(timezone.utc).isoformat()
    verified = False
    with database.transaction() as connection:
        verification = connection.execute(
            "SELECT id, email_ciphertext, code_hash, attempts FROM staff_email_verifications "
            "WHERE staff_id = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
            (staff["id"], now_text),
        ).fetchone()
        if verification and verification["attempts"] < 5 and verify_password(
            verification["code_hash"], payload.code
        ):
            email = decrypt_text(verification["email_ciphertext"])
            existing_username = connection.execute(
                "SELECT id FROM staff WHERE LOWER(username) = LOWER(?) AND id != ?",
                (email, staff["id"]),
            ).fetchone()
            if existing_username:
                raise HTTPException(
                    status_code=409,
                    detail="This email address is already associated with another owner account.",
                )
            try:
                connection.execute(
                    "UPDATE staff SET email_ciphertext = ?, email_hash = ?, email_verified_at = ? WHERE id = ?",
                    (verification["email_ciphertext"], _owner_email_hash(email), now_text, staff["id"]),
                )
            except sqlite3.IntegrityError as error:
                raise HTTPException(
                    status_code=409,
                    detail="This email address is already associated with another owner account.",
                ) from error
            connection.execute("DELETE FROM staff_email_verifications WHERE staff_id = ?", (staff["id"],))
            database.write_audit(connection, staff["id"], "auth.email_verified", "staff", staff["id"])
            verified = True
        elif verification:
            connection.execute(
                "UPDATE staff_email_verifications SET attempts = attempts + 1 WHERE id = ?",
                (verification["id"],),
            )
    if not verified:
        raise HTTPException(status_code=400, detail="The verification code is invalid or expired.")
    return {"status": "verified"}


@app.post("/api/password/forgot")
def request_owner_password_reset(
    payload: OwnerPasswordResetCodeRequest,
    request: Request,
) -> dict[str, str]:
    if not config.HOSTEL_SMTP_HOST or not config.HOSTEL_SMTP_FROM:
        raise HTTPException(status_code=503, detail="Owner password recovery is not configured. Contact the platform administrator.")

    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    cutoff = (now - timedelta(minutes=15)).isoformat()
    address = request.client.host if request.client else "unknown"
    address_hash = hash_address(address)
    username_key = f"owner:reset:{payload.username.casefold()}"
    code = f"{secrets.randbelow(100_000_000):08d}"
    reset_id = str(uuid.uuid4())
    reset_email = None
    with database.transaction() as connection:
        recent_requests = connection.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE username = ? AND address_hash = ? "
            "AND succeeded = 0 AND attempted_at > ?",
            (username_key, address_hash, cutoff),
        ).fetchone()[0]
        if recent_requests >= 5:
            raise HTTPException(status_code=429, detail="Too many password reset requests. Try again later.")
        connection.execute(
            "INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at) VALUES (?, ?, 0, ?)",
            (username_key, address_hash, now_text),
        )
        owner = connection.execute(
            "SELECT id, email_ciphertext FROM staff WHERE username = ? AND role = 'admin' "
            "AND active = 1 AND email_verified_at IS NOT NULL",
            (payload.username,),
        ).fetchone()
        if not owner:
            owner = connection.execute(
                "SELECT id, email_ciphertext FROM staff WHERE email_hash = ? AND role = 'admin' "
                "AND active = 1 AND email_verified_at IS NOT NULL",
                (_owner_email_hash(payload.username),),
            ).fetchone()
        if owner and owner["email_ciphertext"]:
            recent_codes = connection.execute(
                "SELECT COUNT(*) FROM staff_password_resets WHERE staff_id = ? AND created_at > ?",
                (owner["id"], (now - timedelta(hours=1)).isoformat()),
            ).fetchone()[0]
            if recent_codes < 3:
                reset_email = decrypt_text(owner["email_ciphertext"])
                connection.execute("DELETE FROM staff_password_resets WHERE staff_id = ?", (owner["id"],))
                connection.execute(
                    "INSERT INTO staff_password_resets "
                    "(id, staff_id, code_hash, attempts, expires_at, created_at) "
                    "VALUES (?, ?, ?, 0, ?, ?)",
                    (
                        reset_id,
                        owner["id"],
                        hash_password(code),
                        (now + timedelta(minutes=15)).isoformat(),
                        now_text,
                    ),
                )
    if not reset_email:
        password_hasher.hash(payload.username)
        return {"message": "If an active owner account has a verified email, a code has been sent."}
    try:
        send_owner_account_code(reset_email, code, "password_reset")
    except (OSError, smtplib.SMTPException, RuntimeError) as error:
        logger.exception("Failed to send an owner password reset code.")
        with database.transaction() as connection:
            connection.execute("DELETE FROM staff_password_resets WHERE id = ?", (reset_id,))
        raise HTTPException(status_code=503, detail="The reset email could not be sent. Try again later.") from error
    return {"message": "If an active owner account has a verified email, a code has been sent."}


@app.post("/api/password/reset")
def reset_owner_password(payload: OwnerPasswordResetConfirmRequest) -> dict[str, str]:
    now_text = datetime.now(timezone.utc).isoformat()
    reset_succeeded = False
    reset_username = ""
    lock_clause = " FOR UPDATE" if config.DATABASE_URL else ""
    with database.transaction() as connection:
        owner = connection.execute(
            "SELECT id, username FROM staff WHERE username = ? AND role = 'admin' AND active = 1",
            (payload.username,),
        ).fetchone()
        if not owner:
            owner = connection.execute(
                "SELECT id, username FROM staff WHERE email_hash = ? AND role = 'admin' AND active = 1",
                (_owner_email_hash(payload.username),),
            ).fetchone()
        reset = connection.execute(
            "SELECT id, code_hash, attempts FROM staff_password_resets "
            "WHERE staff_id = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1" + lock_clause,
            (owner["id"], now_text),
        ).fetchone() if owner else None
        if reset and reset["attempts"] < 5 and verify_password(reset["code_hash"], payload.code):
            connection.execute(
                "UPDATE staff SET password_hash = ?, password_reset_required = 0 WHERE id = ?",
                (hash_password(payload.password), owner["id"]),
            )
            connection.execute("DELETE FROM sessions WHERE staff_id = ?", (owner["id"],))
            connection.execute("DELETE FROM staff_password_resets WHERE staff_id = ?", (owner["id"],))
            connection.execute("DELETE FROM staff_email_verifications WHERE staff_id = ?", (owner["id"],))
            database.write_audit(connection, owner["id"], "auth.password_reset", "staff", owner["id"])
            reset_succeeded = True
            reset_username = owner["username"]
        elif reset:
            connection.execute(
                "UPDATE staff_password_resets SET attempts = attempts + 1 WHERE id = ?",
                (reset["id"],),
            )
    if not reset_succeeded:
        raise HTTPException(status_code=400, detail="The reset code is invalid or expired.")
    return {"status": "reset", "username": reset_username}


def due_date_after_one_month(joining_date: date) -> date:
    return add_one_month(joining_date)


def parse_date(value: str, field_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=f"Enter a valid {field_name}.") from error


def amount_to_paise(value: str) -> int:
    try:
        amount = Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as error:
        raise HTTPException(status_code=422, detail="Enter a valid outstanding balance.") from error
    if not amount.is_finite() or amount <= 0 or amount > Decimal("1000000"):
        raise HTTPException(status_code=422, detail="Enter a valid outstanding balance.")
    return int(amount * 100)


def nonnegative_amount_to_paise(value: str, field_name: str) -> int:
    try:
        amount = Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as error:
        raise HTTPException(status_code=422, detail=f"Enter a valid {field_name}.") from error
    if not amount.is_finite() or amount < 0 or amount > Decimal("1000000"):
        raise HTTPException(status_code=422, detail=f"Enter a valid {field_name}.")
    return int(amount * 100)


def rent_to_paise(value: str) -> int:
    try:
        amount = Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as error:
        raise HTTPException(status_code=422, detail="Enter a valid monthly rent.") from error
    if not amount.is_finite() or amount < 0 or amount > Decimal("1000000"):
        raise HTTPException(status_code=422, detail="Enter a valid monthly rent.")
    return int(amount * 100)


def _record_resident_account_entry(
    connection,
    resident_id: str,
    entry_type: Literal["charge", "payment", "refund", "adjustment", "opening_balance"],
    amount_paise: int,
    balance_delta_paise: int,
    effective_date: date,
    created_by: str | None,
    description: str,
    idempotency_key: str | None = None,
    payment_due_date: str | None = None,
) -> bool:
    resident = connection.execute(
        "SELECT resident.id, resident.name_ciphertext, resident.mobile_ciphertext, "
        "resident.bed_number, resident.payment_due_date, room.room_number, floor.floor_number, "
        "hostel.id AS hostel_id FROM residents resident "
        "JOIN rooms room ON room.id = resident.room_id "
        "JOIN floors floor ON floor.id = room.floor_id "
        "JOIN hostels hostel ON hostel.id = floor.hostel_id "
        "WHERE resident.id = ?",
        (resident_id,),
    ).fetchone()
    if not resident:
        raise RuntimeError("Cannot record a resident account entry without an active resident record.")
    cursor = connection.execute(
        "INSERT OR IGNORE INTO resident_account_entries "
        "(id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
        "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
        "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
        "description, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(uuid.uuid4()),
            idempotency_key or str(uuid.uuid4()),
            resident_id,
            resident_id,
            resident["hostel_id"],
            entry_type,
            amount_paise,
            balance_delta_paise,
            effective_date.isoformat(),
            effective_date.strftime("%Y-%m"),
            resident["name_ciphertext"],
            resident["mobile_ciphertext"],
            resident["floor_number"],
            resident["room_number"],
            resident["bed_number"],
            payment_due_date or resident["payment_due_date"],
            description,
            created_by,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return cursor.rowcount == 1


def room_type_charge_or_fallback(
    connection: sqlite3.Connection | database.PostgresConnection,
    hostel_id: str,
    floor_type: str,
    share_count: int,
    ac_type: str,
    fallback_paise: int,
) -> int:
    charge = connection.execute(
        "SELECT monthly_rent_paise FROM room_type_charges "
        "WHERE hostel_id = ? AND floor_type = ? AND share_count = ? AND ac_type = ?",
        (hostel_id, floor_type, share_count, ac_type),
    ).fetchone()
    return charge["monthly_rent_paise"] if charge else fallback_paise


async def read_optional_image(upload: UploadFile | None, label: str) -> tuple[bytes, str] | None:
    if not upload or not upload.filename:
        return None
    if not document_storage_ready():
        raise HTTPException(
            status_code=503,
            detail="Secure document storage is not configured. Contact the administrator.",
        )
    media_type = (upload.content_type or "").lower()
    expected_format = IMAGE_FORMATS.get(media_type)
    if not expected_format:
        raise HTTPException(status_code=422, detail=f"{label} must be a JPEG, PNG, or WebP image.")
    contents = await upload.read(config.MAX_DOCUMENT_BYTES + 1)
    if not contents or len(contents) > config.MAX_DOCUMENT_BYTES:
        raise HTTPException(status_code=413, detail=f"{label} must be 10 MB or smaller.")
    try:
        with Image.open(BytesIO(contents)) as image:
            if image.format != expected_format:
                raise HTTPException(
                    status_code=422,
                    detail=f"{label} is not a valid {media_type.split('/')[-1].upper()} image.",
                )
            width, height = image.size
            if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                raise HTTPException(status_code=422, detail=f"{label} exceeds the supported image dimensions.")
            image.verify()
        with Image.open(BytesIO(contents)) as image:
            image.load()
            normalized = ImageOps.exif_transpose(image)
            if expected_format == "JPEG":
                sanitized = normalized.convert("RGB")
                save_options = {"quality": 88, "optimize": True}
            else:
                has_alpha = "A" in normalized.getbands() or "transparency" in normalized.info
                sanitized = normalized.convert("RGBA" if has_alpha else "RGB")
                save_options = {"optimize": True}
                if expected_format == "WEBP":
                    save_options = {"quality": 85, "method": 4}
            output = BytesIO()
            sanitized.save(output, format=expected_format, **save_options)
            contents = output.getvalue()
    except HTTPException:
        raise
    except (Image.DecompressionBombError, OSError, ValueError, UnidentifiedImageError) as error:
        raise HTTPException(
            status_code=422,
            detail=f"{label} is not a valid {media_type.split('/')[-1].upper()} image.",
        ) from error
    if len(contents) > config.MAX_DOCUMENT_BYTES:
        raise HTTPException(status_code=413, detail=f"{label} must be 10 MB or smaller.")
    return contents, media_type


async def read_optional_aadhaar_document(
    upload: UploadFile | None, label: str
) -> tuple[bytes, str] | None:
    if not upload or not upload.filename or (upload.content_type or "").lower() != "application/pdf":
        return await read_optional_image(upload, label)
    if not document_storage_ready():
        raise HTTPException(
            status_code=503,
            detail="Secure document storage is not configured. Contact the administrator.",
        )
    contents = await upload.read(config.MAX_DOCUMENT_BYTES + 1)
    if not contents or len(contents) > config.MAX_DOCUMENT_BYTES:
        raise HTTPException(status_code=413, detail=f"{label} must be 10 MB or smaller.")
    if b"%PDF-" not in contents[:1024]:
        raise HTTPException(status_code=422, detail=f"{label} is not a valid PDF document.")
    return contents, "application/pdf"


async def read_required_image(upload: UploadFile, label: str) -> tuple[bytes, str]:
    image = await read_optional_image(upload, label)
    if image is None:
        raise HTTPException(status_code=422, detail=f"{label} is required.")
    return image


def serialize_resident(row: sqlite3.Row, documents: list[dict[str, str]]) -> dict[str, object]:
    aadhaar = decrypt_text(row["aadhaar_ciphertext"]) if row["aadhaar_ciphertext"] else ""
    return {
        "id": row["id"],
        "name": decrypt_text(row["name_ciphertext"]),
        "mobile": decrypt_text(row["mobile_ciphertext"]),
        "family_member_name": decrypt_text(row["family_member_name_ciphertext"])
        if row["family_member_name_ciphertext"]
        else "",
        "emergency_contact": decrypt_text(row["emergency_contact_ciphertext"])
        if row["emergency_contact_ciphertext"]
        else "",
        "emergency_contact_relationship": decrypt_text(row["emergency_contact_relationship_ciphertext"])
        if row["emergency_contact_relationship_ciphertext"]
        else "",
        "aadhaar_last4": aadhaar[-4:] if aadhaar else "",
        "aadhaar_is_partial": bool(row["aadhaar_last4_only"]),
        "purpose_of_stay": decrypt_text(row["purpose_of_stay_ciphertext"])
        if row["purpose_of_stay_ciphertext"]
        else "",
        "office_address": decrypt_text(row["office_address_ciphertext"])
        if row["office_address_ciphertext"]
        else "",
        "room_id": row["room_id"],
        "room": row["room_number"],
        "hostel_id": row["hostel_id"],
        "hostel_name": row["hostel_name"],
        "floor_number": row["floor_number"],
        "bed_number": row["bed_number"],
        "joining_date": row["joining_date"],
        "payment_due_date": row["payment_due_date"],
        "payment_status": row["payment_status"],
        "amount_due_paise": row["amount_due_paise"],
        "monthly_rent_paise": row["monthly_rent_paise"]
        if row["monthly_rent_paise"] is not None
        else row["room_monthly_rent_paise"],
        "advance_amount_paise": row["advance_amount_paise"],
        "refundable_amount_paise": row["refundable_amount_paise"],
        "whatsapp_opt_in": bool(row["whatsapp_opt_in"]),
        "terms_accepted_at": row["terms_accepted_at"],
        "checked_out_at": row["checked_out_at"],
        "planned_checkout_date": row["planned_checkout_date"],
        "documents": documents,
    }


def _resident_page(
    connection: sqlite3.Connection | database.PostgresConnection,
    owner_id: str,
    limit: int,
    offset: int,
    total: int | None = None,
    search: str = "",
) -> tuple[list[dict[str, object]], dict[str, int | bool]]:
    search_value = search.strip().casefold()
    resident_query = (
        "SELECT resident.*, room.room_number, room.monthly_rent_paise AS room_monthly_rent_paise, "
        "floor.floor_number, hostel.id AS hostel_id, "
        "hostel.name AS hostel_name, "
        "(SELECT MAX(application.terms_accepted_at) FROM registration_applications application "
        "WHERE application.resident_id = resident.id) AS terms_accepted_at "
        "FROM residents resident "
        "JOIN rooms room ON room.id = resident.room_id "
        "JOIN floors floor ON floor.id = room.floor_id "
        "JOIN hostels hostel ON hostel.id = floor.hostel_id "
        "WHERE resident.checked_out_at IS NULL AND resident.owner_id = ? AND hostel.owner_id = ? "
    )
    parameters = (owner_id, owner_id)

    if search_value:
        rows = connection.execute(
            resident_query + "ORDER BY resident.joining_date DESC, resident.created_at DESC, resident.id DESC",
            parameters,
        ).fetchall()
        rows = [
            row
            for row in rows
            if search_value
            in " ".join(
                (
                    decrypt_text(row["name_ciphertext"]),
                    decrypt_text(row["mobile_ciphertext"]),
                    row["room_number"],
                    row["hostel_name"],
                )
            ).casefold()
        ]
        total = len(rows)
        max_offset = ((total - 1) // limit) * limit if total else 0
        offset = min(offset, max_offset)
        rows = rows[offset : offset + limit]
    else:
        if total is None:
            total = connection.execute(
                "SELECT COUNT(*) FROM residents resident "
                "JOIN rooms room ON room.id = resident.room_id "
                "JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE resident.checked_out_at IS NULL AND resident.owner_id = ? AND hostel.owner_id = ?",
                parameters,
            ).fetchone()[0]

        max_offset = ((total - 1) // limit) * limit if total else 0
        offset = min(offset, max_offset)
        rows = connection.execute(
            resident_query
            + "ORDER BY resident.joining_date DESC, resident.created_at DESC, resident.id DESC "
            + "LIMIT ? OFFSET ?",
            (*parameters, limit, offset),
        ).fetchall()

    documents_by_resident: dict[str, list[dict[str, str]]] = {}
    if rows:
        placeholders = ", ".join("?" for _ in rows)
        document_rows = connection.execute(
            "SELECT id, resident_id, kind, media_type FROM documents "
            f"WHERE resident_id IN ({placeholders}) "
            "ORDER BY CASE kind WHEN 'person_photo' THEN 0 ELSE 1 END",
            tuple(row["id"] for row in rows),
        ).fetchall()
        for document in document_rows:
            documents_by_resident.setdefault(document["resident_id"], []).append(
                {
                    "kind": document["kind"],
                    "media_type": document["media_type"],
                    "url": f"/api/documents/{document['id']}",
                    "preview_url": f"/api/documents/{document['id']}?inline=true",
                }
            )

    return (
        [
            serialize_resident(row, documents_by_resident.get(row["id"], []))
            for row in rows
        ],
        {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_previous": offset > 0,
            "has_next": offset + len(rows) < total,
        },
    )


@app.get("/api/dashboard")
def dashboard(
    request: Request,
    resident_limit: int = Query(default=RESIDENT_PAGE_SIZE, ge=1, le=RESIDENT_PAGE_MAX),
    resident_offset: int = Query(default=0, ge=0),
    resident_search: str = Query(default="", max_length=100),
    activity_type: Literal["join", "exit"] = Query(default="join"),
    activity_limit: int = Query(default=5, ge=1, le=50),
    activity_offset: int = Query(default=0, ge=0),
    staff: dict[str, str] = Depends(current_staff),
) -> dict[str, object]:
    subscription = request.state.subscription if hasattr(request.state, "subscription") else None
    if subscription and not subscription["active"]:
        return {
            "user": {
                "username": staff["username"],
                "role": staff["role"],
                "owner_referral_code": None,
            },
            "summary": {"subscription": subscription},
            "resident_pagination": {
                "limit": resident_limit,
                "offset": 0,
                "total": 0,
                "has_previous": False,
                "has_next": False,
            },
            "hostels": [],
            "room_type_charges": [],
            "rooms": [],
            "residents": [],
            "payments": [],
            "activity": [],
            "activity_pagination": {
                "type": activity_type,
                "limit": activity_limit,
                "offset": 0,
                "total": 0,
                "has_previous": False,
                "has_next": False,
            },
            "bookings": [],
        }
    owner_referral_code = None
    if staff["role"] == "admin":
        with database.transaction() as connection:
            owner_referral_code = database.get_or_create_owner_referral_code(connection, staff["id"])
    with database.read_connection() as connection:
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        month_start = today.replace(day=1)
        next_month_start = add_one_month(month_start)
        payment_totals = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN account_entry.entry_type = 'payment' "
            "THEN account_entry.amount_paise ELSE -account_entry.amount_paise END), 0) "
            "AS received_this_month_paise "
            "FROM resident_account_entries account_entry "
            "JOIN hostels hostel ON hostel.id = account_entry.hostel_id "
            "WHERE hostel.owner_id = ? AND account_entry.entry_type IN ('payment', 'refund') "
            "AND account_entry.effective_date >= ? AND account_entry.effective_date < ?",
            (staff["owner_id"], month_start.isoformat(), next_month_start.isoformat()),
        ).fetchone()
        payment_rows = connection.execute(
            "SELECT entry.resident_id, entry.resident_name_ciphertext, entry.effective_date, entry.entry_type, "
            "entry.room_number, entry.bed_number, entry.amount_paise, hostel.name AS hostel_name "
            "FROM resident_account_entries entry JOIN hostels hostel ON hostel.id = entry.hostel_id "
            "WHERE hostel.owner_id = ? AND entry.entry_type IN ('payment', 'refund') "
            "ORDER BY entry.effective_date DESC, entry.created_at DESC LIMIT 100",
            (staff["owner_id"],),
        ).fetchall()
        occupancy_rows = connection.execute(
            "SELECT resident.room_id, MIN(hostel.id) AS hostel_id, COUNT(*) AS occupied_count, "
            "SUM(1 << (resident.bed_number - 1)) AS occupied_bed_mask, "
            "SUM(CASE WHEN resident.planned_checkout_date IS NOT NULL "
            "THEN 1 << (resident.bed_number - 1) ELSE 0 END) AS vacating_bed_mask, "
            "COALESCE(SUM(resident.amount_due_paise), 0) AS outstanding_paise, "
            "COUNT(CASE WHEN resident.payment_status = 'paid' THEN 1 END) AS paid_count, "
            "COUNT(CASE WHEN resident.payment_status = 'unpaid' THEN 1 END) AS unpaid_count, "
            "COUNT(CASE WHEN resident.payment_status = 'unpaid' AND resident.amount_due_paise > 0 "
            "AND resident.whatsapp_opt_in = 1 THEN 1 END) AS reminder_eligible_count, "
            "COUNT(CASE WHEN resident.whatsapp_opt_in = 1 THEN 1 END) AS opted_in_count "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NULL AND resident.owner_id = ? AND hostel.owner_id = ? "
            "GROUP BY resident.room_id",
            (staff["owner_id"], staff["owner_id"]),
        ).fetchall()
        resident_totals = {
            "active_count": 0,
            "outstanding_paise": 0,
            "paid_count": 0,
            "unpaid_count": 0,
            "reminder_eligible_count": 0,
        }
        occupied_by_room: dict[str, dict[str, int]] = {}
        whatsapp_opt_in_by_hostel: dict[str, int] = {}
        for row in occupancy_rows:
            resident_totals["active_count"] += row["occupied_count"]
            resident_totals["outstanding_paise"] += row["outstanding_paise"]
            resident_totals["paid_count"] += row["paid_count"]
            resident_totals["unpaid_count"] += row["unpaid_count"]
            resident_totals["reminder_eligible_count"] += row["reminder_eligible_count"]
            occupied_by_room[row["room_id"]] = {
                "count": row["occupied_count"],
                "bed_mask": row["occupied_bed_mask"] or 0,
                "vacating_bed_mask": row["vacating_bed_mask"] or 0,
            }
            whatsapp_opt_in_by_hostel[row["hostel_id"]] = (
                whatsapp_opt_in_by_hostel.get(row["hostel_id"], 0) + row["opted_in_count"]
            )
        resident_data, resident_pagination = _resident_page(
            connection,
            staff["owner_id"],
            resident_limit,
            resident_offset,
            resident_totals["active_count"],
            resident_search,
        )
        hostel_rows = connection.execute(
            "SELECT hostel.id, hostel.name, hostel.ac_type, hostel.address_ciphertext, "
            "hostel.location_ciphertext, hostel.owner_mobile_ciphertext, hostel.public_listing, "
            "hostel.latitude, hostel.longitude, "
            "roster.imported_at AS roster_imported_at, COALESCE(roster.import_batch_count, 0) AS roster_import_count "
            "FROM hostels hostel LEFT JOIN ("
            "SELECT hostel_id, MAX(imported_at) AS imported_at, COUNT(*) AS import_batch_count "
            "FROM resident_roster_imports GROUP BY hostel_id) roster ON roster.hostel_id = hostel.id "
            "WHERE hostel.active = 1 AND hostel.owner_id = ? ORDER BY hostel.name COLLATE NOCASE",
            (staff["owner_id"],),
        ).fetchall()
        room_type_charge_rows = connection.execute(
            "SELECT charge.hostel_id, charge.floor_type, charge.share_count, charge.ac_type, "
            "charge.monthly_rent_paise "
            "FROM room_type_charges charge JOIN hostels hostel ON hostel.id = charge.hostel_id "
            "WHERE hostel.active = 1 AND hostel.owner_id = ? "
            "ORDER BY charge.hostel_id, charge.floor_type, charge.share_count, charge.ac_type",
            (staff["owner_id"],),
        ).fetchall()
        floor_rows = connection.execute(
            "SELECT floor.id, floor.hostel_id, floor.floor_number, floor.floor_type FROM floors floor "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE CAST(floor.active AS TEXT) IN ('1', 'true') AND hostel.active = 1 AND hostel.owner_id = ? "
            "ORDER BY floor.floor_number",
            (staff["owner_id"],),
        ).fetchall()
        room_rows = connection.execute(
            "SELECT room.id, room.room_number, room.share_count, room.ac_type, room.monthly_rent_paise, "
            "room.floor_id, floor.floor_number, floor.floor_type, "
            "hostel.id AS hostel_id, hostel.name AS hostel_name "
            "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE room.active = 1 AND CAST(floor.active AS TEXT) IN ('1', 'true') "
            "AND hostel.active = 1 AND hostel.owner_id = ? "
            "ORDER BY hostel.name COLLATE NOCASE, floor.floor_number, room.room_number COLLATE NOCASE",
            (staff["owner_id"],),
        ).fetchall()
        now_text = datetime.now(timezone.utc).isoformat()
        booking_rows = connection.execute(
            "SELECT booking.*, room.room_number, room.share_count, room.monthly_rent_paise, "
            "floor.floor_number, hostel.name AS hostel_name FROM bookings booking "
            "JOIN rooms room ON room.id = booking.room_id_reserved "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE booking.owner_id = ? AND booking.status = 'visit_booked' AND booking.cancelled_at IS NULL "
            "AND booking.reservation_expires_at > ? AND hostel.active = 1 "
            "ORDER BY booking.visit_time, booking.created_at",
            (staff["owner_id"], now_text),
        ).fetchall()
        activity_action = "resident.checkout" if activity_type == "exit" else "resident.checkin"
        activity_count = connection.execute(
            "SELECT COUNT(*) FROM audit_log a JOIN staff actor ON actor.id = a.staff_id "
            "WHERE a.action = ? AND actor.owner_id = ?",
            (activity_action, staff["owner_id"]),
        ).fetchone()[0]
        activity_offset = min(activity_offset, max(0, ((activity_count - 1) // activity_limit) * activity_limit))
        activity_rows = connection.execute(
            "SELECT a.action, a.entity_id, a.details_json, a.created_at, resident.name_ciphertext "
            "FROM audit_log a LEFT JOIN residents resident ON resident.id = a.entity_id "
            "JOIN staff actor ON actor.id = a.staff_id "
            "WHERE a.action = ? AND actor.owner_id = ? "
            "ORDER BY a.created_at DESC LIMIT ? OFFSET ?",
            (activity_action, staff["owner_id"], activity_limit, activity_offset),
        ).fetchall()

    hostels_by_id: dict[str, dict[str, object]] = {
        row["id"]: {
            "id": row["id"],
            "name": row["name"],
            "ac_type": row["ac_type"],
            "address": decrypt_text(row["address_ciphertext"]) if row["address_ciphertext"] else "",
            "location": decrypt_text(row["location_ciphertext"]) if row["location_ciphertext"] else "",
            "owner_mobile": decrypt_text(row["owner_mobile_ciphertext"]) if row["owner_mobile_ciphertext"] else "",
            "public_listing": bool(row["public_listing"]),
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "roster_imported_at": row["roster_imported_at"] or "",
            "roster_import_count": row["roster_import_count"],
            "floors": [],
            "occupied": 0,
        }
        for row in hostel_rows
    }
    floors_by_id: dict[str, dict[str, object]] = {}
    for row in floor_rows:
        floor = {
            "id": row["id"],
            "floor_number": row["floor_number"],
            "floor_type": row["floor_type"],
            "rooms": [],
        }
        floors_by_id[row["id"]] = floor
        hostel = hostels_by_id.get(row["hostel_id"])
        if hostel:
            hostel["floors"].append(floor)
    rooms: list[dict[str, object]] = []
    bookings_by_room: dict[str, sqlite3.Row] = {row["room_id_reserved"]: row for row in booking_rows}
    booking_data = [
        {
            "id": row["id"],
            "student_name": decrypt_text(row["student_name"]) if row["student_name"] else "Enquiry",
            "phone": decrypt_text(row["phone"]),
            "sharing_needed": row["sharing_needed"],
            "budget": row["budget"] / 100 if row["budget"] is not None else None,
            "visit_time": row["visit_time"],
            "reservation_expires_at": row["reservation_expires_at"],
            "room_id": row["room_id_reserved"],
            "room_number": row["room_number"],
            "hostel_id": row["hostel_id"],
            "hostel_name": row["hostel_name"],
            "floor_number": row["floor_number"],
            "monthly_rent_paise": row["monthly_rent_paise"],
        }
        for row in booking_rows
    ]
    for row in room_rows:
        hostel = hostels_by_id.setdefault(
            row["hostel_id"],
            {"id": row["hostel_id"], "name": row["hostel_name"], "floors": [], "occupied": 0},
        )
        floor = floors_by_id.get(row["floor_id"])
        if floor is None:
            floor = {
                "id": row["floor_id"],
                "floor_number": row["floor_number"],
                "floor_type": row["floor_type"],
                "rooms": [],
            }
            floors_by_id[row["floor_id"]] = floor
            hostel["floors"].append(floor)
        occupancy = occupied_by_room.get(
            row["id"],
            {"count": 0, "bed_mask": 0, "vacating_bed_mask": 0},
        )
        occupied_beds = {
            number
            for number in range(1, row["share_count"] + 1)
            if occupancy["bed_mask"] & (1 << (number - 1))
        }
        vacating_beds = {
            number
            for number in range(1, row["share_count"] + 1)
            if occupancy["vacating_bed_mask"] & (1 << (number - 1))
        }
        reservation = bookings_by_room.get(row["id"])
        free_beds = [number for number in range(1, row["share_count"] + 1) if number not in occupied_beds]
        reserved_beds = set(free_beds) if reservation else set()
        room = {
            "id": row["id"],
            "room_number": row["room_number"],
            "share_count": row["share_count"],
            "ac_type": row["ac_type"],
            "monthly_rent_paise": row["monthly_rent_paise"],
            "monthly_rent_paise": row["monthly_rent_paise"],
            "hostel_id": row["hostel_id"],
            "hostel_name": row["hostel_name"],
            "floor_id": row["floor_id"],
            "floor_number": row["floor_number"],
            "floor_type": row["floor_type"],
            "occupied": occupancy["count"],
            "vacating": len(vacating_beds),
            "reserved": reservation is not None,
            "reservation_name": decrypt_text(reservation["student_name"]) if reservation and reservation["student_name"] else "",
            "reservation_visit_time": reservation["visit_time"] if reservation else "",
            "available_beds": len(free_beds) - len(reserved_beds),
            "beds": [
                {
                    "number": number,
                    "occupied": number in occupied_beds,
                    "vacating": number in vacating_beds,
                    "reserved": number in reserved_beds,
                }
                for number in range(1, row["share_count"] + 1)
            ],
        }
        floor["rooms"].append(room)
        rooms.append(room)
        hostel["occupied"] += room["occupied"]
    activity = []
    for row in activity_rows:
        details = json.loads(row["details_json"])
        name = decrypt_text(row["name_ciphertext"]) if row["name_ciphertext"] else "Resident"
        activity.append(
            {
                "type": "exit" if row["action"] == "resident.checkout" else "join",
                "name": name,
                "room": details.get("room_number", details.get("room", "")),
                "hostel_name": details.get("hostel_name", ""),
                "floor_number": details.get("floor_number"),
                "bed_number": details.get("bed_number"),
                "time": row["created_at"],
            }
        )
    payments = [
        {
            "resident_id": row["resident_id"],
            "name": decrypt_text(row["resident_name_ciphertext"]),
            "payment_date": row["effective_date"],
            "entry_type": row["entry_type"],
            "room": row["room_number"],
            "bed_number": row["bed_number"],
            "amount_paise": row["amount_paise"] if row["entry_type"] == "payment" else -row["amount_paise"],
            "hostel_name": row["hostel_name"],
        }
        for row in payment_rows
    ]
    capacity = sum(room["share_count"] for room in rooms)
    return {
        "user": {
            "username": staff["username"],
            "role": staff["role"],
            "owner_referral_code": owner_referral_code,
        },
        "summary": {
            "capacity": capacity,
            "total_hostels": len(hostel_rows),
            "occupied": resident_totals["active_count"],
            "available": sum(room["available_beds"] for room in rooms),
            "total_rooms": len(rooms),
            "rooms_open": sum(room["available_beds"] > 0 for room in rooms),
            "outstanding_paise": resident_totals["outstanding_paise"],
            "paid_count": resident_totals["paid_count"],
            "received_this_month_paise": payment_totals["received_this_month_paise"],
            "unpaid_count": resident_totals["unpaid_count"],
            "reminder_eligible_count": resident_totals["reminder_eligible_count"],
            "whatsapp_opt_in_by_hostel": whatsapp_opt_in_by_hostel,
            "subscription": subscription,
        },
        "resident_pagination": resident_pagination,
        "hostels": list(hostels_by_id.values()),
        "room_type_charges": [dict(row) for row in room_type_charge_rows],
        "rooms": rooms,
        "residents": resident_data,
        "payments": payments,
        "activity": activity,
        "activity_pagination": {
            "type": activity_type,
            "limit": activity_limit,
            "offset": activity_offset,
            "total": activity_count,
            "has_previous": activity_offset > 0,
            "has_next": activity_offset + len(activity_rows) < activity_count,
        },
        "bookings": booking_data,
    }


@app.get("/api/residents")
def list_residents(
    search: str = Query(default="", max_length=100),
    limit: int = Query(default=RESIDENT_PAGE_SIZE, ge=1, le=RESIDENT_PAGE_MAX),
    offset: int = Query(default=0, ge=0),
    staff: dict[str, str] = Depends(current_staff),
) -> dict[str, object]:
    with database.read_connection() as connection:
        residents, pagination = _resident_page(
            connection,
            staff["owner_id"],
            limit,
            offset,
            search=search,
        )
        return {"residents": residents, "pagination": pagination}


@app.get("/api/residents/checked-out")
def list_checked_out_residents(
    search: str = Query(default="", max_length=100),
    limit: int = Query(default=RESIDENT_PAGE_SIZE, ge=1, le=RESIDENT_PAGE_MAX),
    offset: int = Query(default=0, ge=0),
    staff: dict[str, str] = Depends(current_staff),
) -> dict[str, object]:
    search_value = search.strip().lower()
    with database.read_connection() as connection:
        rows = connection.execute(
            "SELECT resident.*, room.room_number, room.monthly_rent_paise AS room_monthly_rent_paise, "
            "floor.floor_number, hostel.id AS hostel_id, "
            "hostel.name AS hostel_name, "
            "(SELECT MAX(application.terms_accepted_at) FROM registration_applications application "
            "WHERE application.resident_id = resident.id) AS terms_accepted_at "
            "FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NOT NULL "
            "AND resident.owner_id = ? AND hostel.owner_id = ? "
            "ORDER BY resident.checked_out_at DESC, resident.created_at DESC, resident.id DESC",
            (staff["owner_id"], staff["owner_id"]),
        ).fetchall()
        documents_by_resident: dict[str, list[dict[str, str]]] = {}
        if rows:
            placeholders = ", ".join("?" for _ in rows)
            document_rows = connection.execute(
                "SELECT id, resident_id, kind, media_type FROM documents "
                f"WHERE resident_id IN ({placeholders}) "
                "ORDER BY CASE kind WHEN 'person_photo' THEN 0 ELSE 1 END",
                tuple(row["id"] for row in rows),
            ).fetchall()
            for document in document_rows:
                documents_by_resident.setdefault(document["resident_id"], []).append(
                    {
                        "kind": document["kind"],
                        "media_type": document["media_type"],
                        "url": f"/api/documents/{document['id']}",
                        "preview_url": f"/api/documents/{document['id']}?inline=true",
                    }
                )

    matches = []
    for row in rows:
        resident = serialize_resident(row, documents_by_resident.get(row["id"], []))
        if not search_value:
            matches.append(resident)
            continue
        searchable = " ".join(
            str(resident[field]).lower()
            for field in ("name", "mobile", "room", "hostel_name")
        )
        if search_value in searchable:
            matches.append(resident)

    total = len(matches)
    max_offset = ((total - 1) // limit) * limit if total else 0
    offset = min(offset, max_offset)
    residents = matches[offset:offset + limit]
    pagination = {
        "limit": limit,
        "offset": offset,
        "total": total,
        "has_previous": offset > 0,
        "has_next": offset + len(residents) < total,
    }
    return {"residents": residents, "pagination": pagination}


@app.get("/api/residents/{resident_id}")
def resident_details(
    resident_id: str,
    staff: dict[str, str] = Depends(current_staff),
) -> dict[str, object]:
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT resident.*, room.room_number, room.monthly_rent_paise AS room_monthly_rent_paise, "
            "floor.floor_number, hostel.id AS hostel_id, "
            "hostel.name AS hostel_name, "
            "(SELECT MAX(application.terms_accepted_at) FROM registration_applications application "
            "WHERE application.resident_id = resident.id) AS terms_accepted_at "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Resident not found.")
        document_rows = connection.execute(
            "SELECT id, kind, media_type FROM documents WHERE resident_id = ? "
            "ORDER BY CASE kind WHEN 'person_photo' THEN 0 ELSE 1 END",
            (resident_id,),
        ).fetchall()
        account_totals = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN entry_type = 'payment' THEN amount_paise "
            "WHEN entry_type = 'refund' THEN -amount_paise ELSE 0 END), 0) AS net_received_paise "
            "FROM resident_account_entries WHERE resident_ref = ?",
            (resident_id,),
        ).fetchone()
        database.write_audit(
            connection,
            staff["id"],
            "resident.details_view",
            "resident",
            resident_id,
            {},
        )

    documents = [
        {
            "kind": document["kind"],
            "media_type": document["media_type"],
            "url": f"/api/documents/{document['id']}",
            "preview_url": f"/api/documents/{document['id']}?inline=true",
        }
        for document in document_rows
    ]
    details = serialize_resident(row, documents)
    details["email"] = decrypt_text(row["resident_email_ciphertext"]) if row["resident_email_ciphertext"] else ""
    details["aadhaar"] = (
        decrypt_text(row["aadhaar_ciphertext"])
        if row["aadhaar_ciphertext"] and not row["aadhaar_last4_only"]
        else ""
    )
    details["net_received_paise"] = max(0, int(account_totals["net_received_paise"]))
    return details


@app.patch("/api/residents/{resident_id}/profile")
def update_resident_profile(
    resident_id: str,
    payload: ResidentProfileRequest,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, bool]:
    emergency_contact = payload.emergency_contact.strip()
    emergency_contact_relationship = payload.emergency_contact_relationship.strip()
    family_member_name = payload.family_member_name.strip()
    if bool(emergency_contact) != bool(emergency_contact_relationship) or (
        family_member_name and not emergency_contact
    ):
        raise HTTPException(
            status_code=422,
            detail="Enter the family member contact number and relationship together; a name is optional.",
        )
    normalized_emergency_contact = _normalize_phone(emergency_contact) if emergency_contact else ""
    purpose_of_stay = _validated_purpose_of_stay(
        payload.purpose_of_stay.strip(),
        payload.purpose_other.strip(),
    )
    office_address = payload.office_address.strip()

    updates: dict[str, object] = {
        "emergency_contact_ciphertext": encrypt_text(normalized_emergency_contact)
        if normalized_emergency_contact
        else None,
        "emergency_contact_relationship_ciphertext": encrypt_text(emergency_contact_relationship)
        if emergency_contact_relationship
        else None,
        "purpose_of_stay_ciphertext": encrypt_text(purpose_of_stay) if purpose_of_stay else None,
        "office_address_ciphertext": encrypt_text(office_address) if office_address else None,
    }
    updated_fields = [
        "emergency_contact",
        "emergency_contact_relationship",
        "purpose_of_stay",
        "office_address",
    ]
    if "family_member_name" in payload.model_fields_set:
        updates["family_member_name_ciphertext"] = encrypt_text(family_member_name) if family_member_name else None
        updated_fields.append("family_member_name")
    resident_email_hash = None
    if "email" in payload.model_fields_set:
        resident_email = payload.email.strip()
        resident_email_hash = _resident_email_hash(resident_email) if resident_email else None
        updates["resident_email_ciphertext"] = encrypt_text(resident_email) if resident_email else None
        updates["resident_email_hash"] = resident_email_hash
        updated_fields.append("resident_email")
    if "aadhaar" in payload.model_fields_set:
        normalized_aadhaar = re.sub(r"\s", "", payload.aadhaar or "")
        if normalized_aadhaar and not re.fullmatch(r"[0-9]{12}", normalized_aadhaar):
            raise HTTPException(status_code=422, detail="Aadhaar must contain 12 digits.")
        updates["aadhaar_ciphertext"] = encrypt_text(normalized_aadhaar) if normalized_aadhaar else None
        updates["aadhaar_last4_only"] = 0
        updated_fields.append("aadhaar")

    with database.transaction() as connection:
        resident = connection.execute(
            "SELECT resident.id, resident.resident_email_hash FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not resident:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        if "email" in payload.model_fields_set and resident["resident_email_hash"] != resident_email_hash:
            connection.execute(
                "UPDATE resident_login_challenges SET consumed_at = ? "
                "WHERE resident_id = ? AND consumed_at IS NULL",
                (datetime.now(timezone.utc).isoformat(), resident_id),
            )
            updates["password_hash"] = None
            connection.execute(
                "DELETE FROM resident_login_sessions WHERE resident_id = ?",
                (resident_id,),
            )
        assignments = ", ".join(f"{column} = ?" for column in updates)
        try:
            connection.execute(
                f"UPDATE residents SET {assignments} WHERE id = ?",
                (*updates.values(), resident_id),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409,
                detail="That email address is already linked to another active resident.",
            ) from error
        database.write_audit(
            connection,
            staff["id"],
            "resident.profile_update",
            "resident",
            resident_id,
            {"updated_fields": updated_fields},
        )
    return {"ok": True}


@app.put("/api/hostels/{hostel_id}/room-charges")
def update_hostel_room_charges(
    hostel_id: str,
    payload: RoomTypeChargesRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    saved_charges = []
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id, ac_type FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        seen_charge_keys: set[tuple[str, int, str]] = set()
        for charge in payload.charges:
            ac_type = charge.ac_type or ("ac" if hostel["ac_type"] == "ac" else "non_ac")
            charge_key = (charge.floor_type, charge.share_count, ac_type)
            if charge_key in seen_charge_keys:
                raise HTTPException(
                    status_code=422,
                    detail="Each floor, sharing and AC type combination can only be listed once.",
                )
            seen_charge_keys.add(charge_key)
            if hostel["ac_type"] == "ac" and ac_type != "ac":
                raise HTTPException(status_code=422, detail="This hostel only supports AC rooms.")
            rent_paise = rent_to_paise(str(charge.monthly_rent))
            connection.execute(
                "INSERT INTO room_type_charges "
                "(hostel_id, floor_type, share_count, ac_type, monthly_rent_paise, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (hostel_id, floor_type, share_count, ac_type) DO UPDATE SET "
                "monthly_rent_paise = excluded.monthly_rent_paise, updated_at = excluded.updated_at",
                (hostel_id, charge.floor_type, charge.share_count, ac_type, rent_paise, now),
            )
            connection.execute(
                "UPDATE rooms SET monthly_rent_paise = ? WHERE share_count = ? AND active = 1 "
                "AND ac_type = ? AND floor_id IN "
                "(SELECT id FROM floors WHERE hostel_id = ? AND floor_type = ?)",
                (rent_paise, charge.share_count, ac_type, hostel_id, charge.floor_type),
            )
            saved_charges.append(
                {
                    "floor_type": charge.floor_type,
                    "share_count": charge.share_count,
                    "ac_type": ac_type,
                    "monthly_rent_paise": rent_paise,
                }
            )
        database.write_audit(
            connection,
            staff["id"],
            "room_type_charges.update",
            "hostel",
            hostel_id,
            {"charges": saved_charges},
        )
    return {"hostel_id": hostel_id, "charges": saved_charges}


def _shift_calendar_month(value: date, months: int) -> date:
    target_month_index = value.year * 12 + value.month - 1 + months
    target_year, target_month_index = divmod(target_month_index, 12)
    target_month = target_month_index + 1
    return date(target_year, target_month, min(value.day, monthrange(target_year, target_month)[1]))


def _client_tenure_label(registered_on: date, today: date) -> str:
    elapsed_months = (today.year - registered_on.year) * 12 + today.month - registered_on.month
    if elapsed_months > 0 and _shift_calendar_month(registered_on, elapsed_months) > today:
        elapsed_months -= 1
    if elapsed_months <= 0:
        return "0.0"
    return f"{(elapsed_months - 1) // 12}.{(elapsed_months - 1) % 12 + 1}"


def _timestamp_local_date(value: str) -> date:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(ZoneInfo("Asia/Kolkata")).date()


@app.post("/api/platform/referral-codes", status_code=201)
def create_marketing_referral_code(
    payload: MarketingReferralCodeRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    code_id = str(uuid.uuid4())
    with database.transaction() as connection:
        code = payload.code or _new_marketing_referral_code(connection)
        try:
            connection.execute(
                "INSERT INTO marketing_referral_codes "
                "(id, code, influencer_name, active, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?, ?)",
                (code_id, code, payload.influencer_name, account["id"], now, now),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="That referral code is already in use.") from error
        database.write_audit(
            connection,
            None,
            "marketing.referral_code_created",
            "marketing_referral_code",
            code_id,
            {"code": code, "influencer_name": payload.influencer_name, "created_by": account["username"]},
        )
    return {
        "id": code_id,
        "code": code,
        "influencer_name": payload.influencer_name,
        "active": True,
        "signup_count": 0,
    }


@app.patch("/api/platform/referral-codes/{code_id}")
def update_marketing_referral_code(
    code_id: str,
    payload: MarketingReferralCodeRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        existing = connection.execute(
            "SELECT id FROM marketing_referral_codes WHERE id = ?",
            (code_id,),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Referral code not found.")
        try:
            connection.execute(
                "UPDATE marketing_referral_codes SET influencer_name = ?, updated_at = ? WHERE id = ?",
                (payload.influencer_name, now, code_id),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="That referral code is already in use.") from error
        database.write_audit(
            connection,
            None,
            "marketing.referral_code_updated",
            "marketing_referral_code",
            code_id,
            {"influencer_name": payload.influencer_name, "updated_by": account["username"]},
        )
        code = connection.execute(
            "SELECT code, influencer_name, active FROM marketing_referral_codes WHERE id = ?",
            (code_id,),
        ).fetchone()
        signup_count = connection.execute(
            "SELECT COUNT(*) FROM staff WHERE marketing_referral_code_id = ?",
            (code_id,),
        ).fetchone()[0]
    return {
        "id": code_id,
        "code": code["code"],
        "influencer_name": code["influencer_name"],
        "active": bool(code["active"]),
        "signup_count": signup_count,
    }


@app.post("/api/platform/referral-codes/{code_id}/deactivate")
def deactivate_marketing_referral_code(
    code_id: str,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, bool]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        updated = connection.execute(
            "UPDATE marketing_referral_codes SET active = 0, updated_at = ? WHERE id = ? AND active = 1",
            (now, code_id),
        )
        if updated.rowcount == 0:
            raise HTTPException(status_code=404, detail="Active referral code not found.")
        database.write_audit(
            connection,
            None,
            "marketing.referral_code_deactivated",
            "marketing_referral_code",
            code_id,
            {"updated_by": account["username"]},
        )
    return {"ok": True}


@app.delete("/api/platform/owners/{owner_id}")
def delete_platform_owner(
    owner_id: str,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    document_paths: list[str] = []
    deleted_counts = {"hostels": 0, "residents": 0, "staff": 0}
    with database.transaction() as connection:
        owner = connection.execute(
            "SELECT id, username FROM staff WHERE id = ? AND role = 'admin'",
            (owner_id,),
        ).fetchone()
        if not owner:
            raise HTTPException(status_code=404, detail="Hostel owner not found.")

        hostel_ids = [
            row["id"]
            for row in connection.execute(
                "SELECT id FROM hostels WHERE owner_id = ?",
                (owner_id,),
            ).fetchall()
        ]
        document_paths = [
            row["encrypted_path"]
            for row in connection.execute(
                "SELECT document.encrypted_path FROM documents document "
                "JOIN residents resident ON resident.id = document.resident_id "
                "JOIN rooms room ON room.id = resident.room_id "
                "JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE hostel.owner_id = ?",
                (owner_id,),
            ).fetchall()
        ]
        document_paths.extend(
            row["encrypted_path"]
            for row in connection.execute(
                "SELECT photo.encrypted_path FROM resident_complaint_photos photo "
                "JOIN resident_complaints complaint ON complaint.id = photo.complaint_id "
                "JOIN hostels hostel ON hostel.id = complaint.hostel_id "
                "WHERE hostel.owner_id = ?",
                (owner_id,),
            ).fetchall()
        )
        document_paths.extend(
            row["encrypted_path"]
            for row in connection.execute(
                "SELECT photo.encrypted_path FROM hostel_photos photo "
                "JOIN hostels hostel ON hostel.id = photo.hostel_id "
                "WHERE hostel.owner_id = ?",
                (owner_id,),
            ).fetchall()
        )
        for application in connection.execute(
            "SELECT application.person_photo_path, application.aadhaar_photo_path "
            "FROM registration_applications application "
            "JOIN hostels hostel ON hostel.id = application.hostel_id "
            "WHERE hostel.owner_id = ?",
            (owner_id,),
        ).fetchall():
            document_paths.extend(
                path
                for path in (
                    application["person_photo_path"],
                    application["aadhaar_photo_path"],
                )
                if path
            )
        resident_ids = [
            row["id"]
            for row in connection.execute(
                "SELECT resident.id FROM residents resident "
                "JOIN rooms room ON room.id = resident.room_id "
                "JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE hostel.owner_id = ?",
                (owner_id,),
            ).fetchall()
        ]

        connection.execute(
            "DELETE FROM registration_applications WHERE hostel_id IN "
            "(SELECT id FROM hostels WHERE owner_id = ?)",
            (owner_id,),
        )
        connection.execute(
            "DELETE FROM registration_invites WHERE hostel_id IN "
            "(SELECT id FROM hostels WHERE owner_id = ?)",
            (owner_id,),
        )
        connection.execute(
            "DELETE FROM bookings WHERE owner_id = ? OR hostel_id IN "
            "(SELECT id FROM hostels WHERE owner_id = ?)",
            (owner_id, owner_id),
        )
        connection.execute(
            "DELETE FROM resident_roster_imports WHERE hostel_id IN "
            "(SELECT id FROM hostels WHERE owner_id = ?)",
            (owner_id,),
        )
        connection.execute(
            "DELETE FROM resident_account_entries WHERE hostel_id IN "
            "(SELECT id FROM hostels WHERE owner_id = ?)",
            (owner_id,),
        )
        connection.execute(
            "DELETE FROM documents WHERE resident_id IN "
            "(SELECT resident.id FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE hostel.owner_id = ?)",
            (owner_id,),
        )
        connection.execute(
            "DELETE FROM residents WHERE id IN "
            "(SELECT resident.id FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE hostel.owner_id = ?)",
            (owner_id,),
        )
        connection.execute("DELETE FROM subscription_payments WHERE owner_id = ?", (owner_id,))
        connection.execute("DELETE FROM hostels WHERE owner_id = ?", (owner_id,))
        connection.execute(
            "UPDATE staff SET referred_by_owner_id = NULL WHERE referred_by_owner_id = ?",
            (owner_id,),
        )
        deleted_counts["staff"] = connection.execute(
            "DELETE FROM staff WHERE owner_id = ?",
            (owner_id,),
        ).rowcount
        deleted_counts["hostels"] = len(hostel_ids)
        deleted_counts["residents"] = len(resident_ids)
        database.write_audit(
            connection,
            None,
            "platform.owner_deleted",
            "staff",
            owner_id,
            {
                "owner_username": owner["username"],
                "hostels_deleted": deleted_counts["hostels"],
                "residents_deleted": deleted_counts["residents"],
                "staff_deleted": deleted_counts["staff"],
                "deleted_by": account["username"],
            },
        )

    for document_path in document_paths:
        try:
            remove_encrypted_document(document_path)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
            logger.exception("Failed to remove a document while deleting owner %s.", owner_id)
            raise HTTPException(
                status_code=503,
                detail="The owner account was deleted, but one or more stored documents could not be removed.",
            ) from error

    return {
        "ok": True,
        "owner_id": owner_id,
        "deleted": deleted_counts,
    }


@app.get("/api/platform/dashboard")
def platform_dashboard(account: dict[str, str] = Depends(current_platform_user)) -> dict[str, object]:
    with database.read_connection() as connection:
        summary = connection.execute(
            "SELECT (SELECT COUNT(DISTINCT owner_id) FROM hostels WHERE active = 1) AS total_clients, "
            "(SELECT COUNT(*) FROM subscription_payments WHERE status = 'received') AS subscription_received_count, "
            "(SELECT COALESCE(SUM(amount_paise), 0) FROM subscription_payments WHERE status = 'received') "
            "AS subscription_received_paise, "
            "(SELECT COUNT(*) FROM subscription_payments WHERE status = 'pending') AS subscription_pending_count, "
            "(SELECT COALESCE(SUM(amount_paise), 0) FROM subscription_payments WHERE status = 'pending') "
            "AS subscription_pending_paise"
        ).fetchone()
        client_rows = connection.execute(
            "SELECT owner.id AS owner_id, owner.username AS owner_username, "
            "owner.client_name_ciphertext, owner.email_ciphertext, owner.created_at AS registered_at, "
            "owner.subscription_required, owner.trial_started_at, "
            "recent_login.last_login_at, hostel.id AS hostel_id, "
            "hostel.name AS hostel_name, hostel.location_ciphertext, hostel.owner_mobile_ciphertext "
            "FROM hostels hostel JOIN staff owner ON owner.id = hostel.owner_id "
            "LEFT JOIN (SELECT staff_id, MAX(created_at) AS last_login_at FROM audit_log "
            "WHERE action = 'auth.login' GROUP BY staff_id) recent_login ON recent_login.staff_id = owner.id "
            "WHERE hostel.active = 1 ORDER BY owner.username COLLATE NOCASE, hostel.name COLLATE NOCASE"
        ).fetchall()
        owner_rows = connection.execute(
            "SELECT owner.id AS owner_id, owner.username AS owner_username, owner.client_name_ciphertext "
            "FROM staff owner "
            "WHERE owner.role = 'admin' AND owner.active = 1 AND EXISTS "
            "(SELECT 1 FROM hostels hostel WHERE hostel.owner_id = owner.id AND hostel.active = 1) "
            "ORDER BY owner.username COLLATE NOCASE"
        ).fetchall()
        subscription_rows = connection.execute(
            "SELECT subscription.id, subscription.owner_id, owner.username AS owner_username, "
            "owner.client_name_ciphertext, "
            "subscription.billing_period, subscription.amount_paise, subscription.due_date, subscription.status, "
            "subscription.received_at FROM subscription_payments subscription "
            "JOIN staff owner ON owner.id = subscription.owner_id "
            "ORDER BY CASE subscription.status WHEN 'pending' THEN 0 ELSE 1 END, "
            "subscription.due_date, owner.username COLLATE NOCASE"
        ).fetchall()
        layout_rows = connection.execute(
            "SELECT hostel.id AS hostel_id, hostel.name AS hostel_name, hostel.ac_type, "
            "hostel.address_ciphertext, hostel.location_ciphertext, hostel.owner_mobile_ciphertext, "
            "floor.id AS floor_id, floor.floor_number, floor.floor_type, "
            "room.id AS room_id, room.room_number, room.share_count, room.ac_type, room.monthly_rent_paise "
            "FROM hostels hostel LEFT JOIN floors floor ON floor.hostel_id = hostel.id "
            "AND CAST(floor.active AS TEXT) IN ('1', 'true') "
            "LEFT JOIN rooms room ON room.floor_id = floor.id AND room.active = 1 "
            "WHERE hostel.active = 1 ORDER BY hostel.name COLLATE NOCASE, floor.floor_number, room.room_number COLLATE NOCASE"
        ).fetchall()
        room_type_charge_rows = connection.execute(
            "SELECT charge.hostel_id, charge.floor_type, charge.share_count, charge.ac_type, "
            "charge.monthly_rent_paise FROM room_type_charges charge "
            "JOIN hostels hostel ON hostel.id = charge.hostel_id "
            "WHERE hostel.active = 1 "
            "ORDER BY charge.hostel_id, charge.floor_type, charge.share_count, charge.ac_type"
        ).fetchall()
        marketing_referral_rows = connection.execute(
            "SELECT referral.id, referral.code, referral.influencer_name, referral.active, "
            "referral.created_at "
            "FROM marketing_referral_codes referral "
            "ORDER BY referral.active DESC, referral.created_at DESC"
        ).fetchall()
        marketing_referral_join_rows = connection.execute(
            "SELECT referral.id AS referral_id, owner.id AS owner_id, "
            "owner.username AS owner_username, owner.client_name_ciphertext, owner.email_ciphertext, "
            "owner.created_at AS registered_at, hostel.id AS hostel_id, hostel.name AS hostel_name, "
            "hostel.address_ciphertext, hostel.location_ciphertext, hostel.owner_mobile_ciphertext "
            "FROM marketing_referral_codes referral "
            "JOIN staff owner ON owner.marketing_referral_code_id = referral.id "
            "LEFT JOIN hostels hostel ON hostel.owner_id = owner.id AND hostel.active = 1 "
            "WHERE owner.role = 'admin' AND owner.active = 1 AND owner.email_verified_at IS NOT NULL "
            "ORDER BY owner.created_at DESC, hostel.name COLLATE NOCASE"
        ).fetchall()

    hostels_by_id: dict[str, dict[str, object]] = {}
    floors_by_id: dict[str, dict[str, object]] = {}
    for row in layout_rows:
        hostel = hostels_by_id.setdefault(
            row["hostel_id"],
            {
                "id": row["hostel_id"],
                "name": row["hostel_name"],
                "ac_type": row["ac_type"],
                "address": decrypt_text(row["address_ciphertext"]) if row["address_ciphertext"] else "",
                "location": decrypt_text(row["location_ciphertext"]) if row["location_ciphertext"] else "",
                "owner_mobile": decrypt_text(row["owner_mobile_ciphertext"]) if row["owner_mobile_ciphertext"] else "",
                "floors": [],
            },
        )
        if not row["floor_id"]:
            continue
        floor = floors_by_id.get(row["floor_id"])
        if floor is None:
            floor = {
                "id": row["floor_id"],
                "floor_number": row["floor_number"],
                "floor_type": row["floor_type"],
                "rooms": [],
            }
            floors_by_id[row["floor_id"]] = floor
            hostel["floors"].append(floor)
        if row["room_id"]:
            floor["rooms"].append(
                {
                    "id": row["room_id"],
                    "room_number": row["room_number"],
                    "share_count": row["share_count"],
                    "floor_type": row["floor_type"],
                    "ac_type": row["ac_type"],
                    "monthly_rent_paise": row["monthly_rent_paise"],
                    "occupied": 0,
                }
            )
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    inactive_before = _shift_calendar_month(today, -2)
    clients = []
    for row in client_rows:
        registered_on = _timestamp_local_date(row["registered_at"])
        last_used_on = _timestamp_local_date(row["last_login_at"]) if row["last_login_at"] else registered_on
        subscription = _subscription_status(
            row["owner_id"],
            bool(row["subscription_required"]),
            row["trial_started_at"],
        )
        clients.append(
            {
                "owner_id": row["owner_id"],
                "owner_username": row["owner_username"],
                "client_name": decrypt_text(row["client_name_ciphertext"])
                if row["client_name_ciphertext"]
                else row["owner_username"],
                "owner_email": decrypt_text(row["email_ciphertext"]) if row["email_ciphertext"] else "",
                "hostel_id": row["hostel_id"],
                "hostel_name": row["hostel_name"],
                "location": decrypt_text(row["location_ciphertext"]) if row["location_ciphertext"] else "",
                "owner_mobile": decrypt_text(row["owner_mobile_ciphertext"])
                if row["owner_mobile_ciphertext"]
                else "",
                "registered_on": registered_on.isoformat(),
                "age": _client_tenure_label(registered_on, today),
                "status": "inactive" if last_used_on < inactive_before else "active",
                "subscription_status": subscription["status"],
                "subscription_active": subscription["active"],
                "trial_ends_at": subscription["trial_ends_at"],
            }
        )
    referral_joinings: dict[str, dict[str, object]] = {}
    for row in marketing_referral_join_rows:
        owner = referral_joinings.setdefault(
            row["referral_id"],
            {
                "owner_id": row["owner_id"],
                "owner_name": decrypt_text(row["client_name_ciphertext"])
                if row["client_name_ciphertext"]
                else row["owner_username"],
                "owner_email": decrypt_text(row["email_ciphertext"]) if row["email_ciphertext"] else "",
                "registered_on": _timestamp_local_date(row["registered_at"]).isoformat(),
                "hostels": [],
            },
        )
        if row["hostel_id"]:
            owner["hostels"].append(
                {
                    "hostel_id": row["hostel_id"],
                    "hostel_name": row["hostel_name"],
                    "address": decrypt_text(row["address_ciphertext"])
                    if row["address_ciphertext"]
                    else "",
                    "location": decrypt_text(row["location_ciphertext"])
                    if row["location_ciphertext"]
                    else "",
                    "owner_mobile": decrypt_text(row["owner_mobile_ciphertext"])
                    if row["owner_mobile_ciphertext"]
                    else "",
                }
            )

    referral_joinings_by_code: dict[str, list[dict[str, object]]] = {}
    for row in marketing_referral_join_rows:
        referral_joinings_by_code.setdefault(row["referral_id"], [])
        if not any(
            joining["owner_id"] == row["owner_id"]
            for joining in referral_joinings_by_code[row["referral_id"]]
        ):
            referral_joinings_by_code[row["referral_id"]].append(
                referral_joinings[row["referral_id"]]
            )

    return {
        "user": account,
        "summary": dict(summary),
        "clients": clients,
        "owners": [
            {
                "owner_id": row["owner_id"],
                "owner_username": row["owner_username"],
                "client_name": decrypt_text(row["client_name_ciphertext"])
                if row["client_name_ciphertext"]
                else row["owner_username"],
            }
            for row in owner_rows
        ],
        "subscriptions": [
            {
                **dict(row),
                "client_name": decrypt_text(row["client_name_ciphertext"])
                if row["client_name_ciphertext"]
                else row["owner_username"],
            }
            for row in subscription_rows
        ],
        "marketing_referral_codes": [
            {
                "id": row["id"],
                "code": row["code"],
                "influencer_name": row["influencer_name"],
                "active": bool(row["active"]),
                "signup_count": len(referral_joinings_by_code.get(row["id"], [])),
                "joinings": referral_joinings_by_code.get(row["id"], []),
                "created_at": row["created_at"],
            }
            for row in marketing_referral_rows
        ],
        "hostels": list(hostels_by_id.values()),
        "room_type_charges": [dict(row) for row in room_type_charge_rows],
    }


@app.post("/api/platform/subscriptions", status_code=201)
def create_subscription_payment(
    payload: PlatformSubscriptionRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    owner_id = payload.owner_id.strip()
    amount_paise = amount_to_paise(str(payload.amount))
    if amount_paise != SUBSCRIPTION_MONTHLY_PRICE_PAISE:
        raise HTTPException(status_code=422, detail="The monthly subscription amount must be ₹500.")
    subscription_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        owner = connection.execute(
            "SELECT id FROM staff WHERE id = ? AND role = 'admin' AND active = 1",
            (owner_id,),
        ).fetchone()
        if not owner:
            raise HTTPException(status_code=404, detail="Active hostel owner not found.")
        try:
            connection.execute(
                "INSERT INTO subscription_payments (id, owner_id, billing_period, amount_paise, due_date, status, "
                "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (
                    subscription_id,
                    owner_id,
                    payload.billing_period,
                    amount_paise,
                    payload.due_date.isoformat(),
                    account["id"],
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="A subscription payment already exists for this client and period.") from error
        database.write_audit(
            connection,
            None,
            "subscription.pending",
            "subscription_payment",
            subscription_id,
            {
                "owner_id": owner_id,
                "billing_period": payload.billing_period,
                "amount_paise": amount_paise,
                "due_date": payload.due_date.isoformat(),
                "created_by": account["username"],
            },
        )
    return {
        "id": subscription_id,
        "owner_id": owner_id,
        "billing_period": payload.billing_period,
        "amount_paise": amount_paise,
        "due_date": payload.due_date.isoformat(),
        "status": "pending",
    }


@app.patch("/api/platform/subscriptions/{subscription_id}/received")
def mark_subscription_received(
    subscription_id: str,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, str]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        subscription = connection.execute(
            "SELECT id, owner_id, status FROM subscription_payments WHERE id = ?",
            (subscription_id,),
        ).fetchone()
        if not subscription:
            raise HTTPException(status_code=404, detail="Subscription payment not found.")
        if subscription["status"] == "pending":
            connection.execute(
                "UPDATE subscription_payments SET status = 'received', received_at = ?, received_by = ?, updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (now, account["id"], now, subscription_id),
            )
            database.write_audit(
                connection,
                None,
                "subscription.received",
                "subscription_payment",
                subscription_id,
                {"owner_id": subscription["owner_id"], "received_by": account["username"]},
            )
    return {"id": subscription_id, "status": "received"}


@app.post("/api/platform/clients", status_code=201)
def create_platform_client(
    payload: PlatformClientRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, str]:
    owner_id = str(uuid.uuid4())
    hostel_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    client_name = payload.client_name.strip()
    owner_username = payload.owner_username.strip()
    owner_email = payload.owner_email
    hostel_name = payload.hostel_name.strip()
    hostel_address = payload.hostel_address.strip()
    location = payload.location.strip() if payload.location else ""
    owner_mobile = _normalize_phone(payload.owner_mobile)
    if not client_name:
        raise HTTPException(status_code=422, detail="Enter the client name.")
    if not hostel_name:
        raise HTTPException(status_code=422, detail="Enter a hostel name.")
    try:
        with database.transaction() as connection:
            owner_referral_code = database.new_owner_referral_code(connection)
            connection.execute(
                "INSERT INTO staff "
                "(id, owner_id, username, client_name_ciphertext, email_ciphertext, email_hash, "
                "owner_referral_code, password_reset_required, subscription_required, trial_started_at, "
                "password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, 'admin', ?)",
                (
                    owner_id,
                    owner_id,
                    owner_username,
                    encrypt_text(client_name),
                    encrypt_text(owner_email),
                    _owner_email_hash(owner_email),
                    owner_referral_code,
                    now,
                    hash_password(payload.password),
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO hostels (id, owner_id, name, address_ciphertext, location_ciphertext, "
                "owner_mobile_ciphertext, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    hostel_id,
                    owner_id,
                    hostel_name,
                    encrypt_text(hostel_address),
                    encrypt_text(location) if location else None,
                    encrypt_text(owner_mobile),
                    owner_id,
                    now,
                ),
            )
            database.write_audit(
                connection,
                None,
                "platform.client_create",
                "hostel",
                hostel_id,
                {
                    "owner_username": owner_username,
                    "hostel_name": hostel_name,
                    "created_by": account["username"],
                },
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That owner username or hostel name is already in use.") from error
    return {
        "owner_id": owner_id,
        "owner_username": owner_username,
        "client_name": client_name,
        "hostel_id": hostel_id,
        "hostel_name": hostel_name,
        "owner_referral_code": owner_referral_code,
    }


@app.put("/api/platform/hostels/{hostel_id}/setup")
def update_platform_hostel_setup(
    hostel_id: str,
    payload: PlatformHostelSetupRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    floor_types = []
    if "basement" in payload.floor_types:
        floor_types.append("basement")
    if "ground" in payload.floor_types:
        floor_types.append("ground")
    floor_types.extend(["standard"] * payload.upper_floor_count)
    if "penthouse" in payload.floor_types:
        floor_types.append("penthouse")
    if not floor_types and payload.upper_floor_count == 0 or len(floor_types) > 99:
        raise HTTPException(status_code=422, detail="Choose between 1 and 99 total floors.")
    created_floors: list[dict[str, object]] = []
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND active = 1", (hostel_id,)
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        rooms_exist = connection.execute(
            "SELECT 1 FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
            "WHERE floor.hostel_id = ? LIMIT 1",
            (hostel_id,),
        ).fetchone()
        if rooms_exist:
            raise HTTPException(status_code=409, detail="The floor setup cannot change after rooms are added.")
        connection.execute("DELETE FROM floors WHERE hostel_id = ?", (hostel_id,))
        connection.execute("UPDATE hostels SET ac_type = ? WHERE id = ?", (payload.ac_type, hostel_id))
        for floor_number, floor_type in enumerate(floor_types, start=1):
            floor_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO floors (id, hostel_id, floor_number, floor_type, created_at) VALUES (?, ?, ?, ?, ?)",
                (floor_id, hostel_id, floor_number, floor_type, datetime.now(timezone.utc).isoformat()),
            )
            created_floors.append({"id": floor_id, "floor_number": floor_number, "floor_type": floor_type})
        database.write_audit(
            connection,
            None,
            "platform.hostel_setup",
            "hostel",
            hostel_id,
            {
                "ac_type": payload.ac_type,
                "floor_types": payload.floor_types,
                "upper_floor_count": payload.upper_floor_count,
                "updated_by": account["username"],
            },
        )
    return {"hostel_id": hostel_id, "ac_type": payload.ac_type, "floors": created_floors}


@app.post("/api/platform/hostels/{hostel_id}/floors", status_code=201)
def platform_create_floor(
    hostel_id: str,
    payload: FloorRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    floor_id = str(uuid.uuid4())
    try:
        with database.transaction() as connection:
            hostel = connection.execute("SELECT name FROM hostels WHERE id = ? AND active = 1", (hostel_id,)).fetchone()
            if not hostel:
                raise HTTPException(status_code=404, detail="Active hostel not found.")
            connection.execute(
                "INSERT INTO floors (id, hostel_id, floor_number, floor_type, created_at) VALUES (?, ?, ?, ?, ?)",
                (floor_id, hostel_id, payload.floor_number, payload.floor_type, datetime.now(timezone.utc).isoformat()),
            )
            database.write_audit(
                connection,
                None,
                "platform.floor_create",
                "floor",
                floor_id,
                {
                    "hostel_id": hostel_id,
                    "floor_number": payload.floor_number,
                    "floor_type": payload.floor_type,
                    "created_by": account["username"],
                },
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That floor already exists in this hostel.") from error
    return {
        "id": floor_id,
        "hostel_id": hostel_id,
        "floor_number": payload.floor_number,
        "floor_type": payload.floor_type,
    }


@app.post("/api/platform/hostels", status_code=201)
def platform_create_hostel(
    payload: PlatformHostelRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, str]:
    hostel_id = str(uuid.uuid4())
    name = payload.name.strip()
    try:
        with database.transaction() as connection:
            owner = connection.execute(
                "SELECT id FROM staff WHERE id = ? AND role = 'admin' AND active = 1",
                (payload.owner_id,),
            ).fetchone()
            if not owner:
                raise HTTPException(status_code=404, detail="Active hostel owner not found.")
            connection.execute(
                "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (hostel_id, owner["id"], name, owner["id"], datetime.now(timezone.utc).isoformat()),
            )
            database.write_audit(
                connection,
                None,
                "platform.hostel_create",
                "hostel",
                hostel_id,
                {"owner_id": owner["id"], "created_by": account["username"]},
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="A hostel with that name already exists.") from error
    return {"id": hostel_id, "name": name, "owner_id": payload.owner_id}


@app.post("/api/platform/floors/{floor_id}/rooms", status_code=201)
def platform_create_room(
    floor_id: str,
    payload: RoomRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    if payload.share_count > 4:
        raise HTTPException(status_code=422, detail="Hostel rooms can have 1 to 4 beds.")
    room_id = str(uuid.uuid4())
    room_number = payload.room_number.strip()
    try:
        with database.transaction() as connection:
            floor = connection.execute(
                "SELECT floor.floor_number, floor.floor_type, hostel.id AS hostel_id, "
                "hostel.name AS hostel_name, hostel.ac_type "
                "FROM floors floor JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE floor.id = ? AND CAST(floor.active AS TEXT) IN ('1', 'true') AND hostel.active = 1",
                (floor_id,),
            ).fetchone()
            if not floor:
                raise HTTPException(status_code=404, detail="Floor not found.")
            ac_type = payload.ac_type or ("ac" if floor["ac_type"] == "ac" else "non_ac")
            if floor["ac_type"] == "ac" and ac_type != "ac":
                raise HTTPException(status_code=422, detail="This hostel only supports AC rooms.")
            rent_paise = room_type_charge_or_fallback(
                connection,
                floor["hostel_id"],
                floor["floor_type"],
                payload.share_count,
                ac_type,
                rent_to_paise(str(payload.monthly_rent)),
            )
            connection.execute(
                "INSERT INTO rooms (id, floor_id, room_number, share_count, ac_type, monthly_rent_paise, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (room_id, floor_id, room_number, payload.share_count, ac_type, rent_paise, datetime.now(timezone.utc).isoformat()),
            )
            database.write_audit(
                connection,
                None,
                "platform.room_create",
                "room",
                room_id,
                {"hostel_id": floor["hostel_id"], "room_number": room_number, "share_count": payload.share_count, "ac_type": ac_type, "created_by": account["username"]},
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That room number already exists on this floor.") from error
    return {
        "id": room_id,
        "floor_id": floor_id,
        "room_number": room_number,
        "share_count": payload.share_count,
        "ac_type": ac_type,
        "monthly_rent_paise": rent_paise,
    }


@app.delete("/api/platform/floors/{floor_id}")
def delete_platform_floor(
    floor_id: str,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        floor = connection.execute(
            "SELECT floor.floor_number, floor.floor_type, hostel.name AS hostel_name "
            "FROM floors floor JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE floor.id = ? AND CAST(floor.active AS TEXT) IN ('1', 'true') AND hostel.active = 1",
            (floor_id,),
        ).fetchone()
        if not floor:
            raise HTTPException(status_code=404, detail="Active floor not found.")
        occupied = connection.execute(
            "SELECT COUNT(*) FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "WHERE room.floor_id = ? AND resident.checked_out_at IS NULL",
            (floor_id,),
        ).fetchone()[0]
        if occupied:
            raise HTTPException(status_code=409, detail="Check out or move residents before deleting this floor.")
        reserved = connection.execute(
            "SELECT COUNT(*) FROM bookings booking JOIN rooms room ON room.id = booking.room_id_reserved "
            "WHERE room.floor_id = ? AND booking.status = 'visit_booked' AND booking.cancelled_at IS NULL "
            "AND booking.reservation_expires_at > ?",
            (floor_id, now),
        ).fetchone()[0]
        if reserved:
            raise HTTPException(status_code=409, detail="Cancel or expire reservations before deleting this floor.")
        room_count = connection.execute(
            "SELECT COUNT(*) FROM rooms WHERE floor_id = ? AND active = 1", (floor_id,)
        ).fetchone()[0]
        connection.execute("UPDATE rooms SET active = 0 WHERE floor_id = ? AND active = 1", (floor_id,))
        connection.execute("UPDATE floors SET active = FALSE WHERE id = ?", (floor_id,))
        database.write_audit(
            connection,
            None,
            "platform.floor_delete",
            "floor",
            floor_id,
            {
                "hostel_name": floor["hostel_name"],
                "floor_number": floor["floor_number"],
                "floor_type": floor["floor_type"],
                "rooms_archived": room_count,
                "history_retained": True,
                "deleted_by": account["username"],
            },
        )
    return {"status": "deleted", "floor_number": floor["floor_number"], "rooms_archived": room_count}


@app.post("/api/hostels", status_code=201)
def create_hostel(
    payload: PlatformHostelRequest,
    account: dict[str, str] = Depends(require_platform_write),
) -> dict[str, str]:
    return platform_create_hostel(payload, account)


@app.post("/api/owner/hostels", status_code=201)
def owner_create_hostel(
    payload: OwnerHostelRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    hostel_id = str(uuid.uuid4())
    owner_id = staff["owner_id"]
    name = payload.name
    now = datetime.now(timezone.utc).isoformat()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (hostel_id, owner_id, name, staff["id"], now),
            )
            database.write_audit(
                connection,
                staff["id"],
                "hostel.create",
                "hostel",
                hostel_id,
                {"name": name},
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="A hostel with that name already exists.") from error
    return {"id": hostel_id, "owner_id": owner_id, "name": name}


@app.put("/api/hostels/{hostel_id}/setup")
def update_owner_hostel_setup(
    hostel_id: str,
    payload: PlatformHostelSetupRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    floor_types = []
    if "basement" in payload.floor_types:
        floor_types.append("basement")
    if "ground" in payload.floor_types:
        floor_types.append("ground")
    floor_types.extend(["standard"] * payload.upper_floor_count)
    if "penthouse" in payload.floor_types:
        floor_types.append("penthouse")
    if not floor_types or len(floor_types) > 99:
        raise HTTPException(status_code=422, detail="Choose between 1 and 99 total floors.")

    created_floors: list[dict[str, object]] = []
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND active = 1 AND owner_id = ?",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        rooms_exist = connection.execute(
            "SELECT 1 FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
            "WHERE floor.hostel_id = ? AND room.active = 1 LIMIT 1",
            (hostel_id,),
        ).fetchone()
        if rooms_exist:
            raise HTTPException(status_code=409, detail="Remove existing rooms before replacing the floor setup.")
        connection.execute(
            "UPDATE floors SET active = FALSE WHERE hostel_id = ? "
            "AND CAST(active AS TEXT) IN ('1', 'true')",
            (hostel_id,),
        )
        connection.execute("UPDATE hostels SET ac_type = ? WHERE id = ?", (payload.ac_type, hostel_id))
        for floor_number, floor_type in enumerate(floor_types, start=1):
            floor_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO floors (id, hostel_id, floor_number, floor_type, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (floor_id, hostel_id, floor_number, floor_type, datetime.now(timezone.utc).isoformat()),
            )
            created_floors.append({"id": floor_id, "floor_number": floor_number, "floor_type": floor_type})
        database.write_audit(
            connection,
            staff["id"],
            "hostel.layout_setup",
            "hostel",
            hostel_id,
            {"floor_count": len(floor_types), "ac_type": payload.ac_type},
        )
    return {"hostel_id": hostel_id, "ac_type": payload.ac_type, "floors": created_floors}


@app.delete("/api/hostels/{hostel_id}")
def delete_hostel(hostel_id: str, staff: dict[str, str] = Depends(require_platform_write)) -> dict[str, str]:
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id, name FROM hostels WHERE id = ? AND active = 1",
            (hostel_id,),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        occupied = connection.execute(
            "SELECT COUNT(*) FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "WHERE floor.hostel_id = ? AND resident.checked_out_at IS NULL",
            (hostel_id,),
        ).fetchone()[0]
        if occupied:
            raise HTTPException(
                status_code=409,
                detail="Check out or move all current residents before deleting this hostel.",
            )
        reserved = connection.execute(
            "SELECT COUNT(*) FROM bookings WHERE hostel_id = ? AND status = 'visit_booked' "
            "AND cancelled_at IS NULL AND reservation_expires_at > ?",
            (hostel_id, datetime.now(timezone.utc).isoformat()),
        ).fetchone()[0]
        if reserved:
            raise HTTPException(status_code=409, detail="Cancel or expire pending room reservations before deleting this hostel.")
        connection.execute(
            "UPDATE rooms SET active = 0 WHERE floor_id IN (SELECT id FROM floors WHERE hostel_id = ?)",
            (hostel_id,),
        )
        connection.execute("UPDATE hostels SET active = 0 WHERE id = ?", (hostel_id,))
        database.write_audit(
            connection,
            None,
            "hostel.delete",
            "hostel",
            hostel_id,
            {"name": hostel["name"], "history_retained": True, "deleted_by": staff["username"]},
        )
    return {"status": "deleted", "name": hostel["name"]}


@app.put("/api/hostels/{hostel_id}/public-listing")
def update_owner_public_listing(
    hostel_id: str,
    payload: PublicListingUpdateRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    location = payload.location.strip()
    contact_phone = payload.contact_phone.strip()
    if (payload.latitude is None) != (payload.longitude is None):
        raise HTTPException(status_code=422, detail="Enter both map coordinates.")
    if payload.public_listing:
        if not location:
            raise HTTPException(status_code=422, detail="Add an area or city before publishing this hostel.")
        if payload.latitude is None or payload.longitude is None:
            raise HTTPException(status_code=422, detail="Add the hostel's map coordinates before publishing.")
        if not contact_phone:
            raise HTTPException(status_code=422, detail="Add a contact phone number before publishing.")
    normalized_phone = _normalize_phone(contact_phone) if contact_phone else ""
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        connection.execute(
            "UPDATE hostels SET public_listing = ?, location_ciphertext = ?, owner_mobile_ciphertext = ?, "
            "latitude = ?, longitude = ? WHERE id = ?",
            (
                int(payload.public_listing),
                encrypt_text(location) if location else None,
                encrypt_text(normalized_phone) if normalized_phone else None,
                payload.latitude,
                payload.longitude,
                hostel_id,
            ),
        )
        database.write_audit(
            connection,
            staff["id"],
            "hostel.public_listing_update",
            "hostel",
            hostel_id,
            {"public_listing": payload.public_listing},
        )
    return {
        "hostel_id": hostel_id,
        "public_listing": payload.public_listing,
        "location": location,
        "latitude": payload.latitude,
        "longitude": payload.longitude,
    }


@app.get("/api/hostels/{hostel_id}/photos")
def list_hostel_photos(
    hostel_id: str,
    staff: dict[str, str] = Depends(require_admin_read),
) -> dict[str, object]:
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        rows = connection.execute(
            "SELECT id, media_type, size_bytes, created_at FROM hostel_photos "
            "WHERE hostel_id = ? ORDER BY created_at, id",
            (hostel_id,),
        ).fetchall()
    photos = [
        {
            "id": row["id"],
            "media_type": row["media_type"],
            "size_bytes": row["size_bytes"],
            "created_at": row["created_at"],
            "url": f"/api/hostels/{hostel_id}/photos/{row['id']}",
        }
        for row in rows
    ]
    return {
        "photos": photos,
        "count": len(photos),
        "total_bytes": sum(photo["size_bytes"] for photo in photos),
        "max_count": MAX_HOSTEL_PHOTOS,
        "max_photo_bytes": config.MAX_DOCUMENT_BYTES,
        "max_total_bytes": MAX_HOSTEL_PHOTO_TOTAL_BYTES,
    }


@app.post("/api/hostels/{hostel_id}/photos", status_code=201)
async def upload_hostel_photo(
    hostel_id: str,
    photo: UploadFile = File(...),
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
    if not hostel:
        raise HTTPException(status_code=404, detail="Active hostel not found.")

    image = await read_required_image(photo, "Hostel photo")
    contents, media_type = image
    upload_size = photo.size if photo.size is not None else len(contents)
    encrypted_path = await asyncio.to_thread(save_encrypted_document, contents)
    photo_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with database.transaction() as connection:
            lock_clause = " FOR UPDATE" if config.DATABASE_URL else ""
            hostel = connection.execute(
                "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1" + lock_clause,
                (hostel_id, staff["owner_id"]),
            ).fetchone()
            if not hostel:
                raise HTTPException(status_code=404, detail="Active hostel not found.")
            usage = connection.execute(
                "SELECT COUNT(*) AS photo_count, COALESCE(SUM(size_bytes), 0) AS total_bytes "
                "FROM hostel_photos WHERE hostel_id = ?",
                (hostel_id,),
            ).fetchone()
            if int(usage["photo_count"]) >= MAX_HOSTEL_PHOTOS:
                raise HTTPException(status_code=409, detail="A hostel can have up to 10 photos.")
            if int(usage["total_bytes"]) + upload_size > MAX_HOSTEL_PHOTO_TOTAL_BYTES:
                raise HTTPException(status_code=409, detail="Hostel photos cannot exceed 100 MB in total.")
            connection.execute(
                "INSERT INTO hostel_photos (id, hostel_id, encrypted_path, media_type, size_bytes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (photo_id, hostel_id, encrypted_path, media_type, upload_size, created_at),
            )
            database.write_audit(
                connection,
                staff["id"],
                "hostel.photo.upload",
                "hostel_photo",
                photo_id,
                {"hostel_id": hostel_id, "size_bytes": upload_size, "media_type": media_type},
            )
    except sqlite3.IntegrityError as error:
        try:
            await asyncio.to_thread(remove_encrypted_document, encrypted_path)
        except Exception:
            logger.exception("Could not remove an unreferenced hostel photo.")
        raise HTTPException(status_code=409, detail="The hostel photo could not be saved.") from error
    except Exception:
        try:
            await asyncio.to_thread(remove_encrypted_document, encrypted_path)
        except Exception:
            logger.exception("Could not remove an unreferenced hostel photo.")
        raise
    return {
        "id": photo_id,
        "hostel_id": hostel_id,
        "media_type": media_type,
        "size_bytes": upload_size,
        "url": f"/api/hostels/{hostel_id}/photos/{photo_id}",
    }


@app.get("/api/hostels/{hostel_id}/photos/{photo_id}")
def read_owner_hostel_photo(
    hostel_id: str,
    photo_id: str,
    staff: dict[str, str] = Depends(require_admin_read),
) -> Response:
    with database.read_connection() as connection:
        photo = connection.execute(
            "SELECT photo.encrypted_path, photo.media_type FROM hostel_photos photo "
            "JOIN hostels hostel ON hostel.id = photo.hostel_id "
            "WHERE photo.id = ? AND photo.hostel_id = ? AND hostel.owner_id = ? AND hostel.active = 1",
            (photo_id, hostel_id, staff["owner_id"]),
        ).fetchone()
    if not photo:
        raise HTTPException(status_code=404, detail="Hostel photo not found.")
    return Response(
        content=read_document(photo["encrypted_path"]),
        media_type=photo["media_type"],
        headers={
            "Content-Disposition": 'inline; filename="hostel-photo"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.delete("/api/hostels/{hostel_id}/photos/{photo_id}")
async def delete_hostel_photo(
    hostel_id: str,
    photo_id: str,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    with database.transaction() as connection:
        photo = connection.execute(
            "SELECT photo.encrypted_path FROM hostel_photos photo "
            "JOIN hostels hostel ON hostel.id = photo.hostel_id "
            "WHERE photo.id = ? AND photo.hostel_id = ? AND hostel.owner_id = ? AND hostel.active = 1",
            (photo_id, hostel_id, staff["owner_id"]),
        ).fetchone()
        if not photo:
            raise HTTPException(status_code=404, detail="Hostel photo not found.")
        connection.execute("DELETE FROM hostel_photos WHERE id = ?", (photo_id,))
        database.write_audit(
            connection,
            staff["id"],
            "hostel.photo.delete",
            "hostel_photo",
            photo_id,
            {"hostel_id": hostel_id},
        )
    try:
        await asyncio.to_thread(remove_encrypted_document, photo["encrypted_path"])
    except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
        logger.exception("Could not remove deleted hostel photo %s.", photo_id)
        raise HTTPException(
            status_code=503,
            detail="The photo was removed from the listing, but secure storage cleanup failed.",
        ) from error
    return {"status": "deleted", "id": photo_id}


@app.post("/api/hostels/{hostel_id}/floors", status_code=201)
def create_floor(
    hostel_id: str,
    payload: FloorRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    floor_id = str(uuid.uuid4())
    try:
        with database.transaction() as connection:
            hostel = connection.execute(
                "SELECT name FROM hostels WHERE id = ? AND active = 1 AND owner_id = ?",
                (hostel_id, staff["owner_id"]),
            ).fetchone()
            if not hostel:
                raise HTTPException(status_code=404, detail="Hostel not found.")
            connection.execute(
                "INSERT INTO floors (id, hostel_id, floor_number, floor_type, created_at) VALUES (?, ?, ?, ?, ?)",
                (floor_id, hostel_id, payload.floor_number, payload.floor_type, datetime.now(timezone.utc).isoformat()),
            )
            database.write_audit(
                connection,
                staff["id"],
                "floor.create",
                "floor",
                floor_id,
                {
                    "hostel_id": hostel_id,
                    "floor_number": payload.floor_number,
                    "floor_type": payload.floor_type,
                    "created_by": staff["username"],
                },
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That floor already exists in this hostel.") from error
    return {
        "id": floor_id,
        "hostel_id": hostel_id,
        "floor_number": payload.floor_number,
        "floor_type": payload.floor_type,
        "name": floor_name(payload.floor_number),
    }


@app.post("/api/hostels/{hostel_id}/floors/batch", status_code=201)
def create_floors(
    hostel_id: str,
    payload: FloorBatchRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    created_floors: list[dict[str, object]] = []
    try:
        with database.transaction() as connection:
            hostel = connection.execute(
                "SELECT id FROM hostels WHERE id = ? AND active = 1 AND owner_id = ?",
                (hostel_id, staff["owner_id"]),
            ).fetchone()
            if not hostel:
                raise HTTPException(status_code=404, detail="Hostel not found.")
            current_max = connection.execute(
                "SELECT COALESCE(MAX(floor_number), 0) AS max_floor_number FROM floors "
                "WHERE hostel_id = ? AND CAST(active AS TEXT) IN ('1', 'true')",
                (hostel_id,),
            ).fetchone()["max_floor_number"]
            last_floor_number = current_max + payload.floor_count
            if last_floor_number > 99:
                raise HTTPException(
                    status_code=422,
                    detail=f"Only {99 - current_max} more floor(s) can be added to this hostel.",
                )
            created_at = datetime.now(timezone.utc).isoformat()
            for floor_number in range(current_max + 1, last_floor_number + 1):
                floor_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT INTO floors (id, hostel_id, floor_number, floor_type, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (floor_id, hostel_id, floor_number, payload.floor_type, created_at),
                )
                database.write_audit(
                    connection,
                    staff["id"],
                    "floor.create",
                    "floor",
                    floor_id,
                    {
                        "hostel_id": hostel_id,
                        "floor_number": floor_number,
                        "floor_type": payload.floor_type,
                        "created_by": staff["username"],
                    },
                )
                created_floors.append(
                    {
                        "id": floor_id,
                        "hostel_id": hostel_id,
                        "floor_number": floor_number,
                        "floor_type": payload.floor_type,
                        "name": floor_name(floor_number),
                    }
                )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="A floor number is already in use in this hostel.") from error
    return {"floors": created_floors}


@app.post("/api/floors/{floor_id}/rooms", status_code=201)
def create_room(
    floor_id: str,
    payload: RoomRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    room_id = str(uuid.uuid4())
    room_number = payload.room_number.strip()
    try:
        with database.transaction() as connection:
            floor = connection.execute(
                "SELECT floors.floor_number, floors.floor_type, hostel.id AS hostel_id, "
                "hostel.name AS hostel_name, hostel.ac_type "
                "FROM floors JOIN hostels hostel ON hostel.id = floors.hostel_id "
                "WHERE floors.id = ? AND CAST(floors.active AS TEXT) IN ('1', 'true') "
                "AND hostel.active = 1 AND hostel.owner_id = ?",
                (floor_id, staff["owner_id"]),
            ).fetchone()
            if not floor:
                raise HTTPException(status_code=404, detail="Floor not found.")
            ac_type = payload.ac_type or ("ac" if floor["ac_type"] == "ac" else "non_ac")
            if floor["ac_type"] == "ac" and ac_type != "ac":
                raise HTTPException(status_code=422, detail="This hostel only supports AC rooms.")
            rent_paise = room_type_charge_or_fallback(
                connection,
                floor["hostel_id"],
                floor["floor_type"],
                payload.share_count,
                ac_type,
                rent_to_paise(str(payload.monthly_rent)),
            )
            connection.execute(
                "INSERT INTO rooms (id, floor_id, room_number, share_count, ac_type, monthly_rent_paise, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    room_id,
                    floor_id,
                    room_number,
                    payload.share_count,
                    ac_type,
                    rent_paise,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            database.write_audit(
                connection,
                staff["id"],
                "room.create",
                "room",
                room_id,
                {
                    "room_number": room_number,
                    "share_count": payload.share_count,
                    "ac_type": ac_type,
                    "floor_number": floor["floor_number"],
                    "hostel_name": floor["hostel_name"],
                    "created_by": staff["username"],
                },
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That room number already exists on this floor.") from error
    return {
        "id": room_id,
        "floor_id": floor_id,
        "room_number": room_number,
        "share_count": payload.share_count,
        "ac_type": ac_type,
        "monthly_rent_paise": rent_paise,
        "floor_number": floor["floor_number"],
        "hostel_id": floor["hostel_id"],
        "hostel_name": floor["hostel_name"],
    }


@app.post("/api/floors/{floor_id}/rooms/copy-layout", status_code=201)
def copy_floor_room_layout(
    floor_id: str,
    payload: CopyFloorRoomLayoutRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    created_rooms: list[dict[str, object]] = []
    try:
        with database.transaction() as connection:
            target_floor = connection.execute(
                "SELECT floor.id, floor.hostel_id, floor.floor_number, floor.floor_type, "
                "hostel.name AS hostel_name, hostel.ac_type "
                "FROM floors floor JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE floor.id = ? AND CAST(floor.active AS TEXT) IN ('1', 'true') "
                "AND hostel.active = 1 AND hostel.owner_id = ?",
                (floor_id, staff["owner_id"]),
            ).fetchone()
            if not target_floor:
                raise HTTPException(status_code=404, detail="Active target floor not found.")
            if payload.source_floor_id == floor_id:
                raise HTTPException(status_code=422, detail="Choose a different floor as the layout source.")
            source_floor = connection.execute(
                "SELECT id, floor_number FROM floors "
                "WHERE id = ? AND hostel_id = ? AND CAST(active AS TEXT) IN ('1', 'true')",
                (payload.source_floor_id, target_floor["hostel_id"]),
            ).fetchone()
            if not source_floor:
                raise HTTPException(status_code=404, detail="Active source floor not found in this hostel.")
            if connection.execute(
                "SELECT 1 FROM rooms room WHERE room.floor_id = ? AND room.active = 1 LIMIT 1",
                (floor_id,),
            ).fetchone():
                raise HTTPException(status_code=409, detail="This floor already has rooms; copy a layout only to an empty floor.")
            source_rooms = connection.execute(
                "SELECT id, room_number, share_count, ac_type FROM rooms "
                "WHERE floor_id = ? AND active = 1 ORDER BY room_number",
                (source_floor["id"],),
            ).fetchall()
            if not source_rooms:
                raise HTTPException(status_code=422, detail="The selected source floor has no active rooms to copy.")

            created_at = datetime.now(timezone.utc).isoformat()
            for source_room in source_rooms:
                source_number = str(source_room["room_number"])
                if not source_number.isdigit():
                    raise HTTPException(
                        status_code=422,
                        detail=f"Room {source_number} is not numeric, so its room number cannot be generated on the target floor.",
                    )
                suffix = source_number[-2:].zfill(2)
                if int(suffix) < 1:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Room {source_number} must end in a suffix from 01 to 99 to copy this layout.",
                    )
                room_number = f"{target_floor['floor_number']}{suffix}"
                ac_type = source_room["ac_type"] or ("ac" if target_floor["ac_type"] == "ac" else "non_ac")
                if target_floor["ac_type"] == "ac" and ac_type != "ac":
                    raise HTTPException(status_code=422, detail="This hostel only supports AC rooms.")
                rent_paise = room_type_charge_or_fallback(
                    connection,
                    target_floor["hostel_id"],
                    target_floor["floor_type"],
                    source_room["share_count"],
                    ac_type,
                    0,
                )
                room_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT INTO rooms (id, floor_id, room_number, share_count, ac_type, monthly_rent_paise, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        room_id,
                        floor_id,
                        room_number,
                        source_room["share_count"],
                        ac_type,
                        rent_paise,
                        created_at,
                    ),
                )
                database.write_audit(
                    connection,
                    staff["id"],
                    "room.create",
                    "room",
                    room_id,
                    {
                        "room_number": room_number,
                        "share_count": source_room["share_count"],
                        "ac_type": ac_type,
                        "floor_number": target_floor["floor_number"],
                        "hostel_name": target_floor["hostel_name"],
                        "copied_from_floor_number": source_floor["floor_number"],
                        "created_by": staff["username"],
                    },
                )
                created_rooms.append(
                    {
                        "id": room_id,
                        "floor_id": floor_id,
                        "floor_number": target_floor["floor_number"],
                        "room_number": room_number,
                        "share_count": source_room["share_count"],
                        "ac_type": ac_type,
                        "monthly_rent_paise": rent_paise,
                    }
                )
    except sqlite3.IntegrityError as error:
        raise HTTPException(
            status_code=409,
            detail="A generated room number is already in use. No rooms were added.",
        ) from error
    return {
        "created_count": len(created_rooms),
        "source_floor_id": source_floor["id"],
        "floor_id": floor_id,
        "floor_number": target_floor["floor_number"],
        "rooms": created_rooms,
    }


@app.patch("/api/rooms/{room_id}/number")
def update_room_number(
    room_id: str,
    payload: RoomNumberUpdateRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    room_number = payload.room_number.strip()
    try:
        with database.transaction() as connection:
            room = connection.execute(
                "SELECT room.id, room.room_number, floor.floor_number, floor.id AS floor_id, "
                "hostel.name AS hostel_name "
                "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE room.id = ? AND room.active = 1 "
                "AND CAST(floor.active AS TEXT) IN ('1', 'true') "
                "AND hostel.active = 1 AND hostel.owner_id = ?",
                (room_id, staff["owner_id"]),
            ).fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Active room not found.")
            if room["room_number"] == room_number:
                return {
                    "id": room_id,
                    "previous_room_number": room["room_number"],
                    "room_number": room_number,
                    "floor_id": room["floor_id"],
                    "floor_number": room["floor_number"],
                }
            connection.execute(
                "UPDATE rooms SET room_number = ? WHERE id = ?",
                (room_number, room_id),
            )
            database.write_audit(
                connection,
                staff["id"],
                "room.number_updated",
                "room",
                room_id,
                {
                    "previous_room_number": room["room_number"],
                    "room_number": room_number,
                    "floor_number": room["floor_number"],
                    "hostel_name": room["hostel_name"],
                    "updated_by": staff["username"],
                },
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(
            status_code=409,
            detail="That room number already exists on this floor.",
        ) from error
    return {
        "id": room_id,
        "previous_room_number": room["room_number"],
        "room_number": room_number,
        "floor_id": room["floor_id"],
        "floor_number": room["floor_number"],
    }


@app.patch("/api/rooms/{room_id}/beds")
def update_room_bed_count(
    room_id: str,
    payload: RoomBedCountUpdateRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        room = connection.execute(
            "SELECT room.id, room.room_number, room.share_count, floor.floor_number, "
            "hostel.name AS hostel_name FROM rooms room "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE room.id = ? AND room.active = 1 "
            "AND CAST(floor.active AS TEXT) IN ('1', 'true') "
            "AND hostel.active = 1 AND hostel.owner_id = ?",
            (room_id, staff["owner_id"]),
        ).fetchone()
        if not room:
            raise HTTPException(status_code=404, detail="Active room not found.")
        previous_count = int(room["share_count"])
        if previous_count == payload.share_count:
            return {
                "id": room_id,
                "previous_share_count": previous_count,
                "share_count": payload.share_count,
            }
        if payload.share_count < previous_count:
            highest_occupied_bed = connection.execute(
                "SELECT COALESCE(MAX(bed_number), 0) FROM residents "
                "WHERE room_id = ? AND checked_out_at IS NULL",
                (room_id,),
            ).fetchone()[0]
            if highest_occupied_bed > payload.share_count:
                raise HTTPException(
                    status_code=409,
                    detail="Move residents from higher-numbered beds before reducing this room's bed count.",
                )
            occupied_count = connection.execute(
                "SELECT COUNT(*) FROM residents WHERE room_id = ? AND checked_out_at IS NULL",
                (room_id,),
            ).fetchone()[0]
            active_reservation = connection.execute(
                "SELECT 1 FROM bookings WHERE room_id_reserved = ? AND status = 'visit_booked' "
                "AND cancelled_at IS NULL AND reservation_expires_at > ? LIMIT 1",
                (room_id, now),
            ).fetchone()
            if active_reservation and occupied_count >= payload.share_count:
                raise HTTPException(
                    status_code=409,
                    detail="Cancel the room reservation or keep at least one bed available before reducing capacity.",
                )

        connection.execute(
            "UPDATE rooms SET share_count = ? WHERE id = ?",
            (payload.share_count, room_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "room.bed_count_updated",
            "room",
            room_id,
            {
                "room_number": room["room_number"],
                "previous_share_count": previous_count,
                "share_count": payload.share_count,
                "floor_number": room["floor_number"],
                "hostel_name": room["hostel_name"],
                "updated_by": staff["username"],
            },
        )
    return {
        "id": room_id,
        "previous_share_count": previous_count,
        "share_count": payload.share_count,
    }


@app.delete("/api/floors/{floor_id}")
def delete_owner_floor(floor_id: str, staff: dict[str, str] = Depends(require_admin)) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        floor = connection.execute(
            "SELECT floor.floor_number, floor.floor_type, hostel.name AS hostel_name "
            "FROM floors floor JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE floor.id = ? AND CAST(floor.active AS TEXT) IN ('1', 'true') "
            "AND hostel.active = 1 AND hostel.owner_id = ?",
            (floor_id, staff["owner_id"]),
        ).fetchone()
        if not floor:
            raise HTTPException(status_code=404, detail="Active floor not found.")
        occupied = connection.execute(
            "SELECT COUNT(*) FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "WHERE room.floor_id = ? AND resident.checked_out_at IS NULL",
            (floor_id,),
        ).fetchone()[0]
        if occupied:
            raise HTTPException(status_code=409, detail="Check out or move residents before deleting this floor.")
        reserved = connection.execute(
            "SELECT COUNT(*) FROM bookings booking JOIN rooms room ON room.id = booking.room_id_reserved "
            "WHERE room.floor_id = ? AND booking.status = 'visit_booked' AND booking.cancelled_at IS NULL "
            "AND booking.reservation_expires_at > ?",
            (floor_id, now),
        ).fetchone()[0]
        if reserved:
            raise HTTPException(status_code=409, detail="Cancel or expire reservations before deleting this floor.")
        room_count = connection.execute(
            "SELECT COUNT(*) FROM rooms WHERE floor_id = ? AND active = 1", (floor_id,)
        ).fetchone()[0]
        connection.execute("UPDATE rooms SET active = 0 WHERE floor_id = ? AND active = 1", (floor_id,))
        connection.execute("UPDATE floors SET active = FALSE WHERE id = ?", (floor_id,))
        database.write_audit(
            connection,
            staff["id"],
            "floor.delete",
            "floor",
            floor_id,
            {
                "hostel_name": floor["hostel_name"],
                "floor_number": floor["floor_number"],
                "floor_type": floor["floor_type"],
                "rooms_archived": room_count,
                "history_retained": True,
            },
        )
    return {"status": "deleted", "floor_number": floor["floor_number"], "rooms_archived": room_count}


def floor_name(floor_number: int) -> str:
    suffix = "th" if 10 <= floor_number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(floor_number % 10, "th")
    return f"{floor_number}{suffix} Floor"


def _room_vacancy_rows(
    connection: sqlite3.Connection | database.PostgresConnection,
    hostel_id: str | None = None,
    owner_id: str | None = None,
) -> list[sqlite3.Row]:
    now = datetime.now(timezone.utc).isoformat()
    conditions = ["room.active = 1", "CAST(floor.active AS TEXT) IN ('1', 'true')", "hostel.active = 1"]
    parameters: list[object] = [now]
    if hostel_id:
        conditions.append("hostel.id = ?")
        parameters.append(hostel_id)
    if owner_id:
        conditions.append("hostel.owner_id = ?")
        parameters.append(owner_id)
    return connection.execute(
        "SELECT room.id, room.room_number, room.share_count, room.monthly_rent_paise, "
        "floor.floor_number, floor.floor_type, hostel.id AS hostel_id, "
        "hostel.name AS hostel_name, hostel.owner_id, "
        "(SELECT COUNT(*) FROM residents resident WHERE resident.room_id = room.id "
        "AND resident.checked_out_at IS NULL) AS occupied, "
        "(SELECT COUNT(*) FROM bookings booking WHERE booking.room_id_reserved = room.id "
        "AND booking.status = 'visit_booked' AND booking.cancelled_at IS NULL "
        "AND booking.reservation_expires_at > ?) AS reserved_count "
        "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
        "JOIN hostels hostel ON hostel.id = floor.hostel_id WHERE "
        + " AND ".join(conditions)
        + " ORDER BY hostel.name COLLATE NOCASE, floor.floor_number, room.room_number COLLATE NOCASE",
        tuple(parameters),
    ).fetchall()


def _vacancy_payload(
    connection: sqlite3.Connection | database.PostgresConnection,
    hostel_id: str | None = None,
    owner_id: str | None = None,
) -> dict[str, object]:
    rows = _room_vacancy_rows(connection, hostel_id, owner_id)
    vacant = [row for row in rows if row["occupied"] < row["share_count"] and not row["reserved_count"]]
    vacant_list = [
        {
            "room_id": row["id"],
            "room_no": row["room_number"],
            "sharing_type": f"{row['share_count']} sharing",
            "share_count": row["share_count"],
            "rent": row["monthly_rent_paise"] / 100 if row["monthly_rent_paise"] else None,
            "floor": row["floor_number"],
            "floor_type": row["floor_type"],
            "hostel_id": row["hostel_id"],
            "hostel_name": row["hostel_name"],
        }
        for row in vacant
    ]
    return {"total_rooms": len(rows), "vacant_count": len(vacant_list), "vacant_list": vacant_list}


def _normalize_phone(phone: str) -> str:
    normalized = re.sub(r"[\s().-]", "", phone)
    if normalized.startswith("00"):
        normalized = f"+{normalized[2:]}"
    elif not normalized.startswith("+"):
        if re.fullmatch(r"[0-9]{10}", normalized):
            normalized = f"+91{normalized}"
        elif re.fullmatch(r"0[0-9]{10}", normalized):
            normalized = f"+91{normalized[1:]}"
        else:
            normalized = f"+{normalized}"
    if not re.fullmatch(r"\+[0-9]{10,15}", normalized):
        raise HTTPException(status_code=422, detail="Enter a valid phone number.")
    return normalized


def _public_endpoint_rate_limit(
    request: Request,
) -> tuple[str, timedelta, int] | None:
    if request.method == "POST" and request.url.path == "/api/resident/login/verify":
        return "resident-login-verify", PUBLIC_VACANCY_RATE_WINDOW, 60
    if request.method == "GET" and request.url.path == "/api/vacancy/live":
        return "vacancy-live", PUBLIC_VACANCY_RATE_WINDOW, PUBLIC_VACANCY_RATE_LIMIT
    if request.method == "GET" and request.url.path == "/api/guest/hostels":
        return "guest-directory", PUBLIC_VACANCY_RATE_WINDOW, PUBLIC_GUEST_DIRECTORY_RATE_LIMIT
    if re.fullmatch(r"/api/join/[a-f0-9]{64}", request.url.path):
        if request.method == "GET":
            return (
                "registration-view",
                PUBLIC_REGISTRATION_VIEW_RATE_WINDOW,
                PUBLIC_REGISTRATION_VIEW_RATE_LIMIT,
            )
        if request.method == "POST":
            return (
                "registration-submit",
                PUBLIC_REGISTRATION_SUBMIT_RATE_WINDOW,
                PUBLIC_REGISTRATION_SUBMIT_RATE_LIMIT,
            )
    return None


def _public_request_ip_hash(request: Request, purpose: str) -> str:
    if config.VERCEL_DEPLOYMENT:
        supplied_ip = request.headers.get("x-vercel-forwarded-for", "")
    else:
        supplied_ip = request.client.host if request.client else ""
    if not supplied_ip:
        if config.VERCEL_DEPLOYMENT:
            raise HTTPException(status_code=503, detail="Client IP is unavailable for request protection.")
        supplied_ip = "unknown"
    client_ip = supplied_ip.split(",", 1)[0].strip()
    try:
        client_ip = str(ipaddress.ip_address(client_ip))
    except ValueError:
        if config.VERCEL_DEPLOYMENT:
            raise HTTPException(status_code=503, detail="Client IP is invalid for request protection.")
        client_ip = client_ip or "unknown"
    return hash_address(f"{purpose}:{client_ip}")


def _public_booking_ip_hash(request: Request) -> str:
    return _public_request_ip_hash(request, "public-booking-ip")


def _increment_booking_rate_limit(
    connection: sqlite3.Connection | database.PostgresConnection,
    scope: Literal["ip", "phone"],
    subject_hash: str,
    window_start: str,
    limit: int,
) -> int:
    connection.execute(
        "INSERT INTO booking_rate_limits (scope, subject_hash, window_start, request_count) "
        "VALUES (?, ?, ?, 1) ON CONFLICT(scope, subject_hash) DO UPDATE SET "
        "request_count = CASE WHEN booking_rate_limits.window_start = excluded.window_start THEN "
        "CASE WHEN booking_rate_limits.request_count <= ? THEN booking_rate_limits.request_count + 1 "
        "ELSE booking_rate_limits.request_count END ELSE 1 END, "
        "window_start = excluded.window_start",
        (scope, subject_hash, window_start, limit),
    )
    row = connection.execute(
        "SELECT request_count FROM booking_rate_limits WHERE scope = ? AND subject_hash = ?",
        (scope, subject_hash),
    ).fetchone()
    if row is None:
        raise RuntimeError("The booking rate-limit counter could not be read after it was updated.")
    return row["request_count"]


def _consume_public_ip_rate_limit(
    source_ip_hash: str,
    window: timedelta,
    limit: int,
) -> int | None:
    window_seconds = int(window.total_seconds())
    window_epoch = int(datetime.now(timezone.utc).timestamp()) // window_seconds * window_seconds
    window_start = datetime.fromtimestamp(window_epoch, timezone.utc).isoformat()
    with database.transaction() as connection:
        request_count = _increment_booking_rate_limit(
            connection,
            "ip",
            source_ip_hash,
            window_start,
            limit,
        )
    if request_count <= limit:
        return None
    retry_after = max(
        1,
        int((datetime.fromisoformat(window_start) + window - datetime.now(timezone.utc)).total_seconds()) + 1,
    )
    return retry_after


def _consume_public_booking_rate_limit(
    phone_hash: str,
    source_ip_hash: str,
    now: datetime,
) -> None:
    window_seconds = int(PUBLIC_BOOKING_RATE_WINDOW.total_seconds())
    window_epoch = int(now.timestamp()) // window_seconds * window_seconds
    window_start = datetime.fromtimestamp(window_epoch, timezone.utc).isoformat()
    cutoff = (now - timedelta(days=1)).isoformat()
    with database.transaction() as connection:
        connection.execute("DELETE FROM booking_rate_limits WHERE window_start < ?", (cutoff,))
        ip_count = _increment_booking_rate_limit(
            connection,
            "ip",
            source_ip_hash,
            window_start,
            PUBLIC_BOOKING_IP_RATE_LIMIT,
        )
        phone_count = _increment_booking_rate_limit(
            connection,
            "phone",
            phone_hash,
            window_start,
            PUBLIC_BOOKING_PHONE_RATE_LIMIT,
        )

    limited_scope = None
    if ip_count > PUBLIC_BOOKING_IP_RATE_LIMIT:
        limited_scope = "network"
    elif phone_count > PUBLIC_BOOKING_PHONE_RATE_LIMIT:
        limited_scope = "phone"
    if limited_scope:
        retry_after = max(
            1,
            int((datetime.fromisoformat(window_start) + PUBLIC_BOOKING_RATE_WINDOW - now).total_seconds()) + 1,
        )
        raise HTTPException(
            status_code=429,
            detail=f"Too many booking attempts for this {limited_scope}. Try again after the rate limit resets.",
            headers={"Retry-After": str(retry_after)},
        )


def _validated_purpose_of_stay(category: str, other_details: str) -> str:
    if category in {"Work", "Studies"}:
        if other_details:
            raise HTTPException(status_code=422, detail="Only enter other details when purpose is Other.")
        return category
    if category == "Other":
        if not other_details:
            raise HTTPException(status_code=422, detail="Describe the purpose of stay.")
        return f"Other: {other_details}"
    if category or other_details:
        raise HTTPException(status_code=422, detail="Choose Work, Studies, or Other as the purpose of stay.")
    return ""


def _whatsapp_recipient_number(phone: str) -> str:
    digits = re.sub(r"\D", "", _normalize_phone(phone))
    if len(digits) == 10:
        return f"91{digits}"
    if digits.startswith("0") and len(digits) == 11:
        return f"91{digits[1:]}"
    return digits


def _enforce_active_booking_limit(
    connection: sqlite3.Connection | database.PostgresConnection,
    scope: Literal["ip", "phone"],
    subject_hash: str,
    limit: int,
    now: datetime,
    now_text: str,
) -> None:
    column = {"ip": "source_ip_hash", "phone": "phone_hash"}[scope]
    row = connection.execute(
        f"SELECT COUNT(*) AS active_count, MIN(reservation_expires_at) AS earliest_expiry "
        f"FROM bookings WHERE {column} = ? AND status = 'visit_booked' AND cancelled_at IS NULL "
        "AND reservation_expires_at > ?",
        (subject_hash, now_text),
    ).fetchone()
    if row["active_count"] < limit:
        return
    if not row["earliest_expiry"]:
        raise RuntimeError("An active booking limit was reached without an expiration time.")
    expires_at = datetime.fromisoformat(row["earliest_expiry"])
    retry_after = max(1, int((expires_at - now).total_seconds()) + 1)
    scope_label = "network" if scope == "ip" else "phone"
    raise HTTPException(
        status_code=429,
        detail=f"This {scope_label} already has the maximum number of active room reservations.",
        headers={"Retry-After": str(retry_after)},
    )


def _reserve_booking(
    *,
    name: str,
    phone: str,
    sharing_needed: int | None,
    budget: Decimal | None,
    visit_time: str,
    hostel_id: str | None = None,
    language: str = "en",
    existing_booking_id: str | None = None,
    staff: dict[str, str] | None = None,
    source_ip_hash: str | None = None,
) -> dict[str, object]:
    normalized_phone = _normalize_phone(phone)
    clean_name = name.strip()
    clean_visit_time = visit_time.strip()
    if not clean_name or not clean_visit_time:
        raise HTTPException(status_code=422, detail="A name and visit time are required.")
    budget_paise = amount_to_paise(str(budget)) if budget is not None else None
    phone_hash = hash_address(normalized_phone)
    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    expires_at = (now + timedelta(hours=24)).isoformat()
    if source_ip_hash:
        _consume_public_booking_rate_limit(phone_hash, source_ip_hash, now)
    with database.transaction() as connection:
        if source_ip_hash and config.DATABASE_URL:
            for scope, subject_hash in (("ip", source_ip_hash), ("phone", phone_hash)):
                connection.execute(
                    "SELECT request_count FROM booking_rate_limits WHERE scope = ? AND subject_hash = ? FOR UPDATE",
                    (scope, subject_hash),
                ).fetchone()
        connection.execute(
            "UPDATE bookings SET status = 'enquiry', room_id_reserved = NULL, reservation_expires_at = NULL, "
            "source_ip_hash = NULL, updated_at = ? WHERE status = 'visit_booked' AND cancelled_at IS NULL "
            "AND reservation_expires_at <= ?",
            (now_text, now_text),
        )
        if source_ip_hash:
            _enforce_active_booking_limit(
                connection,
                "ip",
                source_ip_hash,
                PUBLIC_BOOKING_MAX_ACTIVE_PER_IP,
                now,
                now_text,
            )
            _enforce_active_booking_limit(
                connection,
                "phone",
                phone_hash,
                PUBLIC_BOOKING_MAX_ACTIVE_PER_PHONE,
                now,
                now_text,
            )
        if existing_booking_id:
            existing = connection.execute(
                "SELECT id, owner_id, hostel_id FROM bookings WHERE id = ? AND status = 'enquiry' "
                "AND cancelled_at IS NULL",
                (existing_booking_id,),
            ).fetchone()
            if not existing:
                raise HTTPException(status_code=409, detail="This enquiry is no longer available to book.")
            hostel_id = existing["hostel_id"]
        elif not hostel_id:
            active_hostels = connection.execute(
                "SELECT id FROM hostels WHERE active = 1 ORDER BY name COLLATE NOCASE LIMIT 2"
            ).fetchall()
            if len(active_hostels) > 1:
                raise HTTPException(status_code=422, detail="Choose a hostel using hostel_id before creating a booking.")
            if active_hostels:
                hostel_id = active_hostels[0]["id"]
        candidates = _room_vacancy_rows(connection, hostel_id)
        candidates = [
            row for row in candidates
            if row["occupied"] < row["share_count"] and not row["reserved_count"]
            and (sharing_needed is None or row["share_count"] == sharing_needed)
            and (
                budget_paise is None
                or (row["monthly_rent_paise"] > 0 and row["monthly_rent_paise"] <= budget_paise)
            )
        ]
        if not candidates:
            raise HTTPException(status_code=409, detail="No matching vacant room is available right now.")
        room = candidates[0]
        booking_id = existing_booking_id or str(uuid.uuid4())
        values = (
            encrypt_text(clean_name),
            encrypt_text(normalized_phone),
            phone_hash,
            sharing_needed,
            budget_paise,
            "visit_booked",
            clean_visit_time,
            room["id"],
            expires_at,
            language,
            staff["id"] if staff else None,
            staff["id"] if staff else None,
            now_text,
            booking_id,
        )
        try:
            if existing_booking_id:
                connection.execute(
                    "UPDATE bookings SET student_name = ?, phone = ?, phone_hash = ?, sharing_needed = ?, budget = ?, "
                    "status = ?, visit_time = ?, room_id_reserved = ?, reservation_expires_at = ?, language = ?, "
                    "created_by = COALESCE(created_by, ?), updated_at = ? WHERE id = ?",
                    values[:10] + values[10:11] + (now_text, booking_id),
                )
            else:
                connection.execute(
                    "INSERT INTO bookings (id, owner_id, hostel_id, student_name, phone, phone_hash, source_ip_hash, "
                    "sharing_needed, budget, status, visit_time, room_id_reserved, reservation_expires_at, language, "
                    "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        booking_id,
                        room["owner_id"],
                        room["hostel_id"],
                        encrypt_text(clean_name),
                        encrypt_text(normalized_phone),
                        phone_hash,
                        source_ip_hash,
                        sharing_needed,
                        budget_paise,
                        "visit_booked",
                        clean_visit_time,
                        room["id"],
                        expires_at,
                        language,
                        staff["id"] if staff else None,
                        now_text,
                        now_text,
                    ),
                )
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="That room was just reserved. Please choose another room.") from error
        database.write_audit(
            connection,
            staff["id"] if staff else None,
            "booking.create",
            "booking",
            booking_id,
            {"room_id": room["id"], "hostel_id": room["hostel_id"], "visit_time": clean_visit_time},
        )
    return {
        "booking_id": booking_id,
        "room_id": room["id"],
        "room_no": room["room_number"],
        "hostel_id": room["hostel_id"],
        "hostel_name": room["hostel_name"],
        "reservation_expires_at": expires_at,
    }


@app.get("/api/vacancy/live")
def live_vacancy(hostel_id: str | None = None) -> dict[str, object]:
    with database.read_connection() as connection:
        if not hostel_id:
            active_hostels = connection.execute(
                "SELECT id FROM hostels WHERE active = 1 ORDER BY name COLLATE NOCASE LIMIT 2"
            ).fetchall()
            if len(active_hostels) > 1:
                raise HTTPException(status_code=422, detail="Specify hostel_id to view one hostel's live vacancy.")
            if active_hostels:
                hostel_id = active_hostels[0]["id"]
        if hostel_id and not connection.execute(
            "SELECT 1 FROM hostels WHERE id = ? AND active = 1", (hostel_id,)
        ).fetchone():
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        return _vacancy_payload(connection, hostel_id)


@app.get("/api/guest/hostels")
def guest_hostel_directory(
    q: str = Query(default="", max_length=120),
    latitude: float | None = Query(default=None, ge=-90, le=90),
    longitude: float | None = Query(default=None, ge=-180, le=180),
    radius_km: float = Query(default=30, gt=0, le=100),
    max_rent: Decimal | None = Query(default=None, gt=0, le=1000000),
    sharing: int | None = Query(default=None, ge=1, le=20),
) -> dict[str, object]:
    if (latitude is None) != (longitude is None):
        raise HTTPException(status_code=422, detail="Provide both latitude and longitude.")
    query = q.strip().casefold()
    listings: list[dict[str, object]] = []
    with database.read_connection() as connection:
        hostels = connection.execute(
            "SELECT id, name, location_ciphertext, address_ciphertext, owner_mobile_ciphertext, "
            "latitude, longitude FROM hostels WHERE active = 1 AND public_listing = 1 "
            "ORDER BY name COLLATE NOCASE LIMIT 100"
        ).fetchall()
        photo_rows = connection.execute(
            "SELECT photo.id, photo.hostel_id FROM hostel_photos photo "
            "JOIN hostels hostel ON hostel.id = photo.hostel_id "
            "WHERE hostel.active = 1 AND hostel.public_listing = 1 "
            "ORDER BY photo.created_at, photo.id"
        ).fetchall()
        photos_by_hostel: dict[str, list[str]] = {}
        for photo in photo_rows:
            photos_by_hostel.setdefault(photo["hostel_id"], []).append(
                f"/api/guest/hostels/{photo['hostel_id']}/photos/{photo['id']}"
            )
        for hostel in hostels:
            area = decrypt_text(hostel["location_ciphertext"]) if hostel["location_ciphertext"] else ""
            address = decrypt_text(hostel["address_ciphertext"]) if hostel["address_ciphertext"] else ""
            if query and query not in f"{hostel['name']} {area} {address}".casefold():
                continue
            distance_km = None
            if latitude is not None and longitude is not None:
                if hostel["latitude"] is None or hostel["longitude"] is None:
                    continue
                lat_delta = math.radians(hostel["latitude"] - latitude)
                lon_delta = math.radians(hostel["longitude"] - longitude)
                haversine = (
                    math.sin(lat_delta / 2) ** 2
                    + math.cos(math.radians(latitude))
                    * math.cos(math.radians(hostel["latitude"]))
                    * math.sin(lon_delta / 2) ** 2
                )
                distance_km = 6371 * 2 * math.asin(math.sqrt(min(1, haversine)))
                if distance_km > radius_km:
                    continue

            room_rows = _room_vacancy_rows(connection, hostel_id=hostel["id"])
            options: dict[tuple[int, int | None], int] = {}
            for room in room_rows:
                if room["occupied"] >= room["share_count"] or room["reserved_count"]:
                    continue
                if sharing is not None and room["share_count"] != sharing:
                    continue
                rent_paise = room["monthly_rent_paise"] or None
                if max_rent is not None and (
                    rent_paise is None or Decimal(rent_paise) / 100 > max_rent
                ):
                    continue
                key = (room["share_count"], rent_paise)
                options[key] = options.get(key, 0) + room["share_count"] - room["occupied"]
            if not options:
                continue
            contact_phone = (
                decrypt_text(hostel["owner_mobile_ciphertext"])
                if hostel["owner_mobile_ciphertext"]
                else ""
            )
            listings.append(
                {
                    "id": hostel["id"],
                    "name": hostel["name"],
                    "area": area,
                    "distance_km": round(distance_km, 1) if distance_km is not None else None,
                    "photos": photos_by_hostel.get(hostel["id"], []),
                    "available_beds": sum(options.values()),
                    "room_options": [
                        {
                            "sharing": share_count,
                            "rent": rent_paise / 100 if rent_paise else None,
                            "available_beds": beds,
                        }
                        for (share_count, rent_paise), beds in sorted(
                            options.items(),
                            key=lambda option: (
                                option[0][0],
                                option[0][1] if option[0][1] is not None else 0,
                            ),
                        )
                    ],
                    "contact_phone": contact_phone,
                }
            )
    listings.sort(
        key=lambda listing: (
            listing["distance_km"] is None,
            listing["distance_km"] if listing["distance_km"] is not None else 0,
            str(listing["name"]).casefold(),
        )
    )
    return {"hostels": listings}


@app.get("/api/guest/hostels/{hostel_id}/photos/{photo_id}")
def read_guest_hostel_photo(hostel_id: str, photo_id: str) -> Response:
    with database.read_connection() as connection:
        photo = connection.execute(
            "SELECT photo.encrypted_path, photo.media_type FROM hostel_photos photo "
            "JOIN hostels hostel ON hostel.id = photo.hostel_id "
            "WHERE photo.id = ? AND photo.hostel_id = ? "
            "AND hostel.active = 1 AND hostel.public_listing = 1",
            (photo_id, hostel_id),
        ).fetchone()
    if not photo:
        raise HTTPException(status_code=404, detail="Hostel photo not found.")
    return Response(
        content=read_document(photo["encrypted_path"]),
        media_type=photo["media_type"],
        headers={
            "Content-Disposition": 'inline; filename="hostel-photo"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/resident/login/request")
def request_resident_login_code(
    payload: ResidentOtpRequest,
    request: Request,
) -> dict[str, str]:
    if not config.HOSTEL_SMTP_HOST or not config.HOSTEL_SMTP_FROM:
        raise HTTPException(
            status_code=503,
            detail="Resident email sign-in is unavailable until email delivery is configured.",
        )
    email = payload.email
    email_hash = _resident_email_hash(email)
    now = datetime.now(timezone.utc)
    _consume_resident_login_rate_limit("email", email_hash, 5, now)
    _consume_resident_login_rate_limit(
        "ip",
        _public_request_ip_hash(request, "resident-auth-ip"),
        20,
        now,
    )

    resident_id = None
    with database.read_connection() as connection:
        row = connection.execute(
            "SELECT resident.id FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NULL AND resident.retention_purging_at IS NULL "
            "AND hostel.active = 1 AND resident.resident_email_hash = ?",
            (email_hash,),
        ).fetchone()
        if row:
            resident_id = row["id"]

    challenge_id = str(uuid.uuid4())
    code = f"{secrets.randbelow(1_000_000):06d}"
    if resident_id:
        now_text = now.isoformat()
        with database.transaction() as connection:
            connection.execute(
                "UPDATE resident_login_challenges SET consumed_at = ? "
                "WHERE resident_id = ? AND consumed_at IS NULL",
                (now_text, resident_id),
            )
            connection.execute(
                "INSERT INTO resident_login_challenges "
                "(id, resident_id, code_hash, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    challenge_id,
                    resident_id,
                    hash_address(f"resident-login-otp:{challenge_id}:{code}"),
                    (now + timedelta(minutes=5)).isoformat(),
                    now_text,
                ),
            )
        try:
            send_resident_login_code(email, code)
        except (OSError, smtplib.SMTPException, RuntimeError) as error:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE resident_login_challenges SET consumed_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), challenge_id),
                )
            logger.exception("Could not deliver a resident email sign-in code.")
            raise HTTPException(
                status_code=503,
                detail="Could not send the sign-in code to that email. Try again later.",
            ) from error
    return {
        "challenge_id": challenge_id,
        "message": "If this email matches an active resident, a sign-in code has been sent.",
    }


@app.post("/api/resident/login/password")
def login_resident_with_password(
    payload: ResidentPasswordLoginRequest,
    request: Request,
    response: Response,
) -> dict[str, object]:
    email_hash = _resident_email_hash(payload.email)
    now = datetime.now(timezone.utc)
    _consume_resident_login_rate_limit("email", email_hash, 5, now)
    _consume_resident_login_rate_limit(
        "ip",
        _public_request_ip_hash(request, "resident-auth-ip"),
        20,
        now,
    )
    with database.read_connection() as connection:
        resident = connection.execute(
            "SELECT resident.id, resident.password_hash FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NULL AND resident.retention_purging_at IS NULL "
            "AND hostel.active = 1 AND resident.resident_email_hash = ?",
            (email_hash,),
        ).fetchone()
    if not resident or not resident["password_hash"]:
        password_hasher.hash(payload.password)
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    if not verify_password(resident["password_hash"], payload.password):
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")

    now_text = now.isoformat()
    session_token = new_token()
    csrf_token = new_token()
    with database.transaction() as connection:
        active_resident = connection.execute(
            "SELECT resident.password_hash FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.resident_email_hash = ? "
            "AND resident.checked_out_at IS NULL AND resident.retention_purging_at IS NULL "
            "AND hostel.active = 1",
            (resident["id"], email_hash),
        ).fetchone()
        if not active_resident or active_resident["password_hash"] != resident["password_hash"]:
            raise HTTPException(status_code=401, detail="Email or password is incorrect.")
        connection.execute(
            "INSERT INTO resident_login_sessions "
            "(token_hash, resident_id, csrf_token, authentication_method, expires_at, created_at) "
            "VALUES (?, ?, ?, 'password', ?, ?)",
            (
                hash_session_token(session_token),
                resident["id"],
                encrypt_csrf_token(csrf_token),
                (now + timedelta(hours=config.SESSION_HOURS)).isoformat(),
                now_text,
            ),
        )
    response.set_cookie(
        "resident_session",
        session_token,
        max_age=config.SESSION_HOURS * 60 * 60,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return {"csrf_token": csrf_token, "has_password": True, "authentication_method": "password"}


@app.post("/api/resident/login/verify")
def verify_resident_login_code(
    payload: ResidentOtpVerifyRequest,
    response: Response,
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    session_token = None
    csrf_token = None
    resident_name = ""
    has_password = False
    with database.transaction() as connection:
        challenge = connection.execute(
            "SELECT resident_id, code_hash, attempts, expires_at, consumed_at "
            "FROM resident_login_challenges WHERE id = ?",
            (payload.challenge_id,),
        ).fetchone()
        if (
            challenge
            and challenge["consumed_at"] is None
            and challenge["attempts"] < 5
            and challenge["expires_at"] > now_text
        ):
            expected_hash = hash_address(
                f"resident-login-otp:{payload.challenge_id}:{payload.code}"
            )
            if secrets.compare_digest(challenge["code_hash"], expected_hash):
                resident = connection.execute(
                    "SELECT resident.name_ciphertext, resident.password_hash FROM residents resident "
                    "JOIN rooms room ON room.id = resident.room_id "
                    "JOIN floors floor ON floor.id = room.floor_id "
                    "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                    "WHERE resident.id = ? AND resident.checked_out_at IS NULL "
                    "AND resident.retention_purging_at IS NULL AND hostel.active = 1",
                    (challenge["resident_id"],),
                ).fetchone()
                consumed = connection.execute(
                    "UPDATE resident_login_challenges SET consumed_at = ? "
                    "WHERE id = ? AND consumed_at IS NULL AND attempts < 5 AND expires_at > ?",
                    (now_text, payload.challenge_id, now_text),
                )
                if resident and consumed.rowcount == 1:
                    session_token = new_token()
                    csrf_token = new_token()
                    connection.execute(
                        "INSERT INTO resident_login_sessions "
                        "(token_hash, resident_id, csrf_token, authentication_method, expires_at, created_at) "
                        "VALUES (?, ?, ?, 'email_code', ?, ?)",
                        (
                            hash_session_token(session_token),
                            challenge["resident_id"],
                            encrypt_csrf_token(csrf_token),
                            (now + timedelta(hours=config.SESSION_HOURS)).isoformat(),
                            now_text,
                        ),
                    )
                    resident_name = decrypt_text(resident["name_ciphertext"])
                    has_password = bool(resident["password_hash"])
            else:
                attempts = challenge["attempts"] + 1
                connection.execute(
                    "UPDATE resident_login_challenges SET attempts = ?, "
                    "consumed_at = CASE WHEN ? >= 5 THEN ? ELSE consumed_at END "
                    "WHERE id = ? AND consumed_at IS NULL",
                    (attempts, attempts, now_text, payload.challenge_id),
                )
    if not session_token or not csrf_token:
        raise HTTPException(status_code=401, detail="The sign-in code is invalid or has expired.")
    response.set_cookie(
        "resident_session",
        session_token,
        max_age=config.SESSION_HOURS * 60 * 60,
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return {
        "resident": {"name": resident_name},
        "csrf_token": csrf_token,
        "has_password": has_password,
        "authentication_method": "email_code",
    }


@app.put("/api/resident/password")
def set_resident_password(
    payload: ResidentPasswordSetRequest,
    request: Request,
    resident: ResidentContext = Depends(require_resident_write),
) -> dict[str, object]:
    with database.read_connection() as connection:
        resident_row = connection.execute(
            "SELECT password_hash FROM residents WHERE id = ? AND checked_out_at IS NULL "
            "AND retention_purging_at IS NULL",
            (resident["id"],),
        ).fetchone()
    if not resident_row:
        raise HTTPException(status_code=404, detail="Active resident account not found.")
    current_password_hash = resident_row["password_hash"]
    if current_password_hash and resident["authentication_method"] == "password":
        if not payload.current_password or not verify_password(current_password_hash, payload.current_password):
            raise HTTPException(status_code=400, detail="Current password is incorrect.")
    elif resident["authentication_method"] not in {"email_code", "password"}:
        raise HTTPException(status_code=401, detail="Sign in again before changing your password.")

    new_password_hash = hash_password(payload.password)
    raw_session_token = request.cookies.get("resident_session", "")
    session_hash = hash_session_token(raw_session_token)
    with database.transaction() as connection:
        current = connection.execute(
            "SELECT password_hash FROM residents WHERE id = ? AND checked_out_at IS NULL "
            "AND retention_purging_at IS NULL",
            (resident["id"],),
        ).fetchone()
        session = connection.execute(
            "SELECT authentication_method FROM resident_login_sessions "
            "WHERE token_hash = ? AND resident_id = ?",
            (session_hash, resident["id"]),
        ).fetchone()
        if (
            not current
            or current["password_hash"] != current_password_hash
            or not session
            or session["authentication_method"] != resident["authentication_method"]
        ):
            raise HTTPException(status_code=409, detail="Your account changed. Sign in again and retry.")
        connection.execute(
            "UPDATE residents SET password_hash = ? WHERE id = ?",
            (new_password_hash, resident["id"]),
        )
        connection.execute(
            "UPDATE resident_login_sessions SET authentication_method = 'password' WHERE token_hash = ?",
            (session_hash,),
        )
        connection.execute(
            "DELETE FROM resident_login_sessions WHERE resident_id = ? AND token_hash <> ?",
            (resident["id"], session_hash),
        )
        connection.execute(
            "UPDATE resident_login_challenges SET consumed_at = ? "
            "WHERE resident_id = ? AND consumed_at IS NULL",
            (datetime.now(timezone.utc).isoformat(), resident["id"]),
        )
    return {
        "ok": True,
        "has_password": True,
        "authentication_method": "password",
    }


@app.get("/api/resident/session")
def resident_session(
    request: Request,
    resident: ResidentContext = Depends(current_resident),
) -> dict[str, object]:
    return {
        "resident": {"name": resident["name"], "hostel_name": resident["hostel_name"]},
        "csrf_token": request.state.resident_csrf_token,
        "has_password": resident["has_password"],
        "authentication_method": resident["authentication_method"],
    }


@app.post("/api/resident/session/logout")
def resident_logout(
    request: Request,
    response: Response,
    resident: ResidentContext = Depends(require_resident_write),
) -> dict[str, bool]:
    raw_token = request.cookies.get("resident_session", "")
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM resident_login_sessions WHERE token_hash = ?",
            (hash_session_token(raw_token),),
        )
    response.delete_cookie(
        "resident_session",
        path="/",
        httponly=True,
        secure=config.COOKIE_SECURE,
        samesite="lax",
    )
    return {"ok": True}


@app.get("/api/resident/dashboard")
def resident_dashboard(
    resident: ResidentContext = Depends(current_resident),
) -> dict[str, object]:
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    with database.read_connection() as connection:
        row = connection.execute(
            "SELECT resident.amount_due_paise, resident.payment_due_date, "
            "COALESCE(resident.monthly_rent_paise, room.monthly_rent_paise) AS monthly_rent_paise, "
            "resident.joining_date, resident.bed_number, room.room_number, floor.floor_number, "
            "hostel.name AS hostel_name, hostel.address_ciphertext, hostel.owner_mobile_ciphertext "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL "
            "AND resident.retention_purging_at IS NULL AND hostel.active = 1",
            (resident["id"],),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Your resident account is no longer active.")
        payments = connection.execute(
            "SELECT id, amount_paise, effective_date, billing_period, description "
            "FROM resident_account_entries WHERE resident_ref = ? AND entry_type = 'payment' "
            "ORDER BY effective_date DESC, created_at DESC LIMIT 50",
            (resident["id"],),
        ).fetchall()
        menu_rows = connection.execute(
            "SELECT id, title, body, service_date, created_at FROM resident_service_posts "
            "WHERE hostel_id = ? AND kind = 'menu' AND service_date = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (resident["hostel_id"], today),
        ).fetchall()
        announcement_rows = connection.execute(
            "SELECT id, title, body, created_at FROM resident_service_posts "
            "WHERE hostel_id = ? AND kind = 'announcement' "
            "ORDER BY created_at DESC LIMIT 20",
            (resident["hostel_id"],),
        ).fetchall()
        complaint_rows = connection.execute(
            "SELECT complaint.id, complaint.subject_ciphertext, complaint.description_ciphertext, "
            "complaint.status, complaint.owner_note_ciphertext, complaint.created_at, complaint.updated_at, "
            "photo.id AS photo_id FROM resident_complaints complaint "
            "LEFT JOIN resident_complaint_photos photo ON photo.complaint_id = complaint.id "
            "WHERE complaint.resident_id = ? ORDER BY complaint.created_at DESC LIMIT 50",
            (resident["id"],),
        ).fetchall()
        vacate_rows = connection.execute(
            "SELECT id, planned_checkout_date, reason_ciphertext, status, owner_response_ciphertext, "
            "created_at, updated_at "
            "FROM resident_vacate_requests WHERE resident_id = ? "
            "ORDER BY created_at DESC LIMIT 20",
            (resident["id"],),
        ).fetchall()
    payments_data = [
        {
            "id": item["id"],
            "amount_paise": item["amount_paise"],
            "effective_date": item["effective_date"],
            "billing_period": item["billing_period"],
            "description": item["description"],
            "receipt_url": f"/api/resident/receipts/{item['id']}",
        }
        for item in payments
    ]
    return {
        "resident": resident["name"],
        "hostel": row["hostel_name"],
        "room": row["room_number"],
        "floor": row["floor_number"],
        "bed": row["bed_number"],
        "joining_date": row["joining_date"],
        "address": decrypt_text(row["address_ciphertext"]) if row["address_ciphertext"] else "",
        "owner_phone": decrypt_text(row["owner_mobile_ciphertext"]) if row["owner_mobile_ciphertext"] else "",
        "monthly_rent_paise": row["monthly_rent_paise"],
        "balance_paise": row["amount_due_paise"],
        "rent_status": "paid" if row["amount_due_paise"] == 0 else "pending",
        "due_date": row["payment_due_date"],
        "payments": payments_data,
        "menu": [
            {"id": item["id"], "title": item["title"], "body": item["body"], "service_date": item["service_date"]}
            for item in menu_rows
        ],
        "announcements": [
            {"id": item["id"], "title": item["title"], "body": item["body"], "created_at": item["created_at"]}
            for item in announcement_rows
        ],
        "complaints": [
            {
                "id": item["id"],
                "subject": decrypt_text(item["subject_ciphertext"]),
                "description": decrypt_text(item["description_ciphertext"]),
                "status": item["status"],
                "owner_note": decrypt_text(item["owner_note_ciphertext"]),
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                "photo_url": f"/api/resident/complaints/{item['id']}/photo" if item["photo_id"] else None,
            }
            for item in complaint_rows
        ],
        "vacate_requests": [
            {
                "id": item["id"],
                "planned_checkout_date": item["planned_checkout_date"],
                "reason": decrypt_text(item["reason_ciphertext"]),
                "status": item["status"],
                "owner_response": decrypt_text(item["owner_response_ciphertext"]),
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
            }
            for item in vacate_rows
        ],
    }


@app.get("/api/resident/receipts/{entry_id}")
def download_resident_receipt(
    entry_id: str,
    resident: ResidentContext = Depends(current_resident),
) -> Response:
    with database.read_connection() as connection:
        entry = connection.execute(
            "SELECT entry.amount_paise, entry.effective_date, entry.billing_period, entry.description, "
            "entry.resident_name_ciphertext, entry.floor_number, entry.room_number, entry.bed_number, "
            "hostel.name AS hostel_name FROM resident_account_entries entry "
            "JOIN hostels hostel ON hostel.id = entry.hostel_id "
            "WHERE entry.id = ? AND entry.resident_ref = ? AND entry.entry_type = 'payment'",
            (entry_id, resident["id"]),
        ).fetchone()
    if not entry:
        raise HTTPException(status_code=404, detail="Payment receipt not found.")
    receipt = (
        "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width\"><title>Rent receipt</title>"
        "<style>body{font:16px system-ui;max-width:640px;margin:40px auto;padding:24px;color:#17231d}"
        "main{border:1px solid #ccd4ce;border-radius:16px;padding:28px}h1{margin-top:0}"
        "strong{float:right}small{color:#59645e}</style><main><small>HAVEN HOSTEL · PAYMENT RECEIPT</small>"
        "<h1>Rent payment received</h1>"
        f"<p>Resident<strong>{html.escape(decrypt_text(entry['resident_name_ciphertext']))}</strong></p>"
        f"<p>Hostel<strong>{html.escape(entry['hostel_name'])}</strong></p>"
        f"<p>Room / bed<strong>{html.escape(str(entry['room_number']))} / {entry['bed_number']}</strong></p>"
        f"<p>Floor<strong>{entry['floor_number']}</strong></p>"
        f"<p>Billing period<strong>{html.escape(entry['billing_period'])}</strong></p>"
        f"<p>Payment date<strong>{html.escape(entry['effective_date'])}</strong></p>"
        f"<p>Description<strong>{html.escape(entry['description'])}</strong></p>"
        f"<hr><p>Amount received<strong>₹{entry['amount_paise'] / 100:,.2f}</strong></p>"
        "<small>Keep this receipt for your records.</small></main></html>"
    )
    return Response(
        content=receipt,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="rent-receipt-{entry_id}.html"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/resident/complaints", status_code=201)
async def create_resident_complaint(
    subject: str = Form(min_length=3, max_length=120),
    description: str = Form(min_length=5, max_length=2000),
    photo: UploadFile | None = File(default=None),
    resident: ResidentContext = Depends(require_resident_write),
) -> dict[str, str]:
    image = await read_optional_image(photo, "Complaint photo")
    encrypted_path = await asyncio.to_thread(save_encrypted_document, image[0]) if image else None
    complaint_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO resident_complaints "
                "(id, resident_id, hostel_id, subject_ciphertext, description_ciphertext, "
                "owner_note_ciphertext, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    complaint_id,
                    resident["id"],
                    resident["hostel_id"],
                    encrypt_text(subject.strip()),
                    encrypt_text(description.strip()),
                    encrypt_text(""),
                    now,
                    now,
                ),
            )
            if encrypted_path and image:
                connection.execute(
                    "INSERT INTO resident_complaint_photos "
                    "(id, complaint_id, encrypted_path, media_type, created_at) VALUES (?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), complaint_id, encrypted_path, image[1], now),
                )
    except Exception:
        if encrypted_path:
            try:
                await asyncio.to_thread(remove_encrypted_document, encrypted_path)
            except Exception:
                logger.exception("Could not remove an unreferenced resident complaint photo.")
        raise
    return {"id": complaint_id, "status": "open"}


@app.get("/api/resident/complaints/{complaint_id}/photo")
def resident_complaint_photo(
    complaint_id: str,
    resident: ResidentContext = Depends(current_resident),
) -> Response:
    with database.read_connection() as connection:
        photo = connection.execute(
            "SELECT photo.encrypted_path, photo.media_type FROM resident_complaint_photos photo "
            "JOIN resident_complaints complaint ON complaint.id = photo.complaint_id "
            "WHERE complaint.id = ? AND complaint.resident_id = ?",
            (complaint_id, resident["id"]),
        ).fetchone()
    if not photo:
        raise HTTPException(status_code=404, detail="Complaint photo not found.")
    return Response(
        content=read_document(photo["encrypted_path"]),
        media_type=photo["media_type"],
        headers={
            "Content-Disposition": 'inline; filename="complaint-photo"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/resident/vacate-requests", status_code=201)
def create_resident_vacate_request(
    payload: ResidentVacateRequest,
    resident: ResidentContext = Depends(require_resident_write),
) -> dict[str, str]:
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    if payload.planned_checkout_date <= today:
        raise HTTPException(status_code=422, detail="Choose a future vacate date.")
    now = datetime.now(timezone.utc).isoformat()
    request_id = str(uuid.uuid4())
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO resident_vacate_requests "
                "(id, resident_id, hostel_id, planned_checkout_date, reason_ciphertext, "
                "owner_response_ciphertext, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    resident["id"],
                    resident["hostel_id"],
                    payload.planned_checkout_date.isoformat(),
                    encrypt_text(payload.reason.strip()),
                    encrypt_text(""),
                    now,
                    now,
                ),
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(
            status_code=409,
            detail="You already have a pending vacate request. Wait for the owner to respond.",
        ) from error
    return {"id": request_id, "status": "pending"}


@app.get("/api/owner/resident-services")
def owner_resident_services(
    staff: dict[str, str] = Depends(require_admin_read),
) -> dict[str, object]:
    with database.read_connection() as connection:
        hostels = connection.execute(
            "SELECT id, name FROM hostels WHERE owner_id = ? AND active = 1 ORDER BY name",
            (staff["owner_id"],),
        ).fetchall()
        posts = connection.execute(
            "SELECT post.id, post.hostel_id, hostel.name AS hostel_name, post.kind, post.title, "
            "post.body, post.service_date, post.created_at FROM resident_service_posts post "
            "JOIN hostels hostel ON hostel.id = post.hostel_id "
            "WHERE hostel.owner_id = ? AND hostel.active = 1 "
            "ORDER BY post.created_at DESC LIMIT 100",
            (staff["owner_id"],),
        ).fetchall()
        complaints = connection.execute(
            "SELECT complaint.id, complaint.hostel_id, hostel.name AS hostel_name, "
            "resident.name_ciphertext, room.room_number, resident.bed_number, "
            "complaint.subject_ciphertext, complaint.description_ciphertext, complaint.status, "
            "complaint.owner_note_ciphertext, complaint.created_at, "
            "complaint.updated_at, photo.id AS photo_id FROM resident_complaints complaint "
            "JOIN hostels hostel ON hostel.id = complaint.hostel_id "
            "JOIN residents resident ON resident.id = complaint.resident_id "
            "JOIN rooms room ON room.id = resident.room_id "
            "LEFT JOIN resident_complaint_photos photo ON photo.complaint_id = complaint.id "
            "WHERE hostel.owner_id = ? AND hostel.active = 1 "
            "ORDER BY CASE complaint.status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END, "
            "complaint.created_at DESC LIMIT 100",
            (staff["owner_id"],),
        ).fetchall()
        vacate_requests = connection.execute(
            "SELECT request.id, request.hostel_id, hostel.name AS hostel_name, "
            "resident.name_ciphertext, room.room_number, resident.bed_number, "
            "request.planned_checkout_date, request.reason_ciphertext, request.status, "
            "request.owner_response_ciphertext, "
            "request.created_at, request.updated_at FROM resident_vacate_requests request "
            "JOIN hostels hostel ON hostel.id = request.hostel_id "
            "JOIN residents resident ON resident.id = request.resident_id "
            "JOIN rooms room ON room.id = resident.room_id "
            "WHERE hostel.owner_id = ? AND hostel.active = 1 "
            "ORDER BY CASE request.status WHEN 'pending' THEN 0 ELSE 1 END, request.created_at DESC LIMIT 100",
            (staff["owner_id"],),
        ).fetchall()
    return {
        "hostels": [{"id": item["id"], "name": item["name"]} for item in hostels],
        "posts": [dict(item) for item in posts],
        "complaints": [
            {
                "id": item["id"],
                "hostel_id": item["hostel_id"],
                "hostel_name": item["hostel_name"],
                "resident_name": decrypt_text(item["name_ciphertext"]),
                "room": item["room_number"],
                "bed": item["bed_number"],
                "subject": decrypt_text(item["subject_ciphertext"]),
                "description": decrypt_text(item["description_ciphertext"]),
                "status": item["status"],
                "owner_note": decrypt_text(item["owner_note_ciphertext"]),
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                "photo_url": f"/api/owner/resident-complaints/{item['id']}/photo" if item["photo_id"] else None,
            }
            for item in complaints
        ],
        "vacate_requests": [
            {
                "id": item["id"],
                "hostel_id": item["hostel_id"],
                "hostel_name": item["hostel_name"],
                "resident_name": decrypt_text(item["name_ciphertext"]),
                "room": item["room_number"],
                "bed": item["bed_number"],
                "planned_checkout_date": item["planned_checkout_date"],
                "reason": decrypt_text(item["reason_ciphertext"]),
                "status": item["status"],
                "owner_response": decrypt_text(item["owner_response_ciphertext"]),
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
            }
            for item in vacate_requests
        ],
    }


@app.post("/api/owner/resident-service-posts", status_code=201)
def create_resident_service_post(
    payload: ResidentServicePostRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    if payload.kind == "announcement" and payload.service_date is not None:
        raise HTTPException(status_code=422, detail="Announcements do not use a menu date.")
    now = datetime.now(timezone.utc).isoformat()
    post_id = str(uuid.uuid4())
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (payload.hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        connection.execute(
            "INSERT INTO resident_service_posts "
            "(id, hostel_id, kind, title, body, service_date, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                post_id,
                payload.hostel_id,
                payload.kind,
                payload.title.strip(),
                payload.body.strip(),
                payload.service_date.isoformat() if payload.service_date else None,
                staff["id"],
                now,
            ),
        )
        database.write_audit(
            connection,
            staff["id"],
            f"resident_service.{payload.kind}.create",
            "resident_service_post",
            post_id,
            {"hostel_id": payload.hostel_id},
        )
    return {"id": post_id}


@app.delete("/api/owner/resident-service-posts/{post_id}")
def delete_resident_service_post(
    post_id: str,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, bool]:
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT post.id FROM resident_service_posts post "
            "JOIN hostels hostel ON hostel.id = post.hostel_id "
            "WHERE post.id = ? AND hostel.owner_id = ?",
            (post_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Resident service post not found.")
        connection.execute("DELETE FROM resident_service_posts WHERE id = ?", (post_id,))
        database.write_audit(
            connection,
            staff["id"],
            "resident_service_post.delete",
            "resident_service_post",
            post_id,
            {},
        )
    return {"ok": True}


@app.patch("/api/owner/resident-complaints/{complaint_id}")
def update_resident_complaint(
    complaint_id: str,
    payload: ResidentComplaintStatusRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT complaint.status FROM resident_complaints complaint "
            "JOIN hostels hostel ON hostel.id = complaint.hostel_id "
            "WHERE complaint.id = ? AND hostel.owner_id = ? AND hostel.active = 1",
            (complaint_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Resident complaint not found.")
        connection.execute(
            "UPDATE resident_complaints SET status = ?, owner_note_ciphertext = ?, updated_at = ? WHERE id = ?",
            (payload.status, encrypt_text(payload.owner_note.strip()), now, complaint_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "resident_complaint.update",
            "resident_complaint",
            complaint_id,
            {"status": payload.status},
        )
    return {"id": complaint_id, "status": payload.status}


@app.get("/api/owner/resident-complaints/{complaint_id}/photo")
def owner_resident_complaint_photo(
    complaint_id: str,
    staff: dict[str, str] = Depends(current_staff),
) -> Response:
    with database.read_connection() as connection:
        photo = connection.execute(
            "SELECT photo.encrypted_path, photo.media_type FROM resident_complaint_photos photo "
            "JOIN resident_complaints complaint ON complaint.id = photo.complaint_id "
            "JOIN hostels hostel ON hostel.id = complaint.hostel_id "
            "WHERE complaint.id = ? AND hostel.owner_id = ?",
            (complaint_id, staff["owner_id"]),
        ).fetchone()
    if not photo:
        raise HTTPException(status_code=404, detail="Complaint photo not found.")
    return Response(
        content=read_document(photo["encrypted_path"]),
        media_type=photo["media_type"],
        headers={
            "Content-Disposition": 'inline; filename="complaint-photo"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.patch("/api/owner/resident-vacate-requests/{request_id}")
def update_resident_vacate_request(
    request_id: str,
    payload: ResidentVacateStatusRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT request.resident_id, request.planned_checkout_date, request.status "
            "FROM resident_vacate_requests request "
            "JOIN hostels hostel ON hostel.id = request.hostel_id "
            "WHERE request.id = ? AND hostel.owner_id = ? AND hostel.active = 1",
            (request_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Vacate request not found.")
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail="This vacate request has already been handled.")
        resident = connection.execute(
            "SELECT checked_out_at FROM residents WHERE id = ?",
            (row["resident_id"],),
        ).fetchone()
        if not resident or resident["checked_out_at"] is not None:
            raise HTTPException(status_code=409, detail="The resident is no longer active.")
        connection.execute(
            "UPDATE resident_vacate_requests SET status = ?, owner_response_ciphertext = ?, updated_at = ? WHERE id = ?",
            (payload.status, encrypt_text(payload.owner_response.strip()), now, request_id),
        )
        if payload.status == "approved":
            connection.execute(
                "UPDATE residents SET planned_checkout_date = ? WHERE id = ? AND checked_out_at IS NULL",
                (row["planned_checkout_date"], row["resident_id"]),
            )
        database.write_audit(
            connection,
            staff["id"],
            "resident_vacate_request.update",
            "resident_vacate_request",
            request_id,
            {"status": payload.status},
        )
    return {"id": request_id, "status": payload.status}


@app.post("/api/bookings/create", status_code=201)
def create_booking(payload: BookingCreateRequest, request: Request) -> dict[str, object]:
    return _reserve_booking(
        name=payload.name,
        phone=payload.phone,
        sharing_needed=payload.sharing_needed,
        budget=payload.budget,
        visit_time=payload.visit_time,
        hostel_id=payload.hostel_id,
        source_ip_hash=_public_booking_ip_hash(request),
    )


@app.get("/api/monthly-reports/settings")
def get_monthly_report_settings(
    staff: dict[str, str] = Depends(require_admin_read),
) -> dict[str, object]:
    with database.read_connection() as connection:
        rows = connection.execute(
            "SELECT hostel.id, hostel.name, settings.email_recipients_ciphertext, "
            "settings.whatsapp_number_ciphertext FROM hostels hostel "
            "LEFT JOIN monthly_report_settings settings ON settings.hostel_id = hostel.id "
            "WHERE hostel.owner_id = ? AND hostel.active = 1 ORDER BY hostel.name",
            (staff["owner_id"],),
        ).fetchall()
        deliveries = connection.execute(
            "SELECT delivery.hostel_id, delivery.report_year, delivery.report_month, "
            "delivery.channel, delivery.status, delivery.error_message, delivery.sent_at "
            "FROM monthly_report_deliveries delivery JOIN hostels hostel ON hostel.id = delivery.hostel_id "
            "WHERE hostel.owner_id = ? ORDER BY delivery.created_at DESC",
            (staff["owner_id"],),
        ).fetchall()
    latest_by_channel = {}
    for delivery in deliveries:
        key = (delivery["hostel_id"], delivery["channel"])
        if key not in latest_by_channel:
            latest_by_channel[key] = {
                "report_year": delivery["report_year"],
                "report_month": delivery["report_month"],
                "channel": delivery["channel"],
                "status": delivery["status"],
                "error_message": delivery["error_message"],
                "sent_at": delivery["sent_at"],
            }
    return {
        "hostels": [
            {
                "id": row["id"],
                "name": row["name"],
                "email_recipients": (
                    decrypt_text(row["email_recipients_ciphertext"])
                    if row["email_recipients_ciphertext"]
                    else ""
                ),
                "whatsapp_number": (
                    decrypt_text(row["whatsapp_number_ciphertext"])
                    if row["whatsapp_number_ciphertext"]
                    else ""
                ),
            }
            for row in rows
        ],
        "latest_deliveries": [
            {"hostel_id": hostel_id, **delivery}
            for (hostel_id, _), delivery in latest_by_channel.items()
        ],
        "email_ready": bool(config.HOSTEL_SMTP_HOST and config.HOSTEL_SMTP_FROM),
        "whatsapp_template_ready": bool(
            config.WHATSAPP_ACCESS_TOKEN
            and config.WHATSAPP_PHONE_NUMBER_ID
            and config.WHATSAPP_MONTHLY_REPORT_TEMPLATE
        ),
    }


def current_hostel_terms(hostel: sqlite3.Row) -> dict[str, object]:
    version_number = int(hostel["terms_version"] or 1)
    return {
        "terms_text": hostel["terms_text"] or DEFAULT_REGISTRATION_TERMS,
        "terms_version": f"hostel-rules-v{version_number}",
        "terms_revision": version_number,
    }


@app.get("/api/hostels/{hostel_id}/terms")
def get_hostel_terms(
    hostel_id: str,
    staff: dict[str, str] = Depends(require_admin_read),
) -> dict[str, object]:
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT id, terms_text, terms_version FROM hostels "
            "WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
    if not hostel:
        raise HTTPException(status_code=404, detail="Active hostel not found.")
    return current_hostel_terms(hostel)


@app.put("/api/hostels/{hostel_id}/terms")
def save_hostel_terms(
    hostel_id: str,
    payload: HostelTermsRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        hostel = connection.execute(
            "UPDATE hostels SET terms_text = ?, terms_version = terms_version + 1 "
            "WHERE id = ? AND owner_id = ? AND active = 1 "
            "RETURNING id, terms_text, terms_version",
            (payload.terms_text, hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        database.write_audit(
            connection,
            staff["id"],
            "hostel.terms.updated",
            "hostel",
            hostel_id,
            {"terms_revision": hostel["terms_version"], "character_count": len(payload.terms_text)},
        )
    return {"status": "saved", **current_hostel_terms(hostel)}


@app.put("/api/hostels/{hostel_id}/monthly-report-settings")
def save_monthly_report_settings(
    hostel_id: str,
    payload: MonthlyReportSettingsRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    email_addresses = _validated_report_emails(payload.email_recipients)
    whatsapp_number = _normalize_phone(payload.whatsapp_number)
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        connection.execute(
            "INSERT INTO monthly_report_settings "
            "(hostel_id, email_recipients_ciphertext, whatsapp_number_ciphertext, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(hostel_id) DO UPDATE SET "
            "email_recipients_ciphertext = excluded.email_recipients_ciphertext, "
            "whatsapp_number_ciphertext = excluded.whatsapp_number_ciphertext, "
            "updated_by = excluded.updated_by, updated_at = excluded.updated_at",
            (
                hostel_id,
                encrypt_text(", ".join(email_addresses)),
                encrypt_text(whatsapp_number),
                staff["id"],
                now,
            ),
        )
        database.write_audit(
            connection,
            staff["id"],
            "monthly_report.settings_updated",
            "hostel",
            hostel_id,
            {"email_recipient_count": len(email_addresses), "whatsapp_configured": True},
        )
    return {"status": "saved"}


@app.get("/api/hostels/{hostel_id}/reports/annual.xlsx")
def download_annual_hostel_report(
    hostel_id: str,
    year: int = Query(ge=2000, le=2100),
    staff: dict[str, str] = Depends(require_admin_read),
) -> Response:
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT id, name FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        content = build_annual_workbook(connection, hostel_id, year)
    with database.transaction() as connection:
        database.write_audit(
            connection,
            staff["id"],
            "monthly_report.downloaded",
            "hostel",
            hostel_id,
            {"report_year": year},
        )
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", hostel["name"]).strip("-") or "Hostel"
    return Response(
        content=content,
        media_type=REPORT_MIME_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}-Report-{year}.xlsx"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/bookings")
def list_bookings(staff: dict[str, str] = Depends(current_staff)) -> list[dict[str, object]]:
    with database.read_connection() as connection:
        now = datetime.now(timezone.utc).isoformat()
        rows = connection.execute(
            "SELECT booking.*, room.room_number, room.monthly_rent_paise, floor.floor_number, "
            "hostel.name AS hostel_name FROM bookings booking "
            "JOIN rooms room ON room.id = booking.room_id_reserved "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE booking.owner_id = ? AND booking.status = 'visit_booked' AND booking.cancelled_at IS NULL "
            "AND booking.reservation_expires_at > ? ORDER BY booking.visit_time, booking.created_at",
            (staff["owner_id"], now),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "student_name": decrypt_text(row["student_name"]),
            "phone": decrypt_text(row["phone"]),
            "sharing_needed": row["sharing_needed"],
            "budget": row["budget"] / 100 if row["budget"] is not None else None,
            "visit_time": row["visit_time"],
            "reservation_expires_at": row["reservation_expires_at"],
            "room_id": row["room_id_reserved"],
            "room_number": row["room_number"],
            "hostel_name": row["hostel_name"],
            "floor_number": row["floor_number"],
            "monthly_rent_paise": row["monthly_rent_paise"],
        }
        for row in rows
    ]


@app.post("/api/bookings/confirm/{booking_id}")
def confirm_booking(
    booking_id: str,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    joined = now.date()
    payment_due = due_date_after_one_month(joined)
    resident_id = str(uuid.uuid4())
    with database.transaction() as connection:
        booking = connection.execute(
            "SELECT booking.*, room.share_count, room.monthly_rent_paise, room.room_number, "
            "hostel.name AS hostel_name, floor.floor_number FROM bookings booking "
            "JOIN rooms room ON room.id = booking.room_id_reserved "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE booking.id = ? AND booking.owner_id = ? AND booking.status = 'visit_booked' "
            "AND booking.cancelled_at IS NULL AND booking.reservation_expires_at > ? AND room.active = 1 "
            "AND hostel.active = 1",
            (booking_id, staff["owner_id"], now.isoformat()),
        ).fetchone()
        if not booking:
            raise HTTPException(status_code=404, detail="Active booking not found or its reservation expired.")
        bed_rows = connection.execute(
            "SELECT bed_number FROM residents WHERE room_id = ? AND checked_out_at IS NULL ORDER BY bed_number",
            (booking["room_id_reserved"],),
        ).fetchall()
        occupied_beds = {row["bed_number"] for row in bed_rows}
        bed_number = next(
            (number for number in range(1, booking["share_count"] + 1) if number not in occupied_beds),
            None,
        )
        if bed_number is None:
            raise HTTPException(status_code=409, detail="No bed remains available in the reserved room.")
        other_booking = connection.execute(
            "SELECT 1 FROM bookings WHERE room_id_reserved = ? AND id <> ? AND status = 'visit_booked' "
            "AND cancelled_at IS NULL AND reservation_expires_at > ? LIMIT 1",
            (booking["room_id_reserved"], booking_id, now.isoformat()),
        ).fetchone()
        if other_booking:
            raise HTTPException(status_code=409, detail="Another active booking already holds this room.")
        rent_paise = booking["monthly_rent_paise"]
        connection.execute(
            "INSERT INTO residents (id, owner_id, name_ciphertext, mobile_ciphertext, aadhaar_ciphertext, room_id, "
            "bed_number, joining_date, payment_due_date, next_rent_charge_date, payment_status, "
            "amount_due_paise, created_by, created_at) "
            "VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 'unpaid', ?, ?, ?)",
            (
                resident_id,
                staff["owner_id"],
                booking["student_name"],
                booking["phone"],
                booking["room_id_reserved"],
                bed_number,
                joined.isoformat(),
                payment_due.isoformat(),
                next_future_due_date(payment_due, datetime.now(ZoneInfo("Asia/Kolkata")).date()).isoformat(),
                rent_paise,
                staff["id"],
                now.isoformat(),
            ),
        )
        if rent_paise > 0:
            _record_resident_account_entry(
                connection,
                resident_id,
                "charge",
                rent_paise,
                rent_paise,
                joined,
                staff["id"],
                "Initial rent at check-in",
            )
        connection.execute(
            "UPDATE bookings SET status = 'joined', reservation_expires_at = NULL, source_ip_hash = NULL, resident_id = ?, "
            "confirmed_by = ?, updated_at = ? WHERE id = ?",
            (resident_id, staff["id"], now.isoformat(), booking_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "resident.checkin",
            "resident",
            resident_id,
            {
                "room": booking["room_number"],
                "room_id": booking["room_id_reserved"],
                "room_number": booking["room_number"],
                "hostel_name": booking["hostel_name"],
                "floor_number": booking["floor_number"],
                "bed_number": bed_number,
                "payment_status": "unpaid",
                "amount_due_paise": rent_paise,
                "payment_due_date": payment_due.isoformat(),
            },
        )
        database.write_audit(connection, staff["id"], "booking.joined", "booking", booking_id)
    return {"booking_id": booking_id, "resident_id": resident_id}


@app.delete("/api/bookings/{booking_id}")
def cancel_booking(
    booking_id: str,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        booking = connection.execute(
            "SELECT id FROM bookings WHERE id = ? AND owner_id = ? AND status = 'visit_booked' "
            "AND cancelled_at IS NULL",
            (booking_id, staff["owner_id"]),
        ).fetchone()
        if not booking:
            raise HTTPException(status_code=404, detail="Active booking not found.")
        connection.execute(
            "UPDATE bookings SET status = 'enquiry', cancelled_at = ?, room_id_reserved = NULL, "
            "reservation_expires_at = NULL, source_ip_hash = NULL, updated_at = ? WHERE id = ?",
            (now, now, booking_id),
        )
        database.write_audit(connection, staff["id"], "booking.cancel", "booking", booking_id)
    return {"status": "cancelled"}


@app.patch("/api/rooms/{room_id}/rent")
def update_room_rent(
    room_id: str,
    payload: RoomRentRequest,
    staff: dict[str, str] = Depends(require_platform_write),
) -> dict[str, int | str]:
    rent_paise = rent_to_paise(str(payload.monthly_rent))
    with database.transaction() as connection:
        room = connection.execute(
            "SELECT room.id, room.room_number FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id WHERE room.id = ? AND room.active = 1 "
            "AND hostel.active = 1",
            (room_id,),
        ).fetchone()
        if not room:
            raise HTTPException(status_code=404, detail="Active room not found.")
        connection.execute("UPDATE rooms SET monthly_rent_paise = ? WHERE id = ?", (rent_paise, room_id))
        database.write_audit(
            connection,
            None,
            "room.rent_updated",
            "room",
            room_id,
            {"monthly_rent_paise": rent_paise, "updated_by": staff["username"]},
        )
    return {"room_id": room_id, "room_number": room["room_number"], "monthly_rent_paise": rent_paise}


@app.get("/api/qr/{hostel_id}")
def vacancy_qr(
    hostel_id: str,
    download: bool = False,
    staff: dict[str, str] = Depends(current_staff),
) -> Response:
    if staff["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    if not config.WHATSAPP_BUSINESS_NUMBER or not config.WHATSAPP_BUSINESS_NUMBER.isdigit():
        raise HTTPException(status_code=503, detail="Configure WHATSAPP_BUSINESS_NUMBER to generate the vacancy QR.")
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (hostel_id, staff["owner_id"]),
        ).fetchone()
    if not hostel:
        raise HTTPException(status_code=404, detail="Active hostel not found.")
    import qrcode

    message = f"Hi CHECK VACANCY HOSTELID_{hostel_id}"
    qr_url = f"https://wa.me/{config.WHATSAPP_BUSINESS_NUMBER}?text={quote(message)}"
    image = qrcode.make(qr_url, box_size=12, border=2)
    output = BytesIO()
    image.save(output, format="PNG")
    headers = {"Cache-Control": "private, max-age=300"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="hostel-{hostel_id}.png"'
    return Response(content=output.getvalue(), media_type="image/png", headers=headers)


def _detect_message_language(message: str) -> str:
    if re.search(r"[\u0c00-\u0c7f]", message):
        return "te"
    if re.search(r"[\u0900-\u097f]", message):
        return "hi"
    if re.search(r"\b(khali|chahiye|batao|kitna|hai|mera|naam|karna|room|ke liye)\b", message, re.I):
        return "hinglish"
    return "en"


WHATSAPP_COPY = {
    "en": {
        "vacancy": "{hostel}: Available monthly rates: {sharing_prices}. Which sharing do you need?",
        "options": "{hostel}: rooms with {sharing}: {rooms}. To reserve one, send your name and preferred visit time.",
        "ask_preferences": "Which sharing do you need? Available monthly rates: {sharing_prices}.",
        "ask_name_time": "Send your name and preferred visit time to reserve a room.",
        "ask_name": "Please send your name so I can book the visit.",
        "ask_time": "What time would you like to visit?",
        "no_rooms": "There are no matching vacant rooms right now. Please check again later.",
        "choose_hostel": "Please scan the vacancy QR at your hostel so I can show its rooms.",
        "booked": "Booking done for {time}, Room {room} reserved for 24 hours.",
    },
    "hinglish": {
        "vacancy": "{hostel}: Monthly rates: {sharing_prices}. Aapko kitni sharing chahiye?",
        "options": "{hostel}: {sharing} wale rooms: {rooms}. Reserve karne ke liye apna naam aur visit time bhejo.",
        "ask_preferences": "Kaunsi sharing chahiye? Monthly rates: {sharing_prices}.",
        "ask_name_time": "Room reserve karne ke liye apna naam aur visit time bhejo.",
        "ask_name": "Booking ke liye apna naam bhejo.",
        "ask_time": "Aap kis time visit karna chahenge?",
        "no_rooms": "Abhi matching vacant room nahi hai. Thodi der baad phir check karein.",
        "choose_hostel": "Apne hostel ka vacancy QR scan karein, phir main usi hostel ke rooms dikhaunga.",
        "booked": "{time} ke liye booking done, Room {room} 24 hours ke liye reserved hai.",
    },
    "hi": {
        "vacancy": "{hostel}: मासिक किराया: {sharing_prices}। आपको कितनी sharing चाहिए?",
        "options": "{hostel}: {sharing} वाले कमरे: {rooms}। बुकिंग के लिए अपना नाम और आने का समय भेजें।",
        "ask_preferences": "कौन-सी sharing चाहिए? मासिक किराया: {sharing_prices}।",
        "ask_name_time": "कमरा reserve करने के लिए अपना नाम और आने का समय भेजें।",
        "ask_name": "बुकिंग के लिए अपना नाम भेजें।",
        "ask_time": "आप किस समय आना चाहेंगे?",
        "no_rooms": "अभी matching कमरा खाली नहीं है। कृपया थोड़ी देर बाद फिर पूछें।",
        "choose_hostel": "अपने hostel का vacancy QR scan करें, ताकि मैं उसी hostel के कमरे दिखा सकूँ।",
        "booked": "{time} के लिए booking हो गई। कमरा {room} 24 घंटे के लिए reserve है।",
    },
    "te": {
        "vacancy": "{hostel}: నెలవారీ అద్దె: {sharing_prices}. మీకు ఎన్ని sharing కావాలి?",
        "options": "{hostel}: {sharing} గదులు: {rooms}. బుక్ చేయడానికి మీ పేరు, రావాల్సిన సమయం పంపండి.",
        "ask_preferences": "మీకు ఎన్ని sharing కావాలి? నెలవారీ అద్దె: {sharing_prices}.",
        "ask_name_time": "గదిని reserve చేయడానికి మీ పేరు, రావాల్సిన సమయం పంపండి.",
        "ask_name": "బుకింగ్ కోసం మీ పేరు పంపండి.",
        "ask_time": "మీరు ఏ సమయంలో రావాలనుకుంటున్నారు?",
        "no_rooms": "ప్రస్తుతం సరిపోయే ఖాళీ గది లేదు. కొంతసేపటి తర్వాత మళ్లీ చూడండి.",
        "choose_hostel": "ఆ హాస్టల్ గదుల వివరాల కోసం గేట్ వద్ద ఉన్న vacancy QR స్కాన్ చేయండి.",
        "booked": "{time} కోసం బుకింగ్ పూర్తైంది. గది {room} 24 గంటలు reserve చేయబడింది.",
    },
}


def _whatsapp_text(language: str, key: str, **values: object) -> str:
    return WHATSAPP_COPY[language][key].format(**values)


def _whatsapp_sharing_prices(vacant_rooms: list[dict[str, object]]) -> str:
    prices_by_floor_share: dict[tuple[str, int], set[int]] = {}
    floor_shares_without_prices: set[tuple[str, int]] = set()
    for room in vacant_rooms:
        share_count = int(room["share_count"])
        floor_type = str(room.get("floor_type") or "standard")
        key = (floor_type, share_count)
        rent = room["rent"]
        if isinstance(rent, (int, float)) and rent > 0:
            prices_by_floor_share.setdefault(key, set()).add(int(rent))
        else:
            floor_shares_without_prices.add(key)

    price_options = []
    floor_labels = {
        "basement": "Basement",
        "ground": "Ground floor",
        "standard": "Standard floor",
        "penthouse": "Pent house",
    }
    for floor_type, share_count in sorted(set(prices_by_floor_share) | floor_shares_without_prices):
        key = (floor_type, share_count)
        prices = sorted(prices_by_floor_share.get(key, set()))
        if not prices:
            price_text = "price not set"
        elif len(prices) == 1:
            price_text = f"Rs {prices[0]:,}/month"
        else:
            price_text = f"Rs {prices[0]:,}-{prices[-1]:,}/month"
        if prices and key in floor_shares_without_prices:
            price_text += " (some rents not set)"
        floor_label = floor_labels.get(floor_type, floor_type.replace("_", " ").title())
        price_options.append(f"{share_count} sharing: {price_text} ({floor_label})")
    return "; ".join(price_options)


def _parse_sharing(message: str) -> int | None:
    match = re.search(r"\b(1\d|\d)\s*(?:sharing|share|seater|bed|sharing-ல?)\b", message, re.I)
    return int(match.group(1)) if match else None


def _parse_budget(message: str) -> Decimal | None:
    patterns = (
        r"(?:₹|rs\.?|rupees?|budget\s*(?:is|:)?|under|upto|up to)\s*([\d,]+(?:\.\d+)?)\s*(k)?",
        r"\b([\d.]+)\s*k\b",
        r"\b([\d,]{4,7})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, message, re.I)
        if match:
            try:
                amount = Decimal(match.group(1).replace(",", ""))
                if len(match.groups()) > 1 and match.group(2):
                    amount *= 1000
                if Decimal("0") < amount <= Decimal("1000000"):
                    return amount
            except InvalidOperation:
                pass
    return None


def _parse_booking_name(message: str) -> str | None:
    match = re.search(
        r"(?:my name is|i am|name(?: is)?\s*[:=-]?|mera naam|naam hai|मेरा नाम|मेरा नाम है|నా పేరు)\s+(.+?)"
        r"(?=,|\.|!|\b(?:visit|at|time|today|tomorrow|kal)\b|$)",
        message,
        re.I,
    )
    if match:
        name = re.sub(r"\s+(?:and|visit)$", "", match.group(1).strip(), flags=re.I)
        return name[:80] or None
    time_match = re.search(r"\b(?:at\s*)?\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b", message, re.I)
    if time_match:
        candidate = message[:time_match.start()].strip(" ,.-")
        candidate = re.sub(r"^(?:name\s*[:=-]?|i am)\s*", "", candidate, flags=re.I)
        if 1 <= len(candidate.split()) <= 3 and not re.search(
            r"\b(?:budget|sharing|share|room|visit|today|tomorrow|at|and|my|want|need)\b|\d",
            candidate,
            re.I,
        ):
            return candidate[:80]
    return None


def _parse_visit_time(message: str) -> str | None:
    match = re.search(r"\b(?:at\s*)?(\d{1,2}(?::\d{2})?\s*(?:am|pm))\b", message, re.I)
    if not match:
        match = re.search(r"\b(?:at\s*)?(\d{1,2}:\d{2})\b", message, re.I)
    if not match:
        match = re.search(r"\b(\d{1,2})\s*(?:baje|గంటలకు)\b", message, re.I)
    return match.group(1).strip() if match else None


def _upsert_whatsapp_enquiry(
    phone: str,
    hostel_id: str,
    language: str,
    sharing_needed: int | None,
    budget: Decimal | None,
    name: str | None,
    visit_time: str | None,
) -> sqlite3.Row:
    normalized_phone = _normalize_phone(phone)
    phone_hash = hash_address(normalized_phone)
    budget_paise = amount_to_paise(str(budget)) if budget is not None else None
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id, owner_id FROM hostels WHERE id = ? AND active = 1", (hostel_id,)
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        enquiry = connection.execute(
            "SELECT id FROM bookings WHERE phone_hash = ? AND hostel_id = ? AND status = 'enquiry' "
            "AND cancelled_at IS NULL ORDER BY created_at DESC LIMIT 1",
            (phone_hash, hostel_id),
        ).fetchone()
        if enquiry:
            connection.execute(
                "UPDATE bookings SET student_name = COALESCE(?, student_name), sharing_needed = COALESCE(?, sharing_needed), "
                "budget = COALESCE(?, budget), visit_time = COALESCE(?, visit_time), language = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    encrypt_text(name.strip()) if name else None,
                    sharing_needed,
                    budget_paise,
                    visit_time,
                    language,
                    now,
                    enquiry["id"],
                ),
            )
            booking_id = enquiry["id"]
        else:
            booking_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO bookings (id, owner_id, hostel_id, student_name, phone, phone_hash, sharing_needed, "
                "budget, status, visit_time, language, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'enquiry', ?, ?, ?, ?)",
                (
                    booking_id,
                    hostel["owner_id"],
                    hostel_id,
                    encrypt_text(name.strip()) if name else None,
                    encrypt_text(normalized_phone),
                    phone_hash,
                    sharing_needed,
                    budget_paise,
                    visit_time,
                    language,
                    now,
                    now,
                ),
            )
        return connection.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()


async def _send_whatsapp_message(to: str, message: str) -> None:
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API credentials are not configured.")
    url = f"https://graph.facebook.com/{config.WHATSAPP_API_VERSION}/{config.WHATSAPP_PHONE_NUMBER_ID}/messages"
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {config.WHATSAPP_ACCESS_TOKEN}"},
            json={
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"preview_url": False, "body": message},
            },
        )
        response.raise_for_status()


async def _send_whatsapp_template_message(
    to: str,
    template_name: str,
    language: str,
    parameters: list[str],
) -> None:
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API credentials are not configured.")
    url = f"https://graph.facebook.com/{config.WHATSAPP_API_VERSION}/{config.WHATSAPP_PHONE_NUMBER_ID}/messages"
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {config.WHATSAPP_ACCESS_TOKEN}"},
            json={
                "messaging_product": "whatsapp",
                "to": to,
                "type": "template",
                "template": {
                    "name": template_name,
                    "language": {"code": language},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": parameter}
                                for parameter in parameters
                            ],
                        }
                    ],
                },
            },
        )
        response.raise_for_status()


async def _send_whatsapp_authentication_code(
    to: str,
    template_name: str,
    language: str,
    code: str,
) -> None:
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API credentials are not configured.")
    url = f"https://graph.facebook.com/{config.WHATSAPP_API_VERSION}/{config.WHATSAPP_PHONE_NUMBER_ID}/messages"
    code_parameter = {"type": "text", "text": code}
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {config.WHATSAPP_ACCESS_TOKEN}"},
            json={
                "messaging_product": "whatsapp",
                "to": to,
                "type": "template",
                "template": {
                    "name": template_name,
                    "language": {"code": language},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [code_parameter],
                        },
                        {
                            "type": "button",
                            "sub_type": "url",
                            "index": "0",
                            "parameters": [code_parameter],
                        },
                    ],
                },
            },
        )
        response.raise_for_status()


def _payment_reminder_template_parameters(recipient: sqlite3.Row) -> list[str]:
    due_date = date.fromisoformat(recipient["payment_due_date"])
    amount = Decimal(recipient["amount_due_paise"]) / 100
    return [
        decrypt_text(recipient["name_ciphertext"]),
        recipient["hostel_name"],
        f"{amount:,.2f}",
        due_date.strftime("%d/%m/%Y"),
    ]


def _whatsapp_delivery_failure_reason(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        try:
            response_body = error.response.json()
        except ValueError:
            response_body = {}
        provider_error = response_body.get("error") if isinstance(response_body, dict) else None
        if isinstance(provider_error, dict):
            error_data = provider_error.get("error_data")
            details = error_data.get("details") if isinstance(error_data, dict) else None
            message = details or provider_error.get("error_user_msg") or provider_error.get("message")
            code = provider_error.get("code")
            if message and code:
                return f"Meta error {code}: {' '.join(str(message).split())[:250]}"
            if message:
                return f"Meta error: {' '.join(str(message).split())[:250]}"
            if code:
                return f"Meta error {code}."
        return f"WhatsApp API returned HTTP {error.response.status_code}."
    if isinstance(error, HTTPException):
        return str(error.detail)[:250]
    if isinstance(error, httpx.TimeoutException):
        return "WhatsApp API request timed out; check delivery status before retrying."
    return f"WhatsApp API request failed ({type(error).__name__})."


@app.get("/api/webhook/whatsapp")
@app.get("/api/webhook")
def verify_whatsapp_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> Response:
    if (
        hub_mode == "subscribe"
        and config.WHATSAPP_VERIFY_TOKEN
        and hub_verify_token
        and secrets.compare_digest(hub_verify_token, config.WHATSAPP_VERIFY_TOKEN)
        and hub_challenge
    ):
        return Response(content=hub_challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="WhatsApp webhook verification failed.")


async def _read_limited_request_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.") from error
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.")
        if declared_length > max_bytes:
            raise HTTPException(status_code=413, detail="Webhook payload is too large.")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail="Webhook payload is too large.")
        body.extend(chunk)
    return bytes(body)


@app.post("/api/webhook/whatsapp")
@app.post("/api/webhook")
async def whatsapp_webhook(request: Request) -> dict[str, str]:
    if not config.WHATSAPP_APP_SECRET:
        raise HTTPException(status_code=503, detail="WHATSAPP_APP_SECRET is not configured.")
    raw_body = await _read_limited_request_body(request, MAX_WHATSAPP_WEBHOOK_BYTES)
    supplied_signature = request.headers.get("x-hub-signature-256", "")
    expected_signature = "sha256=" + hmac.new(
        config.WHATSAPP_APP_SECRET.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not secrets.compare_digest(supplied_signature, expected_signature):
        raise HTTPException(status_code=403, detail="Invalid WhatsApp webhook signature.")
    try:
        payload = json.loads(raw_body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise HTTPException(status_code=400, detail="Invalid webhook JSON payload.") from error
    try:
        value = payload["entry"][0]["changes"][0]["value"]
        incoming = value["messages"][0]
        phone = incoming["from"]
        message = incoming["text"]["body"].strip()
    except (KeyError, IndexError, TypeError):
        return {"status": "ignored"}
    language = _detect_message_language(message)
    phone_hash = hash_address(_normalize_phone(phone))
    hostel_match = re.search(r"HOSTELID_([A-Za-z0-9-]{8,})", message, re.I)
    hostel_id = hostel_match.group(1) if hostel_match else None
    with database.read_connection() as connection:
        if not hostel_id:
            prior = connection.execute(
                "SELECT hostel_id FROM bookings WHERE phone_hash = ? ORDER BY created_at DESC LIMIT 1",
                (phone_hash,),
            ).fetchone()
            if prior:
                hostel_id = prior["hostel_id"]
        if hostel_id:
            hostel = connection.execute(
                "SELECT id, name FROM hostels WHERE id = ? AND active = 1", (hostel_id,)
            ).fetchone()
        else:
            hostels = connection.execute(
                "SELECT id, name FROM hostels WHERE active = 1 ORDER BY name COLLATE NOCASE LIMIT 2"
            ).fetchall()
            hostel = hostels[0] if len(hostels) == 1 else None
    if not hostel:
        await _send_whatsapp_message(phone, _whatsapp_text(language, "choose_hostel"))
        return {"status": "replied"}

    normalized_message = message.casefold()
    is_vacancy_request = bool(
        re.search(r"vacan|check\s+vacancy|room\s+khali|room\s+chahiye|rooms?\s+available|खाली|कमरा|ఖాళీ|గది", normalized_message, re.I)
    )
    detail_message = re.sub(r"HOSTELID_[A-Za-z0-9-]+", "", message, flags=re.I)
    sharing = _parse_sharing(detail_message)
    budget = _parse_budget(detail_message)
    name = _parse_booking_name(message)
    visit_time = _parse_visit_time(message)
    has_booking_details = name is not None or visit_time is not None
    enquiry = None
    if is_vacancy_request or sharing is not None or budget is not None or has_booking_details:
        enquiry = _upsert_whatsapp_enquiry(
            phone, hostel["id"], language, sharing, budget, name, visit_time
        )

    if enquiry and enquiry["student_name"] and enquiry["visit_time"] and enquiry["sharing_needed"] is None:
        with database.read_connection() as connection:
            vacancy = _vacancy_payload(connection, hostel["id"])
        if vacancy["vacant_list"]:
            reply = _whatsapp_text(
                language,
                "ask_preferences",
                sharing_prices=_whatsapp_sharing_prices(vacancy["vacant_list"]),
            )
        else:
            reply = _whatsapp_text(language, "no_rooms")
    elif enquiry and enquiry["student_name"] and enquiry["visit_time"]:
        try:
            booking = _reserve_booking(
                name=decrypt_text(enquiry["student_name"]),
                phone=phone,
                sharing_needed=enquiry["sharing_needed"],
                budget=Decimal(enquiry["budget"]) / 100 if enquiry["budget"] is not None else None,
                visit_time=enquiry["visit_time"],
                hostel_id=hostel["id"],
                language=language,
                existing_booking_id=enquiry["id"],
            )
            reply = _whatsapp_text(language, "booked", time=enquiry["visit_time"], room=booking["room_no"])
        except HTTPException:
            reply = _whatsapp_text(language, "no_rooms")
    elif sharing is not None:
        with database.read_connection() as connection:
            vacancy = _vacancy_payload(connection, hostel["id"])
        options = [
            room for room in vacancy["vacant_list"]
            if room["share_count"] == sharing
            and (budget is None or (room["rent"] is not None and room["rent"] <= float(budget)))
        ][:5]
        if options:
            option_text = "; ".join(
                f"Room {room['room_no']} ({room['sharing_type']}, "
                f"{'Rs ' + str(int(room['rent'])) if room['rent'] is not None else 'rent not set'}, Floor {room['floor']})"
                for room in options
            )
            reply = _whatsapp_text(
                language,
                "options",
                hostel=hostel["name"],
                sharing=f"{sharing} sharing",
                rooms=option_text,
            )
        else:
            reply = _whatsapp_text(language, "no_rooms")
    elif is_vacancy_request:
        with database.read_connection() as connection:
            vacancy = _vacancy_payload(connection, hostel["id"])
        if vacancy["vacant_list"]:
            reply = _whatsapp_text(
                language,
                "vacancy",
                hostel=hostel["name"],
                sharing_prices=_whatsapp_sharing_prices(vacancy["vacant_list"]),
            )
        else:
            reply = _whatsapp_text(language, "no_rooms")
    elif enquiry and enquiry["sharing_needed"] is None:
        with database.read_connection() as connection:
            vacancy = _vacancy_payload(connection, hostel["id"])
        if vacancy["vacant_list"]:
            reply = _whatsapp_text(
                language,
                "ask_preferences",
                sharing_prices=_whatsapp_sharing_prices(vacancy["vacant_list"]),
            )
        else:
            reply = _whatsapp_text(language, "no_rooms")
    elif enquiry and not enquiry["student_name"]:
        reply = _whatsapp_text(language, "ask_name")
    elif enquiry and not enquiry["visit_time"]:
        reply = _whatsapp_text(language, "ask_time")
    else:
        reply = _whatsapp_text(language, "ask_name_time")
    await _send_whatsapp_message(phone, reply)
    return {"status": "replied"}


@app.delete("/api/rooms/{room_id}")
def delete_room(room_id: str, staff: dict[str, str] = Depends(require_staff_or_platform)) -> dict[str, str]:
    with database.transaction() as connection:
        if staff.get("role") == "developer":
            room = connection.execute(
                "SELECT room.id, room.room_number, hostel.name AS hostel_name, floor.floor_number "
                "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE room.id = ? AND room.active = 1 AND hostel.active = 1",
                (room_id,),
            ).fetchone()
        else:
            room = connection.execute(
                "SELECT room.id, room.room_number, hostel.name AS hostel_name, floor.floor_number "
                "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE room.id = ? AND room.active = 1 AND hostel.active = 1 AND hostel.owner_id = ?",
                (room_id, staff["owner_id"]),
            ).fetchone()
        if not room:
            raise HTTPException(status_code=404, detail="Active room not found.")
        occupied = connection.execute(
            "SELECT COUNT(*) FROM residents WHERE room_id = ? AND checked_out_at IS NULL",
            (room_id,),
        ).fetchone()[0]
        if occupied:
            raise HTTPException(status_code=409, detail="Check out or move current residents before deleting this room.")
        reserved = connection.execute(
            "SELECT 1 FROM bookings WHERE room_id_reserved = ? AND status = 'visit_booked' "
            "AND cancelled_at IS NULL AND reservation_expires_at > ? LIMIT 1",
            (room_id, datetime.now(timezone.utc).isoformat()),
        ).fetchone()
        if reserved:
            raise HTTPException(status_code=409, detail="Cancel or expire the room reservation before deleting this room.")
        connection.execute("UPDATE rooms SET active = 0 WHERE id = ?", (room_id,))
        database.write_audit(
            connection,
            None,
            "room.delete",
            "room",
            room_id,
            {
                "room_number": room["room_number"],
                "hostel_name": room["hostel_name"],
                "floor_number": room["floor_number"],
                "history_retained": True,
                "deleted_by": staff["username"],
            },
        )
    return {"status": "deleted", "room_number": room["room_number"]}


@app.get("/api/registration-workspace")
def registration_workspace(staff: dict[str, str] = Depends(require_admin_read)) -> dict[str, object]:
    with database.read_connection() as connection:
        invite_rows = connection.execute(
            "SELECT invite.id, hostel.name AS hostel_name, invite.created_at, invite.expires_at, "
            "invite.used_at, invite.revoked_at FROM registration_invites invite "
            "JOIN hostels hostel ON hostel.id = invite.hostel_id "
            "WHERE hostel.owner_id = ? ORDER BY invite.created_at DESC LIMIT 100",
            (staff["owner_id"],),
        ).fetchall()
        application_rows = connection.execute(
            "SELECT application.*, hostel.name AS hostel_name FROM registration_applications application "
            "JOIN hostels hostel ON hostel.id = application.hostel_id "
            "WHERE application.status = 'pending' AND application.retention_purging_at IS NULL "
            "AND hostel.owner_id = ? "
            "ORDER BY application.submitted_at",
            (staff["owner_id"],),
        ).fetchall()
    applications = []
    for row in application_rows:
        aadhaar = decrypt_text(row["aadhaar_ciphertext"]) if row["aadhaar_ciphertext"] else ""
        documents = []
        if row["person_photo_path"]:
            documents.append(
                {
                    "kind": "person_photo",
                    "media_type": row["person_photo_media_type"],
                    "url": f"/api/registration-applications/{row['id']}/documents/person_photo",
                    "preview_url": f"/api/registration-applications/{row['id']}/documents/person_photo?inline=true",
                }
            )
        if row["aadhaar_photo_path"]:
            documents.append(
                {
                    "kind": "aadhaar_photo",
                    "media_type": row["aadhaar_photo_media_type"],
                    "url": f"/api/registration-applications/{row['id']}/documents/aadhaar_photo",
                    "preview_url": f"/api/registration-applications/{row['id']}/documents/aadhaar_photo?inline=true",
                }
            )
        applications.append(
            {
                "id": row["id"],
                "name": decrypt_text(row["name_ciphertext"]),
                "mobile": decrypt_text(row["mobile_ciphertext"]),
                "family_member_name": decrypt_text(row["family_member_name_ciphertext"])
                if row["family_member_name_ciphertext"]
                else "",
                "emergency_contact": decrypt_text(row["emergency_contact_ciphertext"])
                if row["emergency_contact_ciphertext"]
                else "",
                "emergency_contact_relationship": decrypt_text(
                    row["emergency_contact_relationship_ciphertext"]
                )
                if row["emergency_contact_relationship_ciphertext"]
                else "",
                "aadhaar_last4": aadhaar[-4:] if aadhaar else "",
                "purpose_of_stay": decrypt_text(row["purpose_of_stay_ciphertext"])
                if row["purpose_of_stay_ciphertext"]
                else "",
                "office_address": decrypt_text(row["office_address_ciphertext"])
                if row["office_address_ciphertext"]
                else "",
                "hostel_id": row["hostel_id"],
                "hostel_name": row["hostel_name"],
                "whatsapp_opt_in": bool(row["whatsapp_opt_in"]),
                "submitted_at": row["submitted_at"],
                "terms_accepted_at": row["terms_accepted_at"],
                "terms_version": row["terms_version"],
                "documents": documents,
            }
        )
    return {
        "invites": [
            {
                "id": row["id"],
                "hostel_name": row["hostel_name"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "used_at": row["used_at"],
                "revoked_at": row["revoked_at"],
            }
            for row in invite_rows
        ],
        "applications": applications,
        "whatsapp_ready": bool(
            config.WHATSAPP_ACCESS_TOKEN
            and config.WHATSAPP_PHONE_NUMBER_ID
            and config.WHATSAPP_REGISTRATION_TEMPLATE
            and config.WHATSAPP_REGISTRATION_LANGUAGE
        ),
        "whatsapp_configuration_message": (
            ""
            if (
                config.WHATSAPP_ACCESS_TOKEN
                and config.WHATSAPP_PHONE_NUMBER_ID
                and config.WHATSAPP_REGISTRATION_TEMPLATE
                and config.WHATSAPP_REGISTRATION_LANGUAGE
            )
            else "Automatic WhatsApp sending is unavailable until WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_REGISTRATION_TEMPLATE, and WHATSAPP_REGISTRATION_LANGUAGE are configured."
        ),
    }


@app.post("/api/registration-invites", status_code=201)
async def create_registration_invite(
    payload: RegistrationInviteRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    if not payload.whatsapp_consent:
        raise HTTPException(
            status_code=422,
            detail="Confirm that the joiner agreed to receive this one-time WhatsApp registration invitation.",
        )
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API credentials are not configured.")
    if not config.WHATSAPP_REGISTRATION_TEMPLATE or not config.WHATSAPP_REGISTRATION_LANGUAGE:
        raise HTTPException(
            status_code=503,
            detail="Configure the approved WhatsApp registration template name and exact language before creating an invitation.",
        )
    now = datetime.now(timezone.utc)
    token = new_token()
    invite_id = str(uuid.uuid4())
    expires_at = (now + timedelta(minutes=payload.expires_in_minutes)).isoformat()
    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id, name FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (payload.hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        connection.execute(
            "INSERT INTO registration_invites "
            "(id, hostel_id, token_hash, expires_at, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (invite_id, hostel["id"], hash_session_token(token), expires_at, staff["id"], now.isoformat()),
        )
        database.write_audit(
            connection,
            staff["id"],
            "registration.invite.create",
            "registration_invite",
            invite_id,
            {"hostel_id": hostel["id"], "expires_at": expires_at},
        )
    path = f"/register/{token}"
    link = f"{PUBLIC_SITE_URL}{path}"
    delivery_status = "submitted"
    delivery_error = ""
    try:
        await _send_whatsapp_template_message(
            payload.whatsapp_number,
            config.WHATSAPP_REGISTRATION_TEMPLATE,
            config.WHATSAPP_REGISTRATION_LANGUAGE,
            [hostel["name"], link],
        )
    except (httpx.HTTPError, HTTPException) as error:
        delivery_status = "failed"
        delivery_error = _whatsapp_delivery_failure_reason(error)
        logger.warning(
            "WhatsApp registration invitation delivery failed for invite %s: %s",
            invite_id,
            delivery_error,
        )
    return {
        "id": invite_id,
        "path": path,
        "expires_at": expires_at,
        "whatsapp_status": delivery_status,
        "whatsapp_error": delivery_error,
    }


@app.post("/api/registration-invites/{invite_id}/revoke")
def revoke_registration_invite(
    invite_id: str,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        invite = connection.execute(
            "SELECT invite.id, invite.used_at, invite.revoked_at FROM registration_invites invite "
            "JOIN hostels hostel ON hostel.id = invite.hostel_id "
            "WHERE invite.id = ? AND hostel.owner_id = ?",
            (invite_id, staff["owner_id"]),
        ).fetchone()
        if not invite:
            raise HTTPException(status_code=404, detail="Registration invitation not found.")
        if invite["used_at"]:
            raise HTTPException(status_code=409, detail="This invitation has already been used.")
        if invite["revoked_at"]:
            raise HTTPException(status_code=409, detail="This invitation has already been revoked.")
        connection.execute(
            "UPDATE registration_invites SET revoked_at = ? WHERE id = ? AND used_at IS NULL AND revoked_at IS NULL",
            (now, invite_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "registration.invite.revoke",
            "registration_invite",
            invite_id,
        )
    return {"status": "revoked"}


def active_registration_invite(token: str) -> sqlite3.Row:
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise HTTPException(status_code=410, detail="This registration link is invalid or no longer active.")
    now = datetime.now(timezone.utc).isoformat()
    with database.read_connection() as connection:
        invite = connection.execute(
            "SELECT invite.id, invite.hostel_id, hostel.name AS hostel_name, "
            "hostel.terms_text, hostel.terms_version FROM registration_invites invite "
            "JOIN hostels hostel ON hostel.id = invite.hostel_id "
            "WHERE invite.token_hash = ? AND invite.used_at IS NULL AND invite.revoked_at IS NULL "
            "AND invite.expires_at > ? AND hostel.active = 1",
            (hash_session_token(token), now),
        ).fetchone()
    if not invite:
        raise HTTPException(status_code=410, detail="This registration link has expired or was already used.")
    return invite


@app.get("/api/join/{token}")
def get_join_registration(token: str) -> dict[str, object]:
    invite = active_registration_invite(token)
    return {"hostel_name": invite["hostel_name"], **current_hostel_terms(invite)}


@app.post("/api/join/{token}", status_code=201)
async def submit_join_registration(
    token: str,
    name: str = Form(min_length=1, max_length=80),
    mobile: str = Form(min_length=10, max_length=20),
    family_member_name: str = Form(min_length=1, max_length=80),
    emergency_contact: str = Form(..., max_length=20),
    emergency_contact_relationship: str = Form(..., max_length=80),
    aadhaar: str = Form(..., max_length=14),
    purpose_of_stay: str = Form(..., max_length=120),
    purpose_other: str = Form(default="", max_length=120),
    office_address: str = Form(..., max_length=300),
    consent: str = Form(),
    terms_accepted: str = Form(default=""),
    terms_version: str = Form(default=""),
    whatsapp_opt_in: bool = Form(default=False),
    person_photo: UploadFile | None = File(default=None),
    aadhaar_photo: UploadFile = File(...),
) -> dict[str, str]:
    invite = active_registration_invite(token)
    name, mobile = name.strip(), mobile.strip()
    family_member_name = family_member_name.strip()
    emergency_contact = emergency_contact.strip()
    emergency_contact_relationship = emergency_contact_relationship.strip()
    purpose_of_stay, purpose_other = purpose_of_stay.strip(), purpose_other.strip()
    office_address = office_address.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enter a valid full name.")
    if not family_member_name:
        raise HTTPException(status_code=422, detail="Enter the family member's full name.")
    normalized_mobile = _normalize_phone(mobile)
    normalized_emergency_contact = _normalize_phone(emergency_contact)
    if not emergency_contact_relationship:
        raise HTTPException(
            status_code=422,
            detail="Choose the family member's relationship to the guest.",
        )
    if emergency_contact_relationship not in FAMILY_RELATIONSHIPS:
        raise HTTPException(status_code=422, detail="Choose a relationship from the list.")
    purpose_of_stay = _validated_purpose_of_stay(purpose_of_stay, purpose_other)
    if not purpose_of_stay:
        raise HTTPException(status_code=422, detail="Choose Work, Studies, or Other as the purpose of stay.")
    if not office_address:
        raise HTTPException(status_code=422, detail="Enter the workplace or college address.")
    normalized_aadhaar = re.sub(r"\s", "", aadhaar)
    if not re.fullmatch(r"[0-9]{12}", normalized_aadhaar):
        raise HTTPException(status_code=422, detail="Aadhaar must contain 12 digits.")
    if consent.lower() not in {"true", "on", "yes", "1"}:
        raise HTTPException(status_code=422, detail="Consent is required to submit this registration.")
    if terms_accepted.lower() not in {"true", "on", "yes", "1"}:
        raise HTTPException(status_code=422, detail="You must accept the hostel rules and regulations.")
    current_terms = current_hostel_terms(invite)
    if terms_version != current_terms["terms_version"]:
        raise HTTPException(status_code=409, detail="The hostel rules have changed. Refresh this page and review them.")

    person_image = await read_optional_image(person_photo, "Person photo")
    aadhaar_image = await read_optional_aadhaar_document(aadhaar_photo, "Aadhaar document")
    if not person_image:
        raise HTTPException(status_code=422, detail="A person photo is required.")
    if not aadhaar_image:
        raise HTTPException(status_code=422, detail="An Aadhaar photo is required.")
    application_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    stored_documents: dict[str, tuple[str, str]] = {}
    try:
        documents_to_store = (
            ("person_photo", person_image),
            ("aadhaar_photo", aadhaar_image),
        )
        save_results = await asyncio.gather(
            *(
                asyncio.to_thread(save_encrypted_document, contents)
                for _, (contents, _) in documents_to_store
            ),
            return_exceptions=True,
        )
        save_failure = None
        for (kind, (_, media_type)), result in zip(documents_to_store, save_results):
            if isinstance(result, BaseException):
                if save_failure is None:
                    save_failure = result
            else:
                stored_documents[kind] = (result, media_type)
        if save_failure is not None:
            raise save_failure
        with database.transaction() as connection:
            updated = connection.execute(
                "UPDATE registration_invites SET used_at = ? WHERE id = ? AND token_hash = ? "
                "AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ? "
                "AND EXISTS (SELECT 1 FROM hostels WHERE hostels.id = registration_invites.hostel_id "
                "AND hostels.active = 1)",
                (now, invite["id"], hash_session_token(token), now),
            )
            if updated.rowcount != 1:
                raise HTTPException(status_code=410, detail="This registration link has expired or was already used.")
            connection.execute(
                "INSERT INTO registration_applications "
                "(id, invite_id, hostel_id, name_ciphertext, mobile_ciphertext, contact_email_ciphertext, "
                "family_member_name_ciphertext, emergency_contact_ciphertext, "
                "emergency_contact_relationship_ciphertext, "
                "aadhaar_ciphertext, purpose_of_stay_ciphertext, office_address_ciphertext, whatsapp_opt_in, "
                "terms_accepted_at, terms_version, terms_accepted_text, "
                "person_photo_path, person_photo_media_type, aadhaar_photo_path, aadhaar_photo_media_type, submitted_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    application_id,
                    invite["id"],
                    invite["hostel_id"],
                    encrypt_text(name),
                    encrypt_text(normalized_mobile),
                    None,
                    encrypt_text(family_member_name),
                    encrypt_text(normalized_emergency_contact) if normalized_emergency_contact else None,
                    encrypt_text(emergency_contact_relationship) if emergency_contact_relationship else None,
                    encrypt_text(normalized_aadhaar) if normalized_aadhaar else None,
                    encrypt_text(purpose_of_stay) if purpose_of_stay else None,
                    encrypt_text(office_address) if office_address else None,
                    int(whatsapp_opt_in),
                    now,
                    current_terms["terms_version"],
                    current_terms["terms_text"],
                    stored_documents.get("person_photo", (None, None))[0],
                    stored_documents.get("person_photo", (None, None))[1],
                    stored_documents.get("aadhaar_photo", (None, None))[0],
                    stored_documents.get("aadhaar_photo", (None, None))[1],
                    now,
                ),
            )
            database.write_audit(
                connection,
                None,
                "registration.application.submit",
                "registration_application",
                application_id,
                {
                    "hostel_id": invite["hostel_id"],
                    "terms_version": current_terms["terms_version"],
                    "terms_accepted_at": now,
                },
            )
    except Exception:
        _cleanup_uploaded_documents(
            [path for path, _ in stored_documents.values()]
        )
        raise
    return {"status": "submitted"}


@app.get("/api/registration-applications/{application_id}/documents/{kind}")
def download_registration_document(
    application_id: str,
    kind: str,
    inline: bool = Query(default=False),
    staff: dict[str, str] = Depends(require_admin_read),
) -> Response:
    path_column = {
        "person_photo": "person_photo_path",
        "aadhaar_photo": "aadhaar_photo_path",
    }.get(kind)
    media_type_column = {
        "person_photo": "person_photo_media_type",
        "aadhaar_photo": "aadhaar_photo_media_type",
    }.get(kind)
    if not path_column or not media_type_column:
        raise HTTPException(status_code=404, detail="Registration document not found.")
    with database.transaction() as connection:
        row = connection.execute(
            f"SELECT application.{path_column} AS encrypted_path, "
            f"application.{media_type_column} AS media_type FROM registration_applications application "
            "JOIN hostels hostel ON hostel.id = application.hostel_id "
            "WHERE application.id = ? AND hostel.owner_id = ? AND application.status = 'pending' "
            "AND application.retention_purging_at IS NULL",
            (application_id, staff["owner_id"]),
        ).fetchone()
        if not row or not row["encrypted_path"]:
            raise HTTPException(status_code=404, detail="Registration document not found.")
        if inline and row["media_type"] not in IMAGE_FORMATS:
            raise HTTPException(status_code=415, detail="Only image documents can be previewed.")
        database.write_audit(
            connection,
            staff["id"],
            "registration.document.preview" if inline else "registration.document.download",
            "registration_application",
            application_id,
            {"kind": kind},
        )
    return Response(
        content=read_document(row["encrypted_path"]),
        media_type=row["media_type"],
        headers={
            "Content-Disposition": (
                f"inline; filename={document_download_filename(kind, row['media_type'])}"
                if inline
                else f'attachment; filename="{document_download_filename(kind, row["media_type"])}"'
            ),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/registration-applications/{application_id}/approve")
def approve_registration_application(
    application_id: str,
    payload: RegistrationApprovalRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, str]:
    name = None
    joined = parse_date(payload.joining_date, "joining date")
    payment_due = due_date_after_one_month(joined)
    if payload.payment_status == "unpaid":
        amount_due_paise = amount_to_paise(str(payload.amount_due))
    else:
        if payload.amount_due:
            raise HTTPException(status_code=422, detail="A paid resident cannot have an outstanding balance.")
        amount_due_paise = 0
    requested_monthly_rent_paise = (
        rent_to_paise(str(payload.monthly_rent)) if payload.monthly_rent is not None else None
    )
    advance_amount_paise = nonnegative_amount_to_paise(str(payload.advance_amount), "advance amount")
    refundable_amount_paise = nonnegative_amount_to_paise(
        str(payload.refundable_amount), "refundable amount"
    )
    resident_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        application = connection.execute(
            "SELECT application.*, hostel.owner_id FROM registration_applications application "
            "JOIN hostels hostel ON hostel.id = application.hostel_id "
            "WHERE application.id = ? AND application.status = 'pending' "
            "AND application.retention_purging_at IS NULL AND hostel.owner_id = ?",
            (application_id, staff["owner_id"]),
        ).fetchone()
        if not application:
            raise HTTPException(status_code=404, detail="Pending registration application not found.")
        claimed = connection.execute(
            "UPDATE registration_applications SET status = 'approved', reviewed_at = ?, reviewed_by = ? "
            "WHERE id = ? AND status = 'pending' AND retention_purging_at IS NULL",
            (now, staff["id"], application_id),
        )
        if claimed.rowcount != 1:
            raise HTTPException(status_code=409, detail="This application has already been reviewed.")
        room = connection.execute(
            "SELECT room.room_number, room.share_count, room.floor_id, room.monthly_rent_paise, "
            "floor.floor_number, hostel.id AS hostel_id, "
            "hostel.name AS hostel_name FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE room.id = ? AND room.active = 1 AND hostel.active = 1 AND hostel.owner_id = ? "
            "AND hostel.id = ?",
            (payload.room_id, staff["owner_id"], application["hostel_id"]),
        ).fetchone()
        if not room:
            raise HTTPException(status_code=422, detail="Choose a valid room in the applicant's hostel.")
        monthly_rent_override_paise = (
            requested_monthly_rent_paise
            if requested_monthly_rent_paise is not None
            and requested_monthly_rent_paise != int(room["monthly_rent_paise"])
            else None
        )
        if payload.bed_number > room["share_count"]:
            raise HTTPException(status_code=422, detail="That bed number exceeds this room's sharing capacity.")
        reserved = connection.execute(
            "SELECT 1 FROM bookings WHERE room_id_reserved = ? AND status = 'visit_booked' "
            "AND cancelled_at IS NULL AND reservation_expires_at > ? LIMIT 1",
            (payload.room_id, now),
        ).fetchone()
        if reserved:
            raise HTTPException(status_code=409, detail="This room is reserved for a visit. Choose another room.")
        occupied = connection.execute(
            "SELECT 1 FROM residents WHERE room_id = ? AND bed_number = ? AND checked_out_at IS NULL",
            (payload.room_id, payload.bed_number),
        ).fetchone()
        if occupied:
            raise HTTPException(status_code=409, detail="That bed is already occupied. Choose another bed.")
        name = decrypt_text(application["name_ciphertext"])
        connection.execute(
            "INSERT INTO residents (id, owner_id, name_ciphertext, mobile_ciphertext, contact_email_ciphertext, "
            "family_member_name_ciphertext, emergency_contact_ciphertext, "
            "emergency_contact_relationship_ciphertext, "
            "aadhaar_ciphertext, purpose_of_stay_ciphertext, office_address_ciphertext, room_id, bed_number, "
            "joining_date, payment_due_date, next_rent_charge_date, payment_status, amount_due_paise, monthly_rent_paise, "
            "advance_amount_paise, refundable_amount_paise, "
            "whatsapp_opt_in, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                resident_id,
                staff["owner_id"],
                application["name_ciphertext"],
                application["mobile_ciphertext"],
                application["contact_email_ciphertext"],
                application["family_member_name_ciphertext"],
                application["emergency_contact_ciphertext"],
                application["emergency_contact_relationship_ciphertext"],
                application["aadhaar_ciphertext"],
                application["purpose_of_stay_ciphertext"],
                application["office_address_ciphertext"],
                payload.room_id,
                payload.bed_number,
                joined.isoformat(),
                payment_due.isoformat(),
                next_future_due_date(payment_due, datetime.now(ZoneInfo("Asia/Kolkata")).date()).isoformat(),
                payload.payment_status,
                amount_due_paise,
                monthly_rent_override_paise,
                advance_amount_paise,
                refundable_amount_paise,
                application["whatsapp_opt_in"],
                staff["id"],
                now,
            ),
        )
        monthly_rent_paise = (
            monthly_rent_override_paise
            if monthly_rent_override_paise is not None
            else room["monthly_rent_paise"]
        )
        initial_charge = amount_due_paise if payload.payment_status == "unpaid" else monthly_rent_paise
        if initial_charge > 0:
            _record_resident_account_entry(
                connection,
                resident_id,
                "charge",
                initial_charge,
                initial_charge,
                joined,
                staff["id"],
                "Initial rent at check-in",
            )
            if payload.payment_status == "paid":
                _record_resident_account_entry(
                    connection,
                    resident_id,
                    "payment",
                    initial_charge,
                    -initial_charge,
                    joined,
                    staff["id"],
                    "Initial rent recorded as paid",
                )
        for kind, path_column, media_type_column in (
            ("person_photo", "person_photo_path", "person_photo_media_type"),
            ("aadhaar_photo", "aadhaar_photo_path", "aadhaar_photo_media_type"),
        ):
            encrypted_path = application[path_column]
            if encrypted_path:
                document_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT INTO documents (id, resident_id, kind, encrypted_path, media_type, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (document_id, resident_id, kind, encrypted_path, application[media_type_column], now),
                )
                database.write_audit(
                    connection,
                    staff["id"],
                    "document.upload",
                    "document",
                    document_id,
                    {"resident_id": resident_id, "kind": kind},
                )
        connection.execute(
            "UPDATE registration_applications SET resident_id = ? WHERE id = ? AND status = 'approved' "
            "AND reviewed_by = ?",
            (resident_id, application_id, staff["id"]),
        )
        connection.execute(
            "UPDATE registration_invites SET used_at = COALESCE(used_at, ?) WHERE id = ?",
            (now, application["invite_id"]),
        )
        database.write_audit(
            connection,
            staff["id"],
            "registration.application.approve",
            "registration_application",
            application_id,
            {"resident_id": resident_id, "room_id": payload.room_id, "bed_number": payload.bed_number},
        )
        database.write_audit(
            connection,
            staff["id"],
            "resident.checkin",
            "resident",
            resident_id,
            {
                "room": room["room_number"],
                "room_id": payload.room_id,
                "room_number": room["room_number"],
                "hostel_name": room["hostel_name"],
                "floor_number": room["floor_number"],
                "bed_number": payload.bed_number,
                "payment_status": payload.payment_status,
                "amount_due_paise": amount_due_paise,
                "monthly_rent_paise": monthly_rent_paise,
                "advance_amount_paise": advance_amount_paise,
                "refundable_amount_paise": refundable_amount_paise,
                "payment_due_date": payment_due.isoformat(),
                "registration_application_id": application_id,
            },
        )
    return {"status": "approved", "resident_id": resident_id, "name": name or ""}


@app.post("/api/residents", status_code=201)
async def create_resident(
    name: str = Form(min_length=1, max_length=80),
    mobile: str = Form(min_length=10, max_length=20),
    email: str = Form(default="", max_length=254),
    family_member_name: str = Form(default="", max_length=80),
    emergency_contact: str = Form(default="", max_length=20),
    emergency_contact_relationship: str = Form(default="", max_length=80),
    aadhaar: str = Form(default="", max_length=14),
    purpose_of_stay: str = Form(default="", max_length=120),
    purpose_other: str = Form(default="", max_length=120),
    office_address: str = Form(default="", max_length=300),
    room: str = Form(min_length=1, max_length=64),
    bed_number: int = Form(ge=1, le=20),
    joining_date: str = Form(),
    payment_status: Literal["paid", "unpaid"] = Form(),
    amount_due: str = Form(default=""),
    monthly_rent: str = Form(default=""),
    advance_amount: str = Form(default=""),
    refundable_amount: str = Form(default=""),
    whatsapp_opt_in: bool = Form(default=False),
    person_photo: UploadFile | None = File(default=None),
    aadhaar_photo: UploadFile | None = File(default=None),
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str]:
    name, mobile = name.strip(), mobile.strip()
    resident_email = _normalize_optional_email(email)
    resident_email_hash = _resident_email_hash(resident_email) if resident_email else None
    family_member_name = family_member_name.strip()
    emergency_contact = emergency_contact.strip()
    emergency_contact_relationship = emergency_contact_relationship.strip()
    purpose_of_stay, purpose_other = purpose_of_stay.strip(), purpose_other.strip()
    office_address = office_address.strip()
    if not name or len(name) > 80:
        raise HTTPException(status_code=422, detail="Enter a valid full name.")
    normalized_mobile = _normalize_phone(mobile)
    if bool(emergency_contact) != bool(emergency_contact_relationship) or (
        family_member_name and not emergency_contact
    ):
        raise HTTPException(
            status_code=422,
            detail="Enter the family member contact number and relationship together; a name is optional.",
        )
    if emergency_contact_relationship and emergency_contact_relationship not in FAMILY_RELATIONSHIPS:
        raise HTTPException(status_code=422, detail="Choose a relationship from the list.")
    normalized_emergency_contact = _normalize_phone(emergency_contact) if emergency_contact else ""
    purpose_of_stay = _validated_purpose_of_stay(purpose_of_stay, purpose_other)
    normalized_aadhaar = re.sub(r"\s", "", aadhaar)
    if normalized_aadhaar and not re.fullmatch(r"[0-9]{12}", normalized_aadhaar):
        raise HTTPException(status_code=422, detail="Aadhaar must contain 12 digits.")
    joined = parse_date(joining_date, "joining date")
    payment_due = due_date_after_one_month(joined)
    amount_due_paise = amount_to_paise(amount_due) if payment_status == "unpaid" and amount_due.strip() else 0
    requested_monthly_rent_paise = rent_to_paise(monthly_rent) if monthly_rent.strip() else None
    advance_amount_paise = nonnegative_amount_to_paise(advance_amount or "0", "advance amount")
    refundable_amount_paise = nonnegative_amount_to_paise(
        refundable_amount or "0", "refundable amount"
    )
    if payment_status == "paid" and amount_due.strip():
        raise HTTPException(status_code=422, detail="A paid resident cannot have an outstanding balance.")

    person_image = await read_optional_image(person_photo, "Person photo")
    aadhaar_image = await read_optional_aadhaar_document(aadhaar_photo, "Aadhaar document")
    resident_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    stored_documents: list[tuple[str, str, str]] = []
    try:
        for kind, image in (("person_photo", person_image), ("aadhaar_photo", aadhaar_image)):
            if image:
                contents, media_type = image
                stored_documents.append((save_encrypted_document(contents), kind, media_type))
        with database.transaction() as connection:
            if resident_email_hash and connection.execute(
                "SELECT 1 FROM residents WHERE resident_email_hash = ? AND checked_out_at IS NULL LIMIT 1",
                (resident_email_hash,),
            ).fetchone():
                raise HTTPException(
                    status_code=409,
                    detail="That email address is already linked to another active resident.",
                )
            room_record = connection.execute(
                "SELECT room.room_number, room.share_count, room.monthly_rent_paise, "
                "floor.floor_number, hostel.name AS hostel_name "
                "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE room.id = ? AND room.active = 1 AND hostel.owner_id = ?",
                (room, staff["owner_id"]),
            ).fetchone()
            if not room_record:
                raise HTTPException(status_code=422, detail="Choose a valid room.")
            reserved = connection.execute(
                "SELECT 1 FROM bookings WHERE room_id_reserved = ? AND status = 'visit_booked' "
                "AND cancelled_at IS NULL AND reservation_expires_at > ? LIMIT 1",
                (room, datetime.now(timezone.utc).isoformat()),
            ).fetchone()
            if reserved:
                raise HTTPException(status_code=409, detail="This room is reserved for a visit. Choose another room.")
            if bed_number > room_record["share_count"]:
                raise HTTPException(status_code=422, detail="That bed number exceeds this room's sharing capacity.")
            monthly_rent_override_paise = (
                requested_monthly_rent_paise
                if requested_monthly_rent_paise is not None
                and requested_monthly_rent_paise != int(room_record["monthly_rent_paise"])
                else None
            )
            connection.execute(
                "INSERT INTO residents (id, owner_id, name_ciphertext, mobile_ciphertext, "
                "resident_email_ciphertext, resident_email_hash, family_member_name_ciphertext, emergency_contact_ciphertext, "
                "emergency_contact_relationship_ciphertext, "
                "aadhaar_ciphertext, purpose_of_stay_ciphertext, office_address_ciphertext, room_id, bed_number, "
                "joining_date, payment_due_date, next_rent_charge_date, payment_status, amount_due_paise, monthly_rent_paise, "
                "advance_amount_paise, refundable_amount_paise, "
                "whatsapp_opt_in, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    resident_id,
                    staff["owner_id"],
                    encrypt_text(name),
                    encrypt_text(normalized_mobile),
                    encrypt_text(resident_email) if resident_email else None,
                    resident_email_hash,
                    encrypt_text(family_member_name) if family_member_name else None,
                    encrypt_text(normalized_emergency_contact) if normalized_emergency_contact else None,
                    encrypt_text(emergency_contact_relationship) if emergency_contact_relationship else None,
                    encrypt_text(normalized_aadhaar) if normalized_aadhaar else None,
                    encrypt_text(purpose_of_stay) if purpose_of_stay else None,
                    encrypt_text(office_address) if office_address else None,
                    room,
                    bed_number,
                    joined.isoformat(),
                    payment_due.isoformat(),
                    next_future_due_date(payment_due, datetime.now(ZoneInfo("Asia/Kolkata")).date()).isoformat(),
                    payment_status,
                    amount_due_paise,
                    monthly_rent_override_paise,
                    advance_amount_paise,
                    refundable_amount_paise,
                    int(whatsapp_opt_in),
                    staff["id"],
                    created_at,
                ),
            )
            monthly_rent_paise = (
                monthly_rent_override_paise
                if monthly_rent_override_paise is not None
                else room_record["monthly_rent_paise"]
            )
            initial_charge = amount_due_paise if payment_status == "unpaid" else monthly_rent_paise
            if initial_charge > 0:
                _record_resident_account_entry(
                    connection,
                    resident_id,
                    "charge",
                    initial_charge,
                    initial_charge,
                    joined,
                    staff["id"],
                    "Initial rent at check-in",
                )
                if payment_status == "paid":
                    _record_resident_account_entry(
                        connection,
                        resident_id,
                        "payment",
                        initial_charge,
                        -initial_charge,
                        joined,
                        staff["id"],
                        "Initial rent recorded as paid",
                    )
            for encrypted_path, kind, media_type in stored_documents:
                document_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT INTO documents (id, resident_id, kind, encrypted_path, media_type, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (document_id, resident_id, kind, encrypted_path, media_type, created_at),
                )
                database.write_audit(
                    connection,
                    staff["id"],
                    "document.upload",
                    "document",
                    document_id,
                    {"resident_id": resident_id, "kind": kind},
                )
            database.write_audit(
                connection,
                staff["id"],
                "resident.checkin",
                "resident",
                resident_id,
                {
                    "room": room_record["room_number"],
                    "room_id": room,
                    "room_number": room_record["room_number"],
                    "hostel_name": room_record["hostel_name"],
                    "floor_number": room_record["floor_number"],
                    "bed_number": bed_number,
                    "payment_status": payment_status,
                    "amount_due_paise": amount_due_paise,
                    "monthly_rent_paise": monthly_rent_paise,
                    "advance_amount_paise": advance_amount_paise,
                    "refundable_amount_paise": refundable_amount_paise,
                    "payment_due_date": payment_due.isoformat(),
                },
            )
    except sqlite3.IntegrityError as error:
        _cleanup_uploaded_documents([path for path, _, _ in stored_documents])
        if "residents.room_id, residents.bed_number" in str(error):
            raise HTTPException(status_code=409, detail="That bed is already occupied. Choose another bed.") from error
        if "active_resident_email_hash" in str(error):
            raise HTTPException(
                status_code=409,
                detail="That email address is already linked to another active resident.",
            ) from error
        raise HTTPException(status_code=409, detail="This resident could not be registered.") from error
    except Exception:
        _cleanup_uploaded_documents([path for path, _, _ in stored_documents])
        raise
    return {"id": resident_id}


@app.post("/api/residents/roster-import", status_code=201)
def import_resident_roster(
    payload: RosterImportRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    import_id = str(uuid.uuid4())
    assignments: list[dict[str, object]] = []
    errors: list[str] = []
    seen_mobiles: set[str] = set()

    with database.transaction() as connection:
        hostel = connection.execute(
            "SELECT id, name FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (payload.hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Choose a hostel belonging to your account.")
        rooms = connection.execute(
            "SELECT room.id, room.room_number, room.share_count, floor.floor_number "
            "FROM rooms room JOIN floors floor ON floor.id = room.floor_id "
            "WHERE floor.hostel_id = ? AND room.active = 1 "
            "AND CAST(floor.active AS TEXT) IN ('1', 'true') "
            "ORDER BY floor.floor_number, room.room_number",
            (payload.hostel_id,),
        ).fetchall()
        rooms_by_number: dict[str, list[sqlite3.Row]] = {}
        for room in rooms:
            rooms_by_number.setdefault(room["room_number"].casefold(), []).append(room)
        if not rooms:
            raise HTTPException(status_code=409, detail="Add active rooms before importing residents.")

        occupied: dict[str, set[int]] = {}
        resident_rows = connection.execute(
            "SELECT resident.room_id, resident.bed_number, resident.mobile_ciphertext "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "WHERE floor.hostel_id = ? AND resident.checked_out_at IS NULL",
            (payload.hostel_id,),
        ).fetchall()
        existing_mobiles = {
            decrypt_text(row["mobile_ciphertext"])
            for row in resident_rows
        }
        for row in resident_rows:
            occupied.setdefault(row["room_id"], set()).add(row["bed_number"])

        reserved_rows = connection.execute(
            "SELECT booking.room_id_reserved FROM bookings booking "
            "JOIN rooms room ON room.id = booking.room_id_reserved "
            "JOIN floors floor ON floor.id = room.floor_id "
            "WHERE floor.hostel_id = ? AND booking.status = 'visit_booked' "
            "AND booking.cancelled_at IS NULL AND booking.reservation_expires_at > ?",
            (payload.hostel_id, now_text),
        ).fetchall()
        reserved_rooms = {row["room_id_reserved"] for row in reserved_rows}
        planned_at = now_text

        for index, row in enumerate(payload.rows, start=1):
            row_errors: list[str] = []
            name = row.name.strip()
            room_number = row.room_number.strip()
            if not name:
                row_errors.append("enter a resident name")
            try:
                mobile = _normalize_phone(row.mobile.strip())
            except HTTPException as error:
                mobile = ""
                row_errors.append(str(error.detail))
            if mobile:
                if mobile in existing_mobiles or mobile in seen_mobiles:
                    row_errors.append("mobile number is already assigned to a resident or another row")
                seen_mobiles.add(mobile)
            emergency_contact = None
            if row.emergency_contact and row.emergency_contact.strip():
                try:
                    emergency_contact = _normalize_phone(row.emergency_contact.strip())
                except HTTPException as error:
                    row_errors.append(f"emergency contact {error.detail}")

            matching_rooms = rooms_by_number.get(room_number.casefold(), [])
            room = matching_rooms[0] if len(matching_rooms) == 1 else None
            if not matching_rooms:
                row_errors.append("room number was not found in this hostel")
            elif len(matching_rooms) > 1:
                row_errors.append("room number is ambiguous across floors; use a unique room number")
            bed_number = 0
            if room:
                if room["id"] in reserved_rooms:
                    row_errors.append("room is reserved for a visit")
                else:
                    free_beds = [
                        number
                        for number in range(1, room["share_count"] + 1)
                        if number not in occupied.get(room["id"], set())
                    ]
                    if not free_beds:
                        row_errors.append("room has no unoccupied beds")
                    else:
                        bed_number = free_beds[0]

            if row_errors:
                errors.append(f"Row {index}: {', '.join(row_errors)}.")
                continue

            joined = date.today()
            payment_due = row.payment_due_date
            amount_due_paise = 0
            resident_id = str(uuid.uuid4())
            try:
                connection.execute(
                    "INSERT INTO residents (id, owner_id, name_ciphertext, mobile_ciphertext, "
                    "emergency_contact_ciphertext, aadhaar_ciphertext, room_id, bed_number, joining_date, "
                    "payment_due_date, next_rent_charge_date, payment_status, amount_due_paise, "
                    "whatsapp_opt_in, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 'unpaid', ?, ?, ?, ?)",
                    (
                        resident_id,
                        staff["owner_id"],
                        encrypt_text(name),
                        encrypt_text(mobile),
                        encrypt_text(emergency_contact) if emergency_contact else None,
                        room["id"],
                        bed_number,
                        joined.isoformat(),
                        payment_due.isoformat(),
                        next_future_due_date(
                            payment_due,
                            datetime.now(ZoneInfo("Asia/Kolkata")).date(),
                        ).isoformat(),
                        amount_due_paise,
                        row.whatsapp_opt_in,
                        staff["id"],
                        planned_at,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise HTTPException(
                    status_code=409,
                    detail="A bed or roster row changed while importing. Refresh the resident list and review again.",
                ) from error
            occupied.setdefault(room["id"], set()).add(bed_number)
            assignments.append(
                {
                    "id": resident_id,
                    "name": name,
                    "room_number": room["room_number"],
                    "floor_number": room["floor_number"],
                    "bed_number": bed_number,
                }
            )
            database.write_audit(
                connection,
                staff["id"],
                "resident.checkin",
                "resident",
                resident_id,
                {
                    "room_id": room["id"],
                    "room_number": room["room_number"],
                    "hostel_name": hostel["name"],
                    "floor_number": room["floor_number"],
                    "bed_number": bed_number,
                    "payment_status": "unpaid",
                    "amount_due_paise": amount_due_paise,
                    "payment_due_date": payment_due.isoformat(),
                    "whatsapp_opt_in": row.whatsapp_opt_in,
                    "source": "roster_import",
                },
            )
            if row.whatsapp_opt_in:
                database.write_audit(
                    connection,
                    staff["id"],
                    "resident.whatsapp_consent",
                    "resident",
                    resident_id,
                    {"enabled": True, "previous_enabled": False, "source": "roster_import"},
                )

        if errors:
            raise HTTPException(status_code=422, detail="Import blocked: " + " ".join(errors))

        try:
            connection.execute(
                "INSERT INTO resident_roster_imports (id, hostel_id, imported_by, imported_at, imported_count) "
                "VALUES (?, ?, ?, ?, ?)",
                (import_id, payload.hostel_id, staff["id"], now_text, len(assignments)),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409,
                detail="This roster batch could not be recorded. Refresh and try again.",
            ) from error
        database.write_audit(
            connection,
            staff["id"],
            "resident.roster_import",
            "hostel",
            payload.hostel_id,
            {"import_id": import_id, "imported_count": len(assignments)},
        )

    return {"import_id": import_id, "imported_count": len(assignments), "assignments": assignments}


@app.post("/api/residents/{resident_id}/documents", status_code=201)
async def upload_resident_document(
    resident_id: str,
    kind: Literal["person_photo", "aadhaar_photo"] = Form(),
    document: UploadFile = File(...),
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str]:
    label = "Person photo" if kind == "person_photo" else "Aadhaar document"
    if kind == "person_photo":
        uploaded_document = await read_required_image(document, label)
    else:
        uploaded_document = await read_optional_aadhaar_document(document, label)
        if uploaded_document is None:
            raise HTTPException(status_code=422, detail=f"{label} is required.")
    with database.read_connection() as connection:
        resident = connection.execute(
            "SELECT resident.id FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not resident:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        if connection.execute(
            "SELECT 1 FROM documents WHERE resident_id = ? AND kind = ?",
            (resident_id, kind),
        ).fetchone():
            raise HTTPException(status_code=409, detail=f"{label} is already stored for this resident.")

    contents, media_type = uploaded_document
    encrypted_path = save_encrypted_document(contents)
    document_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with database.transaction() as connection:
            resident = connection.execute(
                "SELECT resident.id FROM residents resident "
                "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
                "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
                (resident_id, staff["owner_id"]),
            ).fetchone()
            if not resident:
                raise HTTPException(status_code=404, detail="Active resident not found.")
            connection.execute(
                "INSERT INTO documents (id, resident_id, kind, encrypted_path, media_type, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (document_id, resident_id, kind, encrypted_path, media_type, created_at),
            )
            database.write_audit(
                connection,
                staff["id"],
                "document.upload",
                "document",
                document_id,
                {"resident_id": resident_id, "kind": kind},
            )
    except sqlite3.IntegrityError as error:
        try:
            remove_encrypted_document(encrypted_path)
        except Exception:
            logger.exception("Could not remove an unreferenced resident document.")
        raise HTTPException(status_code=409, detail=f"{label} could not be saved; refresh and try again.") from error
    except Exception:
        try:
            remove_encrypted_document(encrypted_path)
        except Exception:
            logger.exception("Could not remove an unreferenced resident document.")
        raise
    return {"id": document_id}


@app.patch("/api/residents/{resident_id}/whatsapp-consent")
def update_resident_whatsapp_consent(
    resident_id: str,
    payload: WhatsAppConsentRequest,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, bool]:
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT resident.whatsapp_opt_in FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        connection.execute(
            "UPDATE residents SET whatsapp_opt_in = ? WHERE id = ? AND checked_out_at IS NULL",
            (int(payload.enabled), resident_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "resident.whatsapp_consent",
            "resident",
            resident_id,
            {"enabled": payload.enabled, "previous_enabled": bool(row["whatsapp_opt_in"])},
        )
    return {"whatsapp_opt_in": payload.enabled}


@app.get("/api/whatsapp/broadcast-status")
def whatsapp_broadcast_status(staff: dict[str, str] = Depends(require_admin_read)) -> dict[str, object]:
    broadcast_missing = []
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        broadcast_missing.append("WhatsApp Cloud API credentials")
    if not config.WHATSAPP_BROADCAST_TEMPLATE:
        broadcast_missing.append("an approved WhatsApp broadcast template")
    if not config.WHATSAPP_BROADCAST_LANGUAGE:
        broadcast_missing.append("the exact language/locale code for that template")
    reminder_missing = []
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        reminder_missing.append("WhatsApp Cloud API credentials")
    if not config.WHATSAPP_PAYMENT_REMINDER_TEMPLATE:
        reminder_missing.append("an approved payment reminder template")
    if not config.WHATSAPP_PAYMENT_REMINDER_LANGUAGE:
        reminder_missing.append("the exact language/locale code for that template")
    return {
        "ready": not broadcast_missing,
        "reason": (
            "WhatsApp broadcasts are ready."
            if not broadcast_missing
            else f"Sending is disabled until you configure {' and '.join(broadcast_missing)}."
        ),
        "payment_reminders_ready": not reminder_missing,
        "payment_reminders_reason": (
            "WhatsApp payment reminders are ready."
            if not reminder_missing
            else f"Sending is disabled until you configure {' and '.join(reminder_missing)}."
        ),
    }


@app.post("/api/whatsapp/broadcast")
async def send_whatsapp_broadcast(
    payload: WhatsAppBroadcastRequest,
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API credentials are not configured.")
    if not config.WHATSAPP_BROADCAST_TEMPLATE:
        raise HTTPException(
            status_code=503,
            detail="An approved WhatsApp broadcast template must be configured before sending.",
        )
    if not config.WHATSAPP_BROADCAST_LANGUAGE:
        raise HTTPException(
            status_code=503,
            detail="The exact language/locale code for the approved WhatsApp broadcast template must be configured before sending.",
        )
    message = payload.message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="Enter an announcement message.")
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT id FROM hostels WHERE id = ? AND owner_id = ? AND active = 1",
            (payload.hostel_id, staff["owner_id"]),
        ).fetchone()
        if not hostel:
            raise HTTPException(status_code=404, detail="Active hostel not found.")
        recipients = connection.execute(
            "SELECT resident.id, resident.name_ciphertext, resident.mobile_ciphertext FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE hostel.id = ? AND hostel.owner_id = ? AND hostel.active = 1 "
            "AND resident.checked_out_at IS NULL AND resident.whatsapp_opt_in = 1 "
            "ORDER BY resident.created_at",
            (payload.hostel_id, staff["owner_id"]),
        ).fetchall()
    if not recipients:
        raise HTTPException(status_code=409, detail="No active guests in this hostel have opted in to WhatsApp updates.")

    semaphore = asyncio.Semaphore(5)

    async def send_one(recipient: sqlite3.Row) -> tuple[bool, dict[str, str] | None]:
        try:
            async with semaphore:
                await _send_whatsapp_template_message(
                    _whatsapp_recipient_number(decrypt_text(recipient["mobile_ciphertext"])),
                    config.WHATSAPP_BROADCAST_TEMPLATE,
                    config.WHATSAPP_BROADCAST_LANGUAGE,
                    [message],
                )
        except (httpx.HTTPError, HTTPException) as error:
            reason = _whatsapp_delivery_failure_reason(error)
            logger.warning(
                "WhatsApp broadcast delivery failed for resident %s (%s): %s",
                recipient["id"],
                type(error).__name__,
                reason,
            )
            return False, {
                "id": recipient["id"],
                "name": decrypt_text(recipient["name_ciphertext"]),
                "reason": reason,
            }
        return True, None

    delivery_results = await asyncio.gather(*(send_one(recipient) for recipient in recipients))
    failed_residents = [failure for sent, failure in delivery_results if not sent and failure]
    sent_count = len(delivery_results) - len(failed_residents)
    with database.transaction() as connection:
        database.write_audit(
            connection,
            staff["id"],
            "whatsapp.broadcast",
            "hostel",
            payload.hostel_id,
            {
                "recipient_count": len(recipients),
                "sent_count": sent_count,
                "failed_count": len(failed_residents),
                "message_sha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
            },
        )
    return {
        "recipient_count": len(recipients),
        "sent_count": sent_count,
        "failed_count": len(failed_residents),
        "failed_residents": failed_residents,
    }


@app.post("/api/whatsapp/payment-reminders")
async def send_whatsapp_payment_reminders(
    staff: dict[str, str] = Depends(require_admin),
) -> dict[str, object]:
    return await _dispatch_whatsapp_payment_reminders(staff["owner_id"], staff["id"])


async def _dispatch_whatsapp_payment_reminders(
    owner_id: str | None,
    actor_id: str | None,
) -> dict[str, object]:
    if not config.WHATSAPP_ACCESS_TOKEN or not config.WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=503, detail="WhatsApp Cloud API credentials are not configured.")
    if not config.WHATSAPP_PAYMENT_REMINDER_TEMPLATE:
        raise HTTPException(
            status_code=503,
            detail="An approved WhatsApp payment reminder template must be configured before sending.",
        )
    if not config.WHATSAPP_PAYMENT_REMINDER_LANGUAGE:
        raise HTTPException(
            status_code=503,
            detail="The exact language/locale code for the approved WhatsApp payment reminder template must be configured before sending.",
        )

    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    cooldown_cutoff = (today - timedelta(days=1)).isoformat()
    sent_date = today.isoformat()
    now = datetime.now(timezone.utc).isoformat()
    owner_filter = "AND hostel.owner_id = ?" if owner_id else "AND hostel.owner_id IS NOT NULL"
    owner_parameters = (owner_id,) if owner_id else ()
    with database.transaction() as connection:
        eligible = connection.execute(
            "SELECT resident.id, resident.name_ciphertext, resident.mobile_ciphertext, "
            "resident.payment_due_date, resident.amount_due_paise, hostel.name AS hostel_name "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE hostel.active = 1 AND resident.checked_out_at IS NULL "
            "AND resident.payment_status = 'unpaid' AND resident.amount_due_paise > 0 "
            "AND resident.whatsapp_opt_in = 1 "
            f"{owner_filter} ORDER BY resident.created_at",
            owner_parameters,
        ).fetchall()
        candidates = connection.execute(
            "SELECT resident.id, resident.name_ciphertext, resident.mobile_ciphertext, "
            "resident.payment_due_date, resident.amount_due_paise, hostel.name AS hostel_name "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE hostel.active = 1 AND resident.checked_out_at IS NULL "
            "AND resident.payment_status = 'unpaid' AND resident.amount_due_paise > 0 "
            "AND resident.whatsapp_opt_in = 1 "
            f"{owner_filter} "
            "AND NOT EXISTS (SELECT 1 FROM whatsapp_payment_reminders reminder "
            "WHERE reminder.resident_id = resident.id AND reminder.sent_date >= ?) "
            "ORDER BY resident.created_at",
            (*owner_parameters, cooldown_cutoff),
        ).fetchall()
        recipients = []
        for candidate in candidates:
            reservation = connection.execute(
                "INSERT OR IGNORE INTO whatsapp_payment_reminders (resident_id, sent_date, created_at) "
                "VALUES (?, ?, ?)",
                (candidate["id"], sent_date, now),
            )
            if reservation.rowcount:
                recipients.append(candidate)

    semaphore = asyncio.Semaphore(5)

    async def send_one(recipient: sqlite3.Row) -> tuple[bool, dict[str, str] | None]:
        try:
            async with semaphore:
                await _send_whatsapp_template_message(
                    _whatsapp_recipient_number(decrypt_text(recipient["mobile_ciphertext"])),
                    config.WHATSAPP_PAYMENT_REMINDER_TEMPLATE,
                    config.WHATSAPP_PAYMENT_REMINDER_LANGUAGE,
                    _payment_reminder_template_parameters(recipient),
                )
        except (httpx.HTTPError, HTTPException) as error:
            reason = _whatsapp_delivery_failure_reason(error)
            logger.warning(
                "WhatsApp payment reminder delivery failed for resident %s (%s): %s",
                recipient["id"],
                type(error).__name__,
                reason,
            )
            with database.transaction() as connection:
                connection.execute(
                    "DELETE FROM whatsapp_payment_reminders WHERE resident_id = ? AND sent_date = ?",
                    (recipient["id"], sent_date),
                )
            return False, {
                "id": recipient["id"],
                "name": decrypt_text(recipient["name_ciphertext"]),
                "reason": reason,
            }
        return True, None

    delivery_results = await asyncio.gather(*(send_one(recipient) for recipient in recipients))
    failed_residents = [failure for sent, failure in delivery_results if not sent and failure]
    sent_count = len(delivery_results) - len(failed_residents)
    skipped_count = len(eligible) - len(recipients)
    with database.transaction() as connection:
        database.write_audit(
            connection,
            actor_id,
            "whatsapp.payment_reminders",
            "staff",
            owner_id,
            {
                "eligible_count": len(eligible),
                "sent_count": sent_count,
                "skipped_count": skipped_count,
                "failed_count": len(failed_residents),
            },
        )
    return {
        "eligible_count": len(eligible),
        "sent_count": sent_count,
        "skipped_count": skipped_count,
        "failed_count": len(failed_residents),
        "failed_residents": failed_residents,
    }


@app.post("/api/residents/{resident_id}/payment")
def mark_payment_paid(resident_id: str, staff: dict[str, str] = Depends(require_write)) -> dict[str, str]:
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT resident.amount_due_paise, resident.payment_status FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        connection.execute(
            "UPDATE residents SET payment_status = 'paid', amount_due_paise = 0 WHERE id = ?",
            (resident_id,),
        )
        amount_paid_paise = int(row["amount_due_paise"])
        if amount_paid_paise > 0:
            _record_resident_account_entry(
                connection,
                resident_id,
                "payment",
                amount_paid_paise,
                -amount_paid_paise,
                datetime.now(ZoneInfo("Asia/Kolkata")).date(),
                staff["id"],
                "Payment marked as received",
            )
        database.write_audit(
            connection,
            staff["id"],
            "payment.mark_paid",
            "resident",
            resident_id,
            {"previous_status": row["payment_status"], "amount_paid_paise": row["amount_due_paise"]},
        )
    return {"status": "paid"}


@app.patch("/api/residents/{resident_id}/payment")
def update_payment_balance(
    resident_id: str,
    payload: PaymentBalanceRequest,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, int | str]:
    amount_due_paise = amount_to_paise(str(payload.amount_due))
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT resident.amount_due_paise, resident.payment_status FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        if row["payment_status"] != "unpaid":
            raise HTTPException(status_code=409, detail="Only unpaid residents can have a balance set.")
        connection.execute(
            "UPDATE residents SET amount_due_paise = ? WHERE id = ?",
            (amount_due_paise, resident_id),
        )
        balance_delta = amount_due_paise - int(row["amount_due_paise"])
        if balance_delta:
            _record_resident_account_entry(
                connection,
                resident_id,
                "adjustment",
                abs(balance_delta),
                balance_delta,
                datetime.now(ZoneInfo("Asia/Kolkata")).date(),
                staff["id"],
                "Outstanding balance updated",
            )
        database.write_audit(
            connection,
            staff["id"],
            "payment.balance_updated",
            "resident",
            resident_id,
            {
                "previous_amount_due_paise": row["amount_due_paise"],
                "amount_due_paise": amount_due_paise,
            },
        )
    return {"status": "unpaid", "amount_due_paise": amount_due_paise}


@app.post("/api/residents/{resident_id}/checkout")
def checkout_resident(
    resident_id: str,
    payload: ResidentCheckoutRequest,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, int | str]:
    refund_amount_paise = nonnegative_amount_to_paise(str(payload.refund_amount), "refund amount")
    checkout_date = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT resident.room_id, resident.bed_number, resident.amount_due_paise, "
            "resident.payment_status, room.room_number, floor.floor_number, hostel.name AS hostel_name "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        if int(row["amount_due_paise"]) > 0:
            raise HTTPException(
                status_code=409,
                detail="Settle the outstanding balance or explicitly adjust it to zero before checkout.",
            )
        received_row = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN entry_type = 'payment' THEN amount_paise "
            "WHEN entry_type = 'refund' THEN -amount_paise ELSE 0 END), 0) AS net_received_paise "
            "FROM resident_account_entries WHERE resident_ref = ?",
            (resident_id,),
        ).fetchone()
        net_received_paise = max(0, int(received_row["net_received_paise"]))
        if refund_amount_paise > net_received_paise:
            raise HTTPException(
                status_code=422,
                detail="Refund cannot exceed the payments actually recorded as received.",
            )
        if refund_amount_paise:
            _record_resident_account_entry(
                connection,
                resident_id,
                "refund",
                refund_amount_paise,
                0,
                checkout_date,
                staff["id"],
                "Refund issued at checkout",
            )
        connection.execute(
            "UPDATE residents SET checked_out_at = ?, planned_checkout_date = NULL WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), resident_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "resident.checkout",
            "resident",
            resident_id,
            {
                "room_id": row["room_id"],
                "room": row["room_number"],
                "floor_number": row["floor_number"],
                "hostel_name": row["hostel_name"],
                "bed_number": row["bed_number"],
                "refund_amount_paise": refund_amount_paise,
            },
        )
    return {"status": "checked_out", "refund_amount_paise": refund_amount_paise}


@app.delete("/api/residents/{resident_id}")
def reject_direct_resident_checkout(
    resident_id: str,
    staff: dict[str, str] = Depends(require_write),
) -> None:
    with database.read_connection() as connection:
        resident = connection.execute(
            "SELECT resident.id FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
    if not resident:
        raise HTTPException(status_code=404, detail="Active resident not found.")
    raise HTTPException(
        status_code=405,
        detail="Complete the checkout settlement workflow before checking out a resident.",
        headers={"Allow": "POST"},
    )


@app.patch("/api/residents/{resident_id}/planned-checkout")
def update_resident_planned_checkout(
    resident_id: str,
    payload: ResidentPlannedCheckoutRequest,
    staff: dict[str, str] = Depends(require_write),
) -> dict[str, str | None]:
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    planned_checkout_date = payload.planned_checkout_date
    if planned_checkout_date and planned_checkout_date < today:
        raise HTTPException(status_code=422, detail="The planned checkout date cannot be in the past.")
    with database.transaction() as connection:
        resident = connection.execute(
            "SELECT resident.id FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.id = ? AND resident.checked_out_at IS NULL AND hostel.owner_id = ?",
            (resident_id, staff["owner_id"]),
        ).fetchone()
        if not resident:
            raise HTTPException(status_code=404, detail="Active resident not found.")
        connection.execute(
            "UPDATE residents SET planned_checkout_date = ? WHERE id = ?",
            (planned_checkout_date.isoformat() if planned_checkout_date else None, resident_id),
        )
        database.write_audit(
            connection,
            staff["id"],
            "resident.planned_checkout_updated",
            "resident",
            resident_id,
            {"planned_checkout_date": planned_checkout_date.isoformat() if planned_checkout_date else None},
        )
    return {"planned_checkout_date": planned_checkout_date.isoformat() if planned_checkout_date else None}


@app.get("/api/scheduled-exits")
def scheduled_exits(
    limit: int = Query(default=RESIDENT_PAGE_SIZE, ge=1, le=RESIDENT_PAGE_MAX),
    offset: int = Query(default=0, ge=0),
    staff: dict[str, str] = Depends(current_staff),
) -> dict[str, object]:
    with database.read_connection() as connection:
        total = connection.execute(
            "SELECT COUNT(*) FROM residents resident "
            "JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NULL AND resident.planned_checkout_date IS NOT NULL "
            "AND hostel.owner_id = ?",
            (staff["owner_id"],),
        ).fetchone()[0]
        offset = min(offset, max(0, ((total - 1) // limit) * limit))
        rows = connection.execute(
            "SELECT resident.id, resident.name_ciphertext, resident.joining_date, "
            "resident.planned_checkout_date, resident.payment_status, resident.amount_due_paise, "
            "room.room_number, floor.floor_number, hostel.id AS hostel_id, hostel.name AS hostel_name "
            "FROM residents resident JOIN rooms room ON room.id = resident.room_id "
            "JOIN floors floor ON floor.id = room.floor_id JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE resident.checked_out_at IS NULL AND resident.planned_checkout_date IS NOT NULL "
            "AND hostel.owner_id = ? "
            "ORDER BY resident.planned_checkout_date, resident.created_at, resident.id "
            "LIMIT ? OFFSET ?",
            (staff["owner_id"], limit, offset),
        ).fetchall()
    residents = [
        {
            "id": row["id"],
            "name": decrypt_text(row["name_ciphertext"]),
            "hostel_id": row["hostel_id"],
            "hostel_name": row["hostel_name"],
            "floor_number": row["floor_number"],
            "room": row["room_number"],
            "joining_date": row["joining_date"],
            "planned_checkout_date": row["planned_checkout_date"],
            "payment_status": row["payment_status"],
            "amount_due_paise": row["amount_due_paise"],
        }
        for row in rows
    ]
    return {
        "residents": residents,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_previous": offset > 0,
            "has_next": offset + len(residents) < total,
        },
    }


@app.get("/api/documents/{document_id}")
def download_document(
    document_id: str,
    inline: bool = Query(default=False),
    staff: dict[str, str] = Depends(current_staff),
) -> Response:
    if not inline and staff["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only the hostel owner can download resident documents.")
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT document.encrypted_path, document.media_type, document.resident_id, document.kind "
            "FROM documents document "
            "JOIN residents resident ON resident.id = document.resident_id "
            "JOIN rooms room ON room.id = resident.room_id JOIN floors floor ON floor.id = room.floor_id "
            "JOIN hostels hostel ON hostel.id = floor.hostel_id "
            "WHERE document.id = ? AND hostel.owner_id = ? AND resident.retention_purging_at IS NULL",
            (document_id, staff["owner_id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Document not found.")
        if inline and row["media_type"] not in IMAGE_FORMATS:
            raise HTTPException(status_code=415, detail="Only image documents can be previewed.")
        database.write_audit(
            connection,
            staff["id"],
            "document.preview" if inline else "document.download",
            "document",
            document_id,
            {"resident_id": row["resident_id"]},
        )
    return Response(
        content=read_document(row["encrypted_path"]),
        media_type=row["media_type"],
        headers={
            "Content-Disposition": (
                f"inline; filename={document_download_filename(row['kind'], row['media_type'])}"
                if inline
                else f'attachment; filename="{document_download_filename(row["kind"], row["media_type"])}"'
            ),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/audit")
def audit_log(limit: int = 100, staff: dict[str, str] = Depends(current_staff)) -> list[dict[str, object]]:
    if staff["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    limit = max(1, min(limit, 500))
    with database.read_connection() as connection:
        rows = connection.execute(
            "SELECT a.action, a.entity_type, a.entity_id, a.details_json, a.created_at, s.username "
            "FROM audit_log a LEFT JOIN staff s ON s.id = a.staff_id "
            "WHERE a.staff_id IN (SELECT id FROM staff WHERE owner_id = ?) "
            "ORDER BY a.created_at DESC LIMIT ?",
            (staff["owner_id"], limit),
        ).fetchall()
    return [
        {
            "action": row["action"],
            "entity_type": row["entity_type"],
            "entity_id": row["entity_id"],
            "details": json.loads(row["details_json"]),
            "created_at": row["created_at"],
            "staff_username": row["username"] or "system",
        }
        for row in rows
    ]


@app.get("/api/staff")
def list_staff(staff: dict[str, str] = Depends(current_staff)) -> list[dict[str, object]]:
    if staff["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access is required.")
    with database.read_connection() as connection:
        rows = connection.execute(
            "SELECT id, username, role, active, created_at FROM staff WHERE owner_id = ? ORDER BY username",
            (staff["owner_id"],),
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/staff", status_code=201)
def create_staff(payload: StaffRequest, staff: dict[str, str] = Depends(require_admin)) -> dict[str, str]:
    if payload.role != "warden":
        raise HTTPException(status_code=403, detail="Only the employer portal can register hostel owners.")
    staff_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    staff_id,
                    staff_id if payload.role == "admin" else staff["owner_id"],
                    payload.username,
                    hash_password(payload.password),
                    payload.role,
                    created_at,
                ),
            )
            database.write_audit(
                connection,
                staff["id"],
                "staff.create",
                "staff",
                staff_id,
                {"username": payload.username, "role": payload.role},
            )
    except sqlite3.IntegrityError as error:
        raise HTTPException(status_code=409, detail="That username is already in use.") from error
    return {"id": staff_id, "username": payload.username, "role": payload.role}