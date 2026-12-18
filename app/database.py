import json
import os
import re
import secrets
import sqlite3
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from app import config
from app.accounting import next_future_due_date
from app.security import decrypt_text, hash_address


SCHEMA = """
CREATE TABLE IF NOT EXISTS staff (
    id TEXT PRIMARY KEY,
    owner_id TEXT REFERENCES staff(id),
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    client_name_ciphertext TEXT,
    email_ciphertext TEXT,
    email_hash TEXT,
    email_verified_at TEXT,
    referral_code TEXT,
    owner_referral_code TEXT,
    referred_by_owner_id TEXT REFERENCES staff(id),
    password_reset_required INTEGER NOT NULL DEFAULT 0 CHECK (password_reset_required IN (0, 1)),
    subscription_required INTEGER NOT NULL DEFAULT 0 CHECK (subscription_required IN (0, 1)),
    trial_started_at TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'warden')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    staff_id TEXT NOT NULL REFERENCES staff(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_accounts (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    recovery_email TEXT,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_sessions (
    token_hash TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    account_id TEXT NOT NULL REFERENCES platform_accounts(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_password_resets (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES platform_accounts(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS platform_password_reset_account ON platform_password_resets(account_id, created_at DESC);
CREATE TABLE IF NOT EXISTS marketing_referral_codes (
    id TEXT PRIMARY KEY,
    code TEXT NOT NULL UNIQUE COLLATE NOCASE,
    influencer_name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_by TEXT NOT NULL REFERENCES platform_accounts(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS marketing_referral_code_active ON marketing_referral_codes(active, created_at DESC);
CREATE TABLE IF NOT EXISTS staff_email_verifications (
    id TEXT PRIMARY KEY,
    staff_id TEXT NOT NULL REFERENCES staff(id) ON DELETE CASCADE,
    email_ciphertext TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_email_verification_account
ON staff_email_verifications(staff_id, created_at DESC);
CREATE TABLE IF NOT EXISTS staff_password_resets (
    id TEXT PRIMARY KEY,
    staff_id TEXT NOT NULL REFERENCES staff(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_password_reset_account
ON staff_password_resets(staff_id, created_at DESC);
CREATE TABLE IF NOT EXISTS subscription_payments (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES staff(id),
    billing_period TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'received')),
    received_at TEXT,
    received_by TEXT REFERENCES platform_accounts(id),
    created_by TEXT NOT NULL REFERENCES platform_accounts(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, billing_period)
);
CREATE INDEX IF NOT EXISTS subscription_status_due ON subscription_payments(status, due_date);
CREATE TABLE IF NOT EXISTS hostels (
    id TEXT PRIMARY KEY,
    owner_id TEXT REFERENCES staff(id),
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    terms_text TEXT,
    terms_version INTEGER NOT NULL DEFAULT 1,
    public_listing INTEGER NOT NULL DEFAULT 0 CHECK (public_listing IN (0, 1)),
    latitude REAL,
    longitude REAL,
    ac_type TEXT NOT NULL DEFAULT 'mixed' CHECK (ac_type IN ('ac', 'mixed')),
    address_ciphertext TEXT,
    location_ciphertext TEXT,
    owner_mobile_ciphertext TEXT,
    created_by TEXT NOT NULL REFERENCES staff(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hostel_photos (
    id TEXT PRIMARY KEY,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    encrypted_path TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL CHECK (media_type IN ('image/jpeg', 'image/png', 'image/webp')),
    size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS hostel_photos_order
ON hostel_photos(hostel_id, created_at, id);
CREATE TABLE IF NOT EXISTS floors (
    id TEXT PRIMARY KEY,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    floor_number INTEGER NOT NULL CHECK (floor_number BETWEEN 1 AND 99),
    floor_type TEXT NOT NULL DEFAULT 'standard' CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse')),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    floor_id TEXT NOT NULL REFERENCES floors(id) ON DELETE CASCADE,
    room_number TEXT NOT NULL,
    share_count INTEGER NOT NULL CHECK (share_count BETWEEN 1 AND 20),
    ac_type TEXT NOT NULL DEFAULT 'non_ac' CHECK (ac_type IN ('ac', 'non_ac')),
    monthly_rent_paise INTEGER NOT NULL DEFAULT 0 CHECK (monthly_rent_paise >= 0),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS room_type_charges (
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    floor_type TEXT NOT NULL DEFAULT 'standard' CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse')),
    share_count INTEGER NOT NULL CHECK (share_count BETWEEN 1 AND 20),
    ac_type TEXT NOT NULL DEFAULT 'non_ac' CHECK (ac_type IN ('ac', 'non_ac')),
    monthly_rent_paise INTEGER NOT NULL CHECK (monthly_rent_paise >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (hostel_id, floor_type, share_count, ac_type)
);
CREATE TABLE IF NOT EXISTS residents (
    id TEXT PRIMARY KEY,
    owner_id TEXT REFERENCES staff(id),
    name_ciphertext TEXT NOT NULL,
    mobile_ciphertext TEXT NOT NULL,
    resident_email_ciphertext TEXT,
    resident_email_hash TEXT,
    password_hash TEXT,
    contact_email_ciphertext TEXT,
    family_member_name_ciphertext TEXT,
    emergency_contact_ciphertext TEXT,
    emergency_contact_relationship_ciphertext TEXT,
    aadhaar_ciphertext TEXT,
    purpose_of_stay_ciphertext TEXT,
    office_address_ciphertext TEXT,
    room_id TEXT NOT NULL REFERENCES rooms(id),
    bed_number INTEGER NOT NULL CHECK (bed_number BETWEEN 1 AND 20),
    joining_date TEXT NOT NULL,
    payment_due_date TEXT NOT NULL,
    payment_status TEXT NOT NULL CHECK (payment_status IN ('paid', 'unpaid')),
    amount_due_paise INTEGER NOT NULL DEFAULT 0 CHECK (amount_due_paise >= 0),
    monthly_rent_paise INTEGER CHECK (monthly_rent_paise IS NULL OR monthly_rent_paise >= 0),
    advance_amount_paise INTEGER NOT NULL DEFAULT 0 CHECK (advance_amount_paise >= 0),
    refundable_amount_paise INTEGER NOT NULL DEFAULT 0 CHECK (refundable_amount_paise >= 0),
    next_rent_charge_date TEXT,
    planned_checkout_date TEXT,
    aadhaar_last4_only INTEGER NOT NULL DEFAULT 0 CHECK (aadhaar_last4_only IN (0, 1)),
    whatsapp_opt_in INTEGER NOT NULL DEFAULT 0 CHECK (whatsapp_opt_in IN (0, 1)),
    created_by TEXT NOT NULL REFERENCES staff(id),
    created_at TEXT NOT NULL,
    checked_out_at TEXT,
    retention_purging_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS active_bed_assignment
ON residents(room_id, bed_number) WHERE checked_out_at IS NULL;
CREATE INDEX IF NOT EXISTS active_resident_joining_order
ON residents(joining_date DESC, created_at DESC, id DESC) WHERE checked_out_at IS NULL;
CREATE TABLE IF NOT EXISTS resident_account_entries (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    resident_ref TEXT NOT NULL,
    resident_id TEXT REFERENCES residents(id) ON DELETE SET NULL,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('charge', 'payment', 'refund', 'adjustment', 'opening_balance')),
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    balance_delta_paise INTEGER NOT NULL,
    effective_date TEXT NOT NULL,
    billing_period TEXT NOT NULL,
    resident_name_ciphertext TEXT NOT NULL,
    resident_mobile_ciphertext TEXT NOT NULL,
    floor_number INTEGER NOT NULL,
    room_number TEXT NOT NULL,
    bed_number INTEGER NOT NULL,
    payment_due_date TEXT NOT NULL,
    description TEXT NOT NULL,
    created_by TEXT REFERENCES staff(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resident_account_hostel_date
ON resident_account_entries(hostel_id, effective_date, resident_ref);
CREATE INDEX IF NOT EXISTS resident_account_resident_date
ON resident_account_entries(resident_ref, effective_date);
CREATE INDEX IF NOT EXISTS resident_account_created_at
ON resident_account_entries(created_at);
CREATE TABLE IF NOT EXISTS resident_login_challenges (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 5),
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resident_login_challenge_expiry
ON resident_login_challenges(expires_at);
CREATE TABLE IF NOT EXISTS resident_login_sessions (
    token_hash TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    authentication_method TEXT NOT NULL DEFAULT 'email_code'
        CHECK (authentication_method IN ('email_code', 'password')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resident_login_session_expiry
ON resident_login_sessions(expires_at);
CREATE TABLE IF NOT EXISTS resident_login_rate_limits (
    scope TEXT NOT NULL CHECK (scope IN ('ip', 'email')),
    subject_hash TEXT NOT NULL,
    window_start TEXT NOT NULL,
    request_count INTEGER NOT NULL CHECK (request_count > 0),
    PRIMARY KEY (scope, subject_hash, window_start)
);
CREATE INDEX IF NOT EXISTS resident_login_rate_limit_window
ON resident_login_rate_limits(window_start);
CREATE TABLE IF NOT EXISTS resident_service_posts (
    id TEXT PRIMARY KEY,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('menu', 'announcement')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    service_date TEXT,
    created_by TEXT NOT NULL REFERENCES staff(id),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resident_service_post_lookup
ON resident_service_posts(hostel_id, kind, service_date, created_at DESC);
CREATE TABLE IF NOT EXISTS resident_complaints (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    subject_ciphertext TEXT NOT NULL,
    description_ciphertext TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'resolved')),
    owner_note_ciphertext TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resident_complaint_hostel_status
ON resident_complaints(hostel_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS resident_complaint_resident
ON resident_complaints(resident_id, created_at DESC);
CREATE TABLE IF NOT EXISTS resident_complaint_photos (
    id TEXT PRIMARY KEY,
    complaint_id TEXT NOT NULL UNIQUE REFERENCES resident_complaints(id) ON DELETE CASCADE,
    encrypted_path TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resident_vacate_requests (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    planned_checkout_date TEXT NOT NULL,
    reason_ciphertext TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    owner_response_ciphertext TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_vacate_request_per_resident
ON resident_vacate_requests(resident_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS resident_vacate_hostel_status
ON resident_vacate_requests(hostel_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS resident_vacate_resident
ON resident_vacate_requests(resident_id, created_at DESC);
CREATE TABLE IF NOT EXISTS monthly_report_settings (
    hostel_id TEXT PRIMARY KEY REFERENCES hostels(id) ON DELETE CASCADE,
    email_recipients_ciphertext TEXT NOT NULL,
    whatsapp_number_ciphertext TEXT NOT NULL,
    updated_by TEXT REFERENCES staff(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS monthly_report_deliveries (
    id TEXT PRIMARY KEY,
    hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE,
    report_year INTEGER NOT NULL,
    report_month INTEGER NOT NULL CHECK (report_month BETWEEN 1 AND 12),
    channel TEXT NOT NULL CHECK (channel IN ('email', 'whatsapp')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
    error_message TEXT,
    sent_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS monthly_report_delivery_lookup
ON monthly_report_deliveries(hostel_id, report_year, report_month, channel, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS monthly_report_delivery_once
ON monthly_report_deliveries(hostel_id, report_year, report_month, channel);
CREATE TABLE IF NOT EXISTS resident_roster_imports (
    id TEXT PRIMARY KEY,
    hostel_id TEXT NOT NULL REFERENCES hostels(id),
    imported_by TEXT NOT NULL REFERENCES staff(id),
    imported_at TEXT NOT NULL,
    imported_count INTEGER NOT NULL CHECK (imported_count > 0)
);
CREATE TABLE IF NOT EXISTS whatsapp_payment_reminders (
    resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    sent_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (resident_id, sent_date)
);
CREATE TABLE IF NOT EXISTS registration_invites (
    id TEXT PRIMARY KEY,
    hostel_id TEXT NOT NULL REFERENCES hostels(id),
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES staff(id),
    created_at TEXT NOT NULL,
    used_at TEXT,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS registration_invite_hostel
ON registration_invites(hostel_id, created_at DESC);
CREATE TABLE IF NOT EXISTS registration_applications (
    id TEXT PRIMARY KEY,
    invite_id TEXT NOT NULL UNIQUE REFERENCES registration_invites(id),
    hostel_id TEXT NOT NULL REFERENCES hostels(id),
    name_ciphertext TEXT NOT NULL,
    mobile_ciphertext TEXT NOT NULL,
    contact_email_ciphertext TEXT,
    family_member_name_ciphertext TEXT,
    emergency_contact_ciphertext TEXT,
    emergency_contact_relationship_ciphertext TEXT,
    aadhaar_ciphertext TEXT,
    purpose_of_stay_ciphertext TEXT,
    office_address_ciphertext TEXT,
    whatsapp_opt_in INTEGER NOT NULL DEFAULT 0 CHECK (whatsapp_opt_in IN (0, 1)),
    terms_accepted_at TEXT,
    terms_version TEXT,
    terms_accepted_text TEXT,
    person_photo_path TEXT,
    person_photo_media_type TEXT,
    aadhaar_photo_path TEXT,
    aadhaar_photo_media_type TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved')),
    submitted_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_by TEXT REFERENCES staff(id),
    resident_id TEXT REFERENCES residents(id),
    retention_purging_at TEXT
);
CREATE INDEX IF NOT EXISTS registration_application_hostel_status
ON registration_applications(hostel_id, status, submitted_at DESC);
CREATE INDEX IF NOT EXISTS registration_application_resident_terms
ON registration_applications(resident_id, terms_accepted_at DESC) WHERE resident_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES staff(id),
    hostel_id TEXT NOT NULL REFERENCES hostels(id),
    student_name TEXT,
    phone TEXT NOT NULL,
    phone_hash TEXT NOT NULL,
    source_ip_hash TEXT,
    sharing_needed INTEGER CHECK (sharing_needed BETWEEN 1 AND 20),
    budget INTEGER CHECK (budget >= 0),
    status TEXT NOT NULL CHECK (status IN ('enquiry', 'visit_booked', 'joined')),
    visit_time TEXT,
    room_id_reserved TEXT REFERENCES rooms(id),
    reservation_expires_at TEXT,
    language TEXT NOT NULL DEFAULT 'en',
    cancelled_at TEXT,
    resident_id TEXT REFERENCES residents(id),
    created_by TEXT REFERENCES staff(id),
    confirmed_by TEXT REFERENCES staff(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS booking_owner_status ON bookings(owner_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS booking_room_reservation ON bookings(room_id_reserved, reservation_expires_at);
CREATE INDEX IF NOT EXISTS booking_phone_lookup ON bookings(phone_hash, hostel_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS active_room_reservation ON bookings(room_id_reserved)
WHERE status = 'visit_booked' AND cancelled_at IS NULL;
CREATE INDEX IF NOT EXISTS active_booking_phone_reservation ON bookings(phone_hash, reservation_expires_at)
WHERE status = 'visit_booked' AND cancelled_at IS NULL;
CREATE TABLE IF NOT EXISTS booking_rate_limits (
    scope TEXT NOT NULL CHECK (scope IN ('ip', 'phone')),
    subject_hash TEXT NOT NULL,
    window_start TEXT NOT NULL,
    request_count INTEGER NOT NULL CHECK (request_count > 0),
    PRIMARY KEY (scope, subject_hash)
);
CREATE INDEX IF NOT EXISTS booking_rate_limit_window ON booking_rate_limits(window_start);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL REFERENCES residents(id),
    kind TEXT NOT NULL CHECK (kind IN ('person_photo', 'aadhaar_photo')),
    encrypted_path TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (resident_id, kind)
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_id TEXT REFERENCES staff(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_created_at ON audit_log(created_at DESC);
CREATE INDEX IF NOT EXISTS audit_staff_action_created
ON audit_log(staff_id, action, created_at DESC);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    address_hash TEXT NOT NULL,
    succeeded INTEGER NOT NULL,
    attempted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS login_attempt_lookup
ON login_attempts(username, address_hash, attempted_at DESC);
CREATE INDEX IF NOT EXISTS platform_session_expiry ON platform_sessions(expires_at);
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
"""


POSTGRES_SCHEMA = (
    SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    .replace(" COLLATE NOCASE", "")
    .replace(
        "floor_type TEXT NOT NULL DEFAULT 'standard' CHECK "
        "(floor_type IN ('basement', 'ground', 'standard', 'penthouse')),\n"
        "    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),\n"
        "    created_at TEXT NOT NULL\n);",
        "floor_type TEXT NOT NULL DEFAULT 'standard' CHECK "
        "(floor_type IN ('basement', 'ground', 'standard', 'penthouse')),\n"
        "    active BOOLEAN NOT NULL DEFAULT TRUE,\n"
        "    created_at TEXT NOT NULL\n);",
    )
)


def prepare_postgres_statement(statement: str) -> str:
    statement = statement.strip()
    if statement.upper().startswith("INSERT OR IGNORE INTO"):
        statement = re.sub(r"^INSERT OR IGNORE INTO", "INSERT INTO", statement, flags=re.IGNORECASE)
        statement = statement.rstrip(";") + " ON CONFLICT DO NOTHING"
    return statement.replace(" COLLATE NOCASE", "").replace("?", "%s")


class PostgresRow(dict[str, Any]):
    def __init__(self, columns: list[str], values: tuple[Any, ...]):
        super().__init__(zip(columns, values))
        self._values = values

    def __getitem__(self, key: str | int) -> Any:
        return self._values[key] if isinstance(key, int) else super().__getitem__(key)


class PostgresCursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor
        self._columns = [column.name for column in cursor.description] if cursor.description else []

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def fetchone(self) -> PostgresRow | None:
        row = self._cursor.fetchone()
        return PostgresRow(self._columns, row) if row is not None else None

    def fetchall(self) -> list[PostgresRow]:
        return [PostgresRow(self._columns, row) for row in self._cursor.fetchall()]


class PostgresConnection:
    def __init__(self, database_url: str):
        import psycopg

        if database_url.startswith("postgres://"):
            database_url = "postgresql://" + database_url.removeprefix("postgres://")
        self._connection = psycopg.connect(database_url, autocommit=True)

    def execute(self, statement: str, parameters: Any = ()) -> PostgresCursor:
        import psycopg

        statement = prepare_postgres_statement(statement)
        try:
            return PostgresCursor(self._connection.execute(statement, tuple(parameters)))
        except psycopg.IntegrityError as error:
            raise sqlite3.IntegrityError(str(error)) from error

    def executescript(self, script: str) -> None:
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self) -> None:
        self._connection.execute("COMMIT")

    def rollback(self) -> None:
        self._connection.execute("ROLLBACK")

    def close(self) -> None:
        self._connection.close()


def connect() -> sqlite3.Connection | PostgresConnection:
    if config.DATABASE_URL:
        return PostgresConnection(config.DATABASE_URL)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(config.DATABASE_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 15000")
    try:
        os.chmod(config.DATA_DIR, 0o700)
        if config.DATABASE_PATH.exists():
            os.chmod(config.DATABASE_PATH, 0o600)
    except OSError:
        pass
    return connection


@contextmanager
def read_connection() -> Iterator[sqlite3.Connection | PostgresConnection]:
    with closing(connect()) as connection:
        yield connection


@contextmanager
def transaction() -> Iterator[sqlite3.Connection | PostgresConnection]:
    connection = connect()
    try:
        connection.execute("BEGIN" if config.DATABASE_URL else "BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _backfill_staff_email_hashes(connection: Any) -> None:
    email_rows = connection.execute(
        "SELECT id, email_ciphertext FROM staff WHERE email_ciphertext IS NOT NULL AND email_hash IS NULL"
    ).fetchall()
    hashed_emails = [
        (
            row["id"],
            hash_address(f"owner-email:{decrypt_text(row['email_ciphertext']).strip().casefold()}"),
        )
        for row in email_rows
    ]
    counts = Counter(email_hash for _, email_hash in hashed_emails)
    for staff_id, email_hash in hashed_emails:
        if counts[email_hash] == 1:
            connection.execute(
                "UPDATE staff SET email_hash = ? WHERE id = ?",
                (email_hash, staff_id),
            )


def _ensure_postgres_staff_auth_columns(connection: Any) -> None:
    for column, definition in (
        ("owner_id", "TEXT REFERENCES staff(id)"),
        ("client_name_ciphertext", "TEXT"),
        ("email_ciphertext", "TEXT"),
        ("email_hash", "TEXT"),
        ("email_verified_at", "TEXT"),
        ("referral_code", "TEXT"),
        ("owner_referral_code", "TEXT"),
        ("referred_by_owner_id", "TEXT REFERENCES staff(id)"),
        ("password_reset_required", "INTEGER NOT NULL DEFAULT 0 CHECK (password_reset_required IN (0, 1))"),
        ("marketing_referral_code_id", "TEXT REFERENCES marketing_referral_codes(id)"),
        ("subscription_required", "INTEGER NOT NULL DEFAULT 0 CHECK (subscription_required IN (0, 1))"),
        ("trial_started_at", "TEXT"),
    ):
        connection.execute(f"ALTER TABLE staff ADD COLUMN IF NOT EXISTS {column} {definition}")


def new_owner_referral_code(connection: Any) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(25):
        code = f"HAVEN-{''.join(secrets.choice(alphabet) for _ in range(10))}"
        if not connection.execute(
            "SELECT 1 FROM staff WHERE owner_referral_code = ?",
            (code,),
        ).fetchone():
            return code
    raise RuntimeError("Could not generate a unique owner referral code.")


def get_or_create_owner_referral_code(connection: Any, owner_id: str) -> str:
    owner = connection.execute(
        "SELECT owner_referral_code FROM staff WHERE id = ? AND role = 'admin'",
        (owner_id,),
    ).fetchone()
    if not owner:
        raise LookupError("Owner account not found while assigning its referral code.")
    if owner["owner_referral_code"]:
        return owner["owner_referral_code"]
    code = new_owner_referral_code(connection)
    connection.execute(
        "UPDATE staff SET owner_referral_code = ? WHERE id = ? AND owner_referral_code IS NULL",
        (code, owner_id),
    )
    saved = connection.execute(
        "SELECT owner_referral_code FROM staff WHERE id = ?",
        (owner_id,),
    ).fetchone()
    return saved["owner_referral_code"]


def _migrate_accounting_history(connection) -> None:
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    history_start = date(today.year - 1, 1, 1)
    residents = connection.execute(
        "SELECT resident.id, resident.owner_id, resident.name_ciphertext, resident.mobile_ciphertext, "
        "resident.room_id, resident.bed_number, resident.joining_date, resident.payment_due_date, "
        "resident.amount_due_paise, resident.checked_out_at, room.room_number, floor.floor_number, "
        "hostel.id AS hostel_id FROM residents resident "
        "JOIN rooms room ON room.id = resident.room_id "
        "JOIN floors floor ON floor.id = room.floor_id "
        "JOIN hostels hostel ON hostel.id = floor.hostel_id"
    ).fetchall()
    residents_by_id = {row["id"]: row for row in residents}
    for resident in residents:
        if resident["checked_out_at"] is None:
            due_date = date.fromisoformat(resident["payment_due_date"])
            next_due = next_future_due_date(due_date, today)
            connection.execute(
                "UPDATE residents SET next_rent_charge_date = ? WHERE id = ?",
                (next_due.isoformat(), resident["id"]),
            )

    audit_rows = connection.execute(
        "SELECT id, staff_id, action, entity_id, details_json, created_at FROM audit_log "
        "WHERE action IN ('resident.checkin', 'payment.mark_paid', 'payment.balance_updated') "
        "AND created_at >= ? ORDER BY created_at, id",
        (datetime.combine(history_start, datetime.min.time(), timezone.utc).isoformat(),),
    ).fetchall()
    deltas_by_resident: dict[str, int] = {}
    for audit in audit_rows:
        resident = residents_by_id.get(audit["entity_id"])
        if not resident:
            continue
        details = json.loads(audit["details_json"])
        action = audit["action"]
        if action == "resident.checkin":
            amount = int(details.get("amount_due_paise", 0) or 0)
            entry_type = "charge"
            delta = amount
        elif action == "payment.mark_paid":
            amount = int(details.get("amount_paid_paise", 0) or 0)
            entry_type = "payment"
            delta = -amount
        else:
            previous = int(details.get("previous_amount_due_paise", 0) or 0)
            current = int(details.get("amount_due_paise", 0) or 0)
            delta = current - previous
            amount = abs(delta)
            entry_type = "adjustment"
        if amount <= 0:
            continue
        created_at = datetime.fromisoformat(audit["created_at"].replace("Z", "+00:00"))
        effective_date = created_at.astimezone(ZoneInfo("Asia/Kolkata")).date()
        if effective_date < history_start:
            continue
        description = {
            "charge": "Legacy check-in balance",
            "payment": "Legacy recorded payment",
            "adjustment": "Legacy balance update",
        }[entry_type]
        connection.execute(
            "INSERT OR IGNORE INTO resident_account_entries "
            "(id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
            "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
            "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
            "description, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid4()),
                f"legacy-audit:{audit['id']}",
                resident["id"],
                resident["id"],
                resident["hostel_id"],
                entry_type,
                amount,
                delta,
                effective_date.isoformat(),
                effective_date.strftime("%Y-%m"),
                resident["name_ciphertext"],
                resident["mobile_ciphertext"],
                resident["floor_number"],
                resident["room_number"],
                resident["bed_number"],
                resident["payment_due_date"],
                description,
                audit["staff_id"],
                audit["created_at"],
            ),
        )
        deltas_by_resident[resident["id"]] = deltas_by_resident.get(resident["id"], 0) + delta

    for resident in residents:
        joined_date = date.fromisoformat(resident["joining_date"])
        baseline_date = max(history_start, joined_date)
        opening_balance = int(resident["amount_due_paise"]) - deltas_by_resident.get(resident["id"], 0)
        if opening_balance == 0:
            continue
        connection.execute(
            "INSERT OR IGNORE INTO resident_account_entries "
            "(id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
            "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
            "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
            "description, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'opening_balance', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid4()),
                f"opening-balance:{resident['id']}:{baseline_date.isoformat()}",
                resident["id"],
                resident["id"],
                resident["hostel_id"],
                abs(opening_balance),
                opening_balance,
                baseline_date.isoformat(),
                baseline_date.strftime("%Y-%m"),
                resident["name_ciphertext"],
                resident["mobile_ciphertext"],
                resident["floor_number"],
                resident["room_number"],
                resident["bed_number"],
                resident["payment_due_date"],
                "Balance at report-history start",
                None,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def initialize_database() -> None:
    if config.DATABASE_URL:
        with read_connection() as connection:
            connection.executescript(POSTGRES_SCHEMA)
        with transaction() as connection:
            now = datetime.now(timezone.utc).isoformat()
            connection.execute("ALTER TABLE platform_accounts ADD COLUMN IF NOT EXISTS recovery_email TEXT")
            _ensure_postgres_staff_auth_columns(connection)
            connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS owner_id TEXT REFERENCES staff(id)")
            connection.execute(
                "ALTER TABLE hostels ADD COLUMN IF NOT EXISTS public_listing INTEGER NOT NULL DEFAULT 0 "
                "CHECK (public_listing IN (0, 1))"
            )
            connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS latitude REAL")
            connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS longitude REAL")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS public_hostel_listing ON hostels(public_listing, active, name)"
            )
            connection.execute(
                "UPDATE staff SET owner_id = (SELECT id FROM staff WHERE role = 'admin' ORDER BY created_at LIMIT 1) "
                "WHERE owner_id IS NULL"
            )
            connection.execute(
                "UPDATE hostels SET owner_id = COALESCE((SELECT owner_id FROM staff WHERE staff.id = hostels.created_by), "
                "(SELECT id FROM staff WHERE role = 'admin' ORDER BY created_at LIMIT 1)) WHERE owner_id IS NULL"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS staff_owner_id ON staff(owner_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS hostels_owner_id ON hostels(owner_id)")
            connection.execute(
                "ALTER TABLE rooms ADD COLUMN IF NOT EXISTS monthly_rent_paise INTEGER NOT NULL DEFAULT 0"
            )
            connection.execute(
                "ALTER TABLE hostels ADD COLUMN IF NOT EXISTS ac_type TEXT NOT NULL DEFAULT 'mixed'"
            )
            connection.execute(
                "ALTER TABLE floors ADD COLUMN IF NOT EXISTS floor_type TEXT NOT NULL DEFAULT 'standard'"
            )
            connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS address_ciphertext TEXT")
            connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS location_ciphertext TEXT")
            connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS owner_mobile_ciphertext TEXT")
            connection.execute("ALTER TABLE floors ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE")
            connection.execute("ALTER TABLE floors DROP CONSTRAINT IF EXISTS floors_hostel_id_floor_number_key")
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS active_floor_number "
                "ON floors(hostel_id, floor_number) "
                "WHERE CAST(active AS TEXT) IN ('1', 'true')"
            )
            migration_eleven = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 11"
            ).fetchone()
            if not migration_eleven:
                connection.execute(
                    "ALTER TABLE rooms ADD COLUMN IF NOT EXISTS ac_type TEXT NOT NULL DEFAULT 'non_ac' "
                    "CHECK (ac_type IN ('ac', 'non_ac'))"
                )
                connection.execute(
                    "UPDATE rooms SET ac_type = 'ac' FROM floors floor JOIN hostels hostel "
                    "ON hostel.id = floor.hostel_id WHERE rooms.floor_id = floor.id AND hostel.ac_type = 'ac'"
                )
                connection.execute(
                    "ALTER TABLE room_type_charges ADD COLUMN IF NOT EXISTS ac_type TEXT NOT NULL DEFAULT 'non_ac' "
                    "CHECK (ac_type IN ('ac', 'non_ac'))"
                )
                connection.execute(
                    "UPDATE room_type_charges SET ac_type = 'ac' FROM hostels hostel "
                    "WHERE hostel.id = room_type_charges.hostel_id AND hostel.ac_type = 'ac'"
                )
                connection.execute("ALTER TABLE room_type_charges DROP CONSTRAINT IF EXISTS room_type_charges_pkey")
                connection.execute(
                    "ALTER TABLE room_type_charges DROP CONSTRAINT IF EXISTS room_type_charges_share_count_check"
                )
                connection.execute(
                    "ALTER TABLE room_type_charges ADD CONSTRAINT room_type_charges_share_count_check "
                    "CHECK (share_count BETWEEN 1 AND 20)"
                )
                connection.execute(
                    "ALTER TABLE room_type_charges ADD CONSTRAINT room_type_charges_pkey "
                    "PRIMARY KEY (hostel_id, share_count, ac_type)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (11, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            for version in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11):
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?) ON CONFLICT DO NOTHING",
                    (version, now),
                )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (12, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            connection.execute(
                "ALTER TABLE residents ADD COLUMN IF NOT EXISTS whatsapp_opt_in INTEGER NOT NULL DEFAULT 0 "
                "CHECK (whatsapp_opt_in IN (0, 1))"
            )
            connection.execute(
                "ALTER TABLE registration_applications ADD COLUMN IF NOT EXISTS whatsapp_opt_in INTEGER NOT NULL DEFAULT 0 "
                "CHECK (whatsapp_opt_in IN (0, 1))"
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (13, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            connection.execute(
                "ALTER TABLE registration_applications ADD COLUMN IF NOT EXISTS terms_accepted_at TEXT"
            )
            connection.execute(
                "ALTER TABLE registration_applications ADD COLUMN IF NOT EXISTS terms_version TEXT"
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (14, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            for table in ("residents", "registration_applications"):
                for column in (
                    "emergency_contact_ciphertext",
                    "purpose_of_stay_ciphertext",
                    "office_address_ciphertext",
                ):
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} TEXT")
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (15, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            connection.execute(
                "ALTER TABLE residents ADD COLUMN IF NOT EXISTS retention_purging_at TEXT"
            )
            connection.execute(
                "ALTER TABLE registration_applications ADD COLUMN IF NOT EXISTS retention_purging_at TEXT"
            )
            connection.execute(
                "ALTER TABLE residents ADD COLUMN IF NOT EXISTS emergency_contact_relationship_ciphertext TEXT"
            )
            connection.execute(
                "ALTER TABLE registration_applications ADD COLUMN IF NOT EXISTS "
                "emergency_contact_relationship_ciphertext TEXT"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS resident_retention_checkout "
                "ON residents(checked_out_at, retention_purging_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS registration_pending_retention "
                "ON registration_applications(status, submitted_at, retention_purging_at)"
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (16, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            connection.execute(
                "ALTER TABLE residents ADD COLUMN IF NOT EXISTS aadhaar_last4_only "
                "INTEGER NOT NULL DEFAULT 0 CHECK (aadhaar_last4_only IN (0, 1))"
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (17, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            migration_eighteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 18"
            ).fetchone()
            if not migration_eighteen:
                connection.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS source_ip_hash TEXT")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS active_booking_source_ip_reservation "
                    "ON bookings(source_ip_hash, reservation_expires_at) "
                    "WHERE status = 'visit_booked' AND cancelled_at IS NULL AND source_ip_hash IS NOT NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (18, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_nineteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 19"
            ).fetchone()
            if not migration_nineteen:
                connection.execute(
                    "ALTER TABLE residents ADD COLUMN IF NOT EXISTS owner_id TEXT REFERENCES staff(id)"
                )
                connection.execute(
                    "UPDATE residents SET owner_id = ("
                    "SELECT hostel.owner_id FROM rooms room "
                    "JOIN floors floor ON floor.id = room.floor_id "
                    "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                    "WHERE room.id = residents.room_id) WHERE owner_id IS NULL"
                )
                missing_resident_owners = connection.execute(
                    "SELECT COUNT(*) FROM residents WHERE owner_id IS NULL"
                ).fetchone()[0]
                if missing_resident_owners:
                    raise RuntimeError("Cannot assign tenant owners to all existing residents.")
                connection.execute("ALTER TABLE residents ALTER COLUMN owner_id SET NOT NULL")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS active_resident_owner_joining_order "
                    "ON residents(owner_id, joining_date DESC, created_at DESC, id DESC) "
                    "WHERE checked_out_at IS NULL"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS active_resident_owner_room "
                    "ON residents(owner_id, room_id, bed_number) WHERE checked_out_at IS NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (19, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 20"
            ).fetchone()
            if not migration_twenty:
                connection.execute(
                    "ALTER TABLE room_type_charges ADD COLUMN IF NOT EXISTS floor_type TEXT NOT NULL "
                    "DEFAULT 'standard' CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse'))"
                )
                connection.execute("ALTER TABLE room_type_charges DROP CONSTRAINT IF EXISTS room_type_charges_pkey")
                connection.execute(
                    "INSERT INTO room_type_charges "
                    "(hostel_id, floor_type, share_count, ac_type, monthly_rent_paise, updated_at) "
                    "SELECT charge.hostel_id, floor_types.floor_type, charge.share_count, charge.ac_type, "
                    "charge.monthly_rent_paise, charge.updated_at FROM room_type_charges charge "
                    "CROSS JOIN (VALUES ('basement'), ('ground'), ('penthouse')) AS floor_types(floor_type) "
                    "WHERE charge.floor_type = 'standard'"
                )
                connection.execute(
                    "ALTER TABLE room_type_charges ADD CONSTRAINT room_type_charges_pkey "
                    "PRIMARY KEY (hostel_id, floor_type, share_count, ac_type)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (20, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_one = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 21"
            ).fetchone()
            if not migration_twenty_one:
                connection.execute(
                    "ALTER TABLE resident_roster_imports "
                    "DROP CONSTRAINT IF EXISTS resident_roster_imports_hostel_id_key"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (21, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_two = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 22"
            ).fetchone()
            if not migration_twenty_two:
                connection.execute(
                    "ALTER TABLE residents ADD COLUMN IF NOT EXISTS next_rent_charge_date TEXT"
                )
                _migrate_accounting_history(connection)
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (22, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_three = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 23"
            ).fetchone()
            if not migration_twenty_three:
                connection.execute(
                    "ALTER TABLE floors DROP CONSTRAINT IF EXISTS floors_hostel_id_floor_number_key"
                )
                connection.execute(
                    "ALTER TABLE rooms DROP CONSTRAINT IF EXISTS rooms_floor_id_room_number_key"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS active_floor_number "
                    "ON floors(hostel_id, floor_number) "
                    "WHERE CAST(active AS TEXT) IN ('1', 'true')"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS active_room_number "
                    "ON rooms(floor_id, room_number) WHERE active = 1"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (23, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_four = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 24"
            ).fetchone()
            if not migration_twenty_four:
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS client_name_ciphertext TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (24, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_five = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 25"
            ).fetchone()
            if not migration_twenty_five:
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS email_ciphertext TEXT")
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS email_verified_at TEXT")
                connection.execute(
                    "ALTER TABLE staff ADD COLUMN IF NOT EXISTS password_reset_required "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (25, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_six = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 26"
            ).fetchone()
            if not migration_twenty_six:
                connection.execute(
                    "ALTER TABLE residents ADD COLUMN IF NOT EXISTS monthly_rent_paise INTEGER "
                    "CHECK (monthly_rent_paise IS NULL OR monthly_rent_paise >= 0)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (26, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_seven = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 27"
            ).fetchone()
            if not migration_twenty_seven:
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS email_hash TEXT")
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS referral_code TEXT")
                _backfill_staff_email_hashes(connection)
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS staff_email_hash "
                    "ON staff(email_hash) WHERE email_hash IS NOT NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (27, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_eight = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 28"
            ).fetchone()
            if not migration_twenty_eight:
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS owner_referral_code TEXT")
                connection.execute(
                    "ALTER TABLE staff ADD COLUMN IF NOT EXISTS referred_by_owner_id TEXT REFERENCES staff(id)"
                )
                owners = connection.execute(
                    "SELECT id FROM staff WHERE role = 'admin' AND owner_referral_code IS NULL"
                ).fetchall()
                for owner in owners:
                    connection.execute(
                        "UPDATE staff SET owner_referral_code = ? WHERE id = ?",
                        (new_owner_referral_code(connection), owner["id"]),
                    )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS staff_owner_referral_code "
                    "ON staff(owner_referral_code) WHERE owner_referral_code IS NOT NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (28, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_twenty_nine = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 29"
            ).fetchone()
            if not migration_twenty_nine:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS marketing_referral_codes ("
                    "id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, influencer_name TEXT NOT NULL, "
                    "active BOOLEAN NOT NULL DEFAULT TRUE CHECK (active IN (TRUE, FALSE)), "
                    "created_by TEXT NOT NULL REFERENCES platform_accounts(id), "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS marketing_referral_code_unique "
                    "ON marketing_referral_codes(code)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS marketing_referral_code_active "
                    "ON marketing_referral_codes(active, created_at DESC)"
                )
                connection.execute(
                    "ALTER TABLE staff ADD COLUMN IF NOT EXISTS marketing_referral_code_id TEXT "
                    "REFERENCES marketing_referral_codes(id)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (29, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_thirty = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 30"
            ).fetchone()
            if not migration_thirty:
                connection.execute(
                    "ALTER TABLE residents ADD COLUMN IF NOT EXISTS planned_checkout_date TEXT"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (30, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            migration_thirty_one = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 31"
            ).fetchone()
            if not migration_thirty_one:
                connection.execute(
                    "ALTER TABLE staff ADD COLUMN IF NOT EXISTS subscription_required "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (subscription_required IN (0, 1))"
                )
                connection.execute("ALTER TABLE staff ADD COLUMN IF NOT EXISTS trial_started_at TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (31, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (32, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (33, ?) ON CONFLICT DO NOTHING",
                (now,),
            )
            migration_thirty_four = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 34"
            ).fetchone()
            if not migration_thirty_four:
                connection.execute("ALTER TABLE residents ADD COLUMN IF NOT EXISTS resident_email_ciphertext TEXT")
                connection.execute("ALTER TABLE residents ADD COLUMN IF NOT EXISTS resident_email_hash TEXT")
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS active_resident_email_hash "
                    "ON residents(resident_email_hash) "
                    "WHERE checked_out_at IS NULL AND resident_email_hash IS NOT NULL"
                )
                connection.execute("DELETE FROM resident_login_rate_limits WHERE scope = 'phone'")
                connection.execute(
                    "ALTER TABLE resident_login_rate_limits "
                    "DROP CONSTRAINT IF EXISTS resident_login_rate_limits_scope_check"
                )
                connection.execute(
                    "ALTER TABLE resident_login_rate_limits "
                    "ADD CONSTRAINT resident_login_rate_limits_scope_check CHECK (scope IN ('ip', 'email'))"
                )
                connection.execute(
                    "UPDATE resident_login_challenges SET consumed_at = ? WHERE consumed_at IS NULL",
                    (now,),
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (34, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 35"
            ).fetchone():
                connection.execute("ALTER TABLE hostels ADD COLUMN IF NOT EXISTS terms_text TEXT")
                connection.execute(
                    "ALTER TABLE hostels ADD COLUMN IF NOT EXISTS terms_version INTEGER NOT NULL DEFAULT 1"
                )
                connection.execute(
                    "ALTER TABLE registration_applications ADD COLUMN IF NOT EXISTS terms_accepted_text TEXT"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (35, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 36"
            ).fetchone():
                connection.execute(
                    "ALTER TABLE residents ADD COLUMN IF NOT EXISTS advance_amount_paise "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (advance_amount_paise >= 0)"
                )
                connection.execute(
                    "ALTER TABLE residents ADD COLUMN IF NOT EXISTS refundable_amount_paise "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (refundable_amount_paise >= 0)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (36, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 37"
            ).fetchone():
                for table in ("residents", "registration_applications"):
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS contact_email_ciphertext TEXT"
                    )
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS family_member_name_ciphertext TEXT"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (37, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 38"
            ).fetchone():
                connection.execute(
                    "ALTER TABLE resident_account_entries "
                    "DROP CONSTRAINT IF EXISTS resident_account_entries_entry_type_check"
                )
                connection.execute(
                    "ALTER TABLE resident_account_entries ADD CONSTRAINT "
                    "resident_account_entries_entry_type_check "
                    "CHECK (entry_type IN ('charge', 'payment', 'refund', 'adjustment', 'opening_balance'))"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (38, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 39"
            ).fetchone():
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS hostel_photos ("
                    "id TEXT PRIMARY KEY, hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                    "encrypted_path TEXT NOT NULL UNIQUE, "
                    "media_type TEXT NOT NULL CHECK (media_type IN ('image/jpeg', 'image/png', 'image/webp')), "
                    "size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760), "
                    "created_at TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS hostel_photos_order "
                    "ON hostel_photos(hostel_id, created_at, id)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (39, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 40"
            ).fetchone():
                connection.execute("ALTER TABLE residents ADD COLUMN IF NOT EXISTS password_hash TEXT")
                connection.execute(
                    "ALTER TABLE resident_login_sessions ADD COLUMN IF NOT EXISTS "
                    "authentication_method TEXT NOT NULL DEFAULT 'email_code' "
                    "CHECK (authentication_method IN ('email_code', 'password'))"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (40, ?) ON CONFLICT DO NOTHING",
                    (now,),
                )
        return
    with read_connection() as connection:
        existing_tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        legacy_resident_schema = None
        if "residents" in existing_tables:
            legacy_row = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'residents'"
            ).fetchone()
            legacy_resident_schema = legacy_row[0] if legacy_row else None
        connection.executescript(SCHEMA)
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            already_migrated = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 1"
            ).fetchone()
            if not already_migrated and "residents" in existing_tables:
                now = datetime.now(timezone.utc).isoformat()
                admin = connection.execute(
                    "SELECT id FROM staff WHERE role = 'admin' ORDER BY created_at LIMIT 1"
                ).fetchone()
                if not admin:
                    raise RuntimeError("Cannot migrate legacy rooms without an admin account.")
                if not connection.execute("SELECT 1 FROM hostels LIMIT 1").fetchone():
                    connection.execute(
                        "INSERT INTO hostels (id, name, created_by, created_at) VALUES (?, ?, ?, ?)",
                        ("legacy-hostel", "Hostel 1", admin[0], now),
                    )
                    connection.execute(
                        "INSERT INTO floors (id, hostel_id, floor_number, created_at) VALUES (?, ?, ?, ?)",
                        ("legacy-floor-1", "legacy-hostel", 1, now),
                    )
                    legacy_rooms = {str(number) for number in range(101, 109)}
                    legacy_rooms.update(
                        row[0] for row in connection.execute("SELECT DISTINCT room_id FROM residents").fetchall()
                    )
                    for room_number in sorted(legacy_rooms):
                        connection.execute(
                            "INSERT OR IGNORE INTO rooms (id, floor_id, room_number, share_count, created_at) "
                            "VALUES (?, ?, ?, 4, ?)",
                            (room_number, "legacy-floor-1", room_number, now),
                        )

                if legacy_resident_schema and "BETWEEN 1 AND 4" in legacy_resident_schema:
                    connection.execute("DROP INDEX IF EXISTS active_bed_assignment")
                    connection.execute(
                        "CREATE TABLE residents_migrated ("
                        "id TEXT PRIMARY KEY, name_ciphertext TEXT NOT NULL, mobile_ciphertext TEXT NOT NULL, "
                        "aadhaar_ciphertext TEXT, room_id TEXT NOT NULL REFERENCES rooms(id), "
                        "bed_number INTEGER NOT NULL CHECK (bed_number BETWEEN 1 AND 20), "
                        "joining_date TEXT NOT NULL, payment_due_date TEXT NOT NULL, "
                        "payment_status TEXT NOT NULL CHECK (payment_status IN ('paid', 'unpaid')), "
                        "amount_due_paise INTEGER NOT NULL DEFAULT 0 CHECK (amount_due_paise >= 0), "
                        "created_by TEXT NOT NULL REFERENCES staff(id), created_at TEXT NOT NULL, checked_out_at TEXT)"
                    )
                    connection.execute(
                        "INSERT INTO residents_migrated (id, name_ciphertext, mobile_ciphertext, aadhaar_ciphertext, "
                        "room_id, bed_number, joining_date, payment_due_date, payment_status, amount_due_paise, "
                        "created_by, created_at, checked_out_at) "
                        "SELECT id, name_ciphertext, mobile_ciphertext, aadhaar_ciphertext, room_id, bed_number, "
                        "joining_date, payment_due_date, payment_status, amount_due_paise, created_by, created_at, "
                        "checked_out_at FROM residents"
                    )
                    connection.execute("DROP TABLE residents")
                    connection.execute("ALTER TABLE residents_migrated RENAME TO residents")
                    connection.execute(
                        "CREATE UNIQUE INDEX active_bed_assignment ON residents(room_id, bed_number) "
                        "WHERE checked_out_at IS NULL"
                    )

            if not already_migrated:
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            room_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(rooms)").fetchall()
            }
            migration_two = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 2"
            ).fetchone()
            if not migration_two:
                if "active" not in room_columns:
                    connection.execute(
                        "ALTER TABLE rooms ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (2, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            hostel_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()
            }
            migration_three = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 3"
            ).fetchone()
            if not migration_three:
                if "active" not in hostel_columns:
                    connection.execute(
                        "ALTER TABLE hostels ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (3, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_four = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 4"
            ).fetchone()
            if not migration_four:
                staff_columns = {row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()}
                hostel_columns = {row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()}
                if "owner_id" not in staff_columns:
                    connection.execute("ALTER TABLE staff ADD COLUMN owner_id TEXT REFERENCES staff(id)")
                if "owner_id" not in hostel_columns:
                    connection.execute("ALTER TABLE hostels ADD COLUMN owner_id TEXT REFERENCES staff(id)")
                default_owner = connection.execute(
                    "SELECT id FROM staff WHERE role = 'admin' ORDER BY created_at LIMIT 1"
                ).fetchone()
                if default_owner:
                    connection.execute("UPDATE staff SET owner_id = ? WHERE owner_id IS NULL", (default_owner[0],))
                    connection.execute(
                        "UPDATE hostels SET owner_id = ? WHERE owner_id IS NULL", (default_owner[0],)
                    )
                connection.execute("CREATE INDEX IF NOT EXISTS staff_owner_id ON staff(owner_id)")
                connection.execute("CREATE INDEX IF NOT EXISTS hostels_owner_id ON hostels(owner_id)")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (4, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_five = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 5"
            ).fetchone()
            if not migration_five:
                if "monthly_rent_paise" not in room_columns:
                    connection.execute(
                        "ALTER TABLE rooms ADD COLUMN monthly_rent_paise INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (monthly_rent_paise >= 0)"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (5, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_six = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 6"
            ).fetchone()
            if not migration_six:
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (6, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_seven = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 7"
            ).fetchone()
            if not migration_seven:
                platform_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(platform_accounts)").fetchall()
                }
                if "recovery_email" not in platform_columns:
                    connection.execute("ALTER TABLE platform_accounts ADD COLUMN recovery_email TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (7, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_eight = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 8"
            ).fetchone()
            if not migration_eight:
                hostel_columns = {row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()}
                floor_columns = {row[1] for row in connection.execute("PRAGMA table_info(floors)").fetchall()}
                if "ac_type" not in hostel_columns:
                    connection.execute(
                        "ALTER TABLE hostels ADD COLUMN ac_type TEXT NOT NULL DEFAULT 'mixed' "
                        "CHECK (ac_type IN ('ac', 'mixed'))"
                    )
                if "floor_type" not in floor_columns:
                    connection.execute(
                        "ALTER TABLE floors ADD COLUMN floor_type TEXT NOT NULL DEFAULT 'standard' "
                        "CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse'))"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (8, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_nine = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 9"
            ).fetchone()
            if not migration_nine:
                hostel_columns = {row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()}
                for column in ("address_ciphertext", "location_ciphertext", "owner_mobile_ciphertext"):
                    if column not in hostel_columns:
                        connection.execute(f"ALTER TABLE hostels ADD COLUMN {column} TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (9, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_ten = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 10"
            ).fetchone()
            if not migration_ten:
                floor_columns = {row[1] for row in connection.execute("PRAGMA table_info(floors)").fetchall()}
                if "active" not in floor_columns:
                    connection.execute(
                        "CREATE TABLE floors_new ("
                        "id TEXT PRIMARY KEY, hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                        "floor_number INTEGER NOT NULL CHECK (floor_number BETWEEN 1 AND 99), "
                        "floor_type TEXT NOT NULL DEFAULT 'standard' "
                        "CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse')), "
                        "active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)), created_at TEXT NOT NULL)"
                    )
                    connection.execute(
                        "INSERT INTO floors_new (id, hostel_id, floor_number, floor_type, active, created_at) "
                        "SELECT id, hostel_id, floor_number, floor_type, 1, created_at FROM floors"
                    )
                    connection.execute("DROP TABLE floors")
                    connection.execute("ALTER TABLE floors_new RENAME TO floors")
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS active_floor_number ON floors(hostel_id, floor_number) "
                    "WHERE CAST(active AS TEXT) IN ('1', 'true')"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (10, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_eleven = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 11"
            ).fetchone()
            if not migration_eleven:
                room_columns = {row[1] for row in connection.execute("PRAGMA table_info(rooms)").fetchall()}
                if "ac_type" not in room_columns:
                    connection.execute(
                        "ALTER TABLE rooms ADD COLUMN ac_type TEXT NOT NULL DEFAULT 'non_ac' "
                        "CHECK (ac_type IN ('ac', 'non_ac'))"
                    )
                connection.execute(
                    "UPDATE rooms SET ac_type = 'ac' WHERE floor_id IN ("
                    "SELECT floor.id FROM floors floor JOIN hostels hostel ON hostel.id = floor.hostel_id "
                    "WHERE hostel.ac_type = 'ac')"
                )
                charge_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(room_type_charges)").fetchall()
                }
                if "ac_type" not in charge_columns:
                    connection.execute("DROP TABLE IF EXISTS room_type_charges_new")
                    connection.execute(
                        "CREATE TABLE room_type_charges_new ("
                        "hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                        "share_count INTEGER NOT NULL CHECK (share_count BETWEEN 1 AND 20), "
                        "ac_type TEXT NOT NULL DEFAULT 'non_ac' CHECK (ac_type IN ('ac', 'non_ac')), "
                        "monthly_rent_paise INTEGER NOT NULL CHECK (monthly_rent_paise >= 0), "
                        "updated_at TEXT NOT NULL, PRIMARY KEY (hostel_id, share_count, ac_type))"
                    )
                    connection.execute(
                        "INSERT INTO room_type_charges_new "
                        "(hostel_id, share_count, ac_type, monthly_rent_paise, updated_at) "
                        "SELECT charge.hostel_id, charge.share_count, "
                        "CASE WHEN hostel.ac_type = 'ac' THEN 'ac' ELSE 'non_ac' END, "
                        "charge.monthly_rent_paise, charge.updated_at "
                        "FROM room_type_charges charge JOIN hostels hostel ON hostel.id = charge.hostel_id"
                    )
                    connection.execute("DROP TABLE room_type_charges")
                    connection.execute("ALTER TABLE room_type_charges_new RENAME TO room_type_charges")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (11, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twelve = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 12"
            ).fetchone()
            if not migration_twelve:
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (12, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_thirteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 13"
            ).fetchone()
            if not migration_thirteen:
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                application_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(registration_applications)").fetchall()
                }
                if "whatsapp_opt_in" not in resident_columns:
                    connection.execute(
                        "ALTER TABLE residents ADD COLUMN whatsapp_opt_in INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (whatsapp_opt_in IN (0, 1))"
                    )
                if "whatsapp_opt_in" not in application_columns:
                    connection.execute(
                        "ALTER TABLE registration_applications ADD COLUMN whatsapp_opt_in INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (whatsapp_opt_in IN (0, 1))"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (13, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_fourteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 14"
            ).fetchone()
            if not migration_fourteen:
                application_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(registration_applications)").fetchall()
                }
                if "terms_accepted_at" not in application_columns:
                    connection.execute("ALTER TABLE registration_applications ADD COLUMN terms_accepted_at TEXT")
                if "terms_version" not in application_columns:
                    connection.execute("ALTER TABLE registration_applications ADD COLUMN terms_version TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (14, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_fifteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 15"
            ).fetchone()
            if not migration_fifteen:
                for table in ("residents", "registration_applications"):
                    columns = {
                        row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                    }
                    for column in (
                        "emergency_contact_ciphertext",
                        "purpose_of_stay_ciphertext",
                        "office_address_ciphertext",
                    ):
                        if column not in columns:
                            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (15, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_sixteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 16"
            ).fetchone()
            if not migration_sixteen:
                for table in ("residents", "registration_applications"):
                    columns = {
                        row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                    }
                    for column in (
                        "emergency_contact_relationship_ciphertext",
                        "retention_purging_at",
                    ):
                        if column not in columns:
                            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS resident_retention_checkout "
                    "ON residents(checked_out_at, retention_purging_at)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS registration_pending_retention "
                    "ON registration_applications(status, submitted_at, retention_purging_at)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (16, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_seventeen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 17"
            ).fetchone()
            if not migration_seventeen:
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                if "aadhaar_last4_only" not in resident_columns:
                    connection.execute(
                        "ALTER TABLE residents ADD COLUMN aadhaar_last4_only INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (aadhaar_last4_only IN (0, 1))"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (17, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_eighteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 18"
            ).fetchone()
            if not migration_eighteen:
                booking_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(bookings)").fetchall()
                }
                if "source_ip_hash" not in booking_columns:
                    connection.execute("ALTER TABLE bookings ADD COLUMN source_ip_hash TEXT")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS active_booking_source_ip_reservation "
                    "ON bookings(source_ip_hash, reservation_expires_at) "
                    "WHERE status = 'visit_booked' AND cancelled_at IS NULL AND source_ip_hash IS NOT NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (18, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_nineteen = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 19"
            ).fetchone()
            if not migration_nineteen:
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                if "owner_id" not in resident_columns:
                    connection.execute("ALTER TABLE residents ADD COLUMN owner_id TEXT REFERENCES staff(id)")
                connection.execute(
                    "UPDATE residents SET owner_id = ("
                    "SELECT hostel.owner_id FROM rooms room "
                    "JOIN floors floor ON floor.id = room.floor_id "
                    "JOIN hostels hostel ON hostel.id = floor.hostel_id "
                    "WHERE room.id = residents.room_id) WHERE owner_id IS NULL"
                )
                missing_resident_owners = connection.execute(
                    "SELECT COUNT(*) FROM residents WHERE owner_id IS NULL"
                ).fetchone()[0]
                if missing_resident_owners:
                    raise RuntimeError("Cannot assign tenant owners to all existing residents.")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS active_resident_owner_joining_order "
                    "ON residents(owner_id, joining_date DESC, created_at DESC, id DESC) "
                    "WHERE checked_out_at IS NULL"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS active_resident_owner_room "
                    "ON residents(owner_id, room_id, bed_number) WHERE checked_out_at IS NULL"
                )
                connection.execute(
                    "CREATE TRIGGER IF NOT EXISTS resident_owner_id_required_insert "
                    "BEFORE INSERT ON residents WHEN NEW.owner_id IS NULL "
                    "BEGIN SELECT RAISE(ABORT, 'residents.owner_id is required'); END"
                )
                connection.execute(
                    "CREATE TRIGGER IF NOT EXISTS resident_owner_id_required_update "
                    "BEFORE UPDATE OF owner_id ON residents WHEN NEW.owner_id IS NULL "
                    "BEGIN SELECT RAISE(ABORT, 'residents.owner_id is required'); END"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (19, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 20"
            ).fetchone()
            if not migration_twenty:
                charge_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(room_type_charges)").fetchall()
                }
                connection.execute("DROP TABLE IF EXISTS room_type_charges_new")
                connection.execute(
                    "CREATE TABLE room_type_charges_new ("
                    "hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                    "floor_type TEXT NOT NULL DEFAULT 'standard' "
                    "CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse')), "
                    "share_count INTEGER NOT NULL CHECK (share_count BETWEEN 1 AND 20), "
                    "ac_type TEXT NOT NULL DEFAULT 'non_ac' CHECK (ac_type IN ('ac', 'non_ac')), "
                    "monthly_rent_paise INTEGER NOT NULL CHECK (monthly_rent_paise >= 0), "
                    "updated_at TEXT NOT NULL, "
                    "PRIMARY KEY (hostel_id, floor_type, share_count, ac_type))"
                )
                if "floor_type" in charge_columns:
                    connection.execute(
                        "INSERT INTO room_type_charges_new "
                        "(hostel_id, floor_type, share_count, ac_type, monthly_rent_paise, updated_at) "
                        "SELECT hostel_id, floor_type, share_count, ac_type, monthly_rent_paise, updated_at "
                        "FROM room_type_charges"
                    )
                else:
                    connection.execute(
                        "INSERT INTO room_type_charges_new "
                        "(hostel_id, floor_type, share_count, ac_type, monthly_rent_paise, updated_at) "
                        "SELECT charge.hostel_id, floor_types.floor_type, charge.share_count, charge.ac_type, "
                        "charge.monthly_rent_paise, charge.updated_at FROM room_type_charges charge "
                        "CROSS JOIN (SELECT 'basement' AS floor_type UNION ALL SELECT 'ground' "
                        "UNION ALL SELECT 'standard' UNION ALL SELECT 'penthouse') floor_types"
                    )
                connection.execute("DROP TABLE room_type_charges")
                connection.execute("ALTER TABLE room_type_charges_new RENAME TO room_type_charges")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (20, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_one = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 21"
            ).fetchone()
            if not migration_twenty_one:
                connection.execute("DROP TABLE IF EXISTS resident_roster_imports_new")
                connection.execute(
                    "CREATE TABLE resident_roster_imports_new ("
                    "id TEXT PRIMARY KEY, "
                    "hostel_id TEXT NOT NULL REFERENCES hostels(id), "
                    "imported_by TEXT NOT NULL REFERENCES staff(id), "
                    "imported_at TEXT NOT NULL, "
                    "imported_count INTEGER NOT NULL CHECK (imported_count > 0))"
                )
                connection.execute(
                    "INSERT INTO resident_roster_imports_new "
                    "(id, hostel_id, imported_by, imported_at, imported_count) "
                    "SELECT id, hostel_id, imported_by, imported_at, imported_count "
                    "FROM resident_roster_imports"
                )
                connection.execute("DROP TABLE resident_roster_imports")
                connection.execute(
                    "ALTER TABLE resident_roster_imports_new RENAME TO resident_roster_imports"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (21, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_two = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 22"
            ).fetchone()
            if not migration_twenty_two:
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                if "next_rent_charge_date" not in resident_columns:
                    connection.execute("ALTER TABLE residents ADD COLUMN next_rent_charge_date TEXT")
                _migrate_accounting_history(connection)
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (22, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_three = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 23"
            ).fetchone()
            if not migration_twenty_three:
                connection.execute(
                    "CREATE TABLE floors_new ("
                    "id TEXT PRIMARY KEY, hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                    "floor_number INTEGER NOT NULL CHECK (floor_number BETWEEN 1 AND 99), "
                    "floor_type TEXT NOT NULL DEFAULT 'standard' "
                    "CHECK (floor_type IN ('basement', 'ground', 'standard', 'penthouse')), "
                    "active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)), created_at TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO floors_new (id, hostel_id, floor_number, floor_type, active, created_at) "
                    "SELECT id, hostel_id, floor_number, floor_type, active, created_at FROM floors"
                )
                connection.execute(
                    "CREATE TABLE rooms_new ("
                    "id TEXT PRIMARY KEY, floor_id TEXT NOT NULL REFERENCES floors(id) ON DELETE CASCADE, "
                    "room_number TEXT NOT NULL, share_count INTEGER NOT NULL CHECK (share_count BETWEEN 1 AND 20), "
                    "ac_type TEXT NOT NULL DEFAULT 'non_ac' CHECK (ac_type IN ('ac', 'non_ac')), "
                    "monthly_rent_paise INTEGER NOT NULL DEFAULT 0 CHECK (monthly_rent_paise >= 0), "
                    "active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)), created_at TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO rooms_new "
                    "(id, floor_id, room_number, share_count, ac_type, monthly_rent_paise, active, created_at) "
                    "SELECT id, floor_id, room_number, share_count, ac_type, monthly_rent_paise, active, created_at "
                    "FROM rooms"
                )
                connection.execute("DROP TABLE rooms")
                connection.execute("DROP TABLE floors")
                connection.execute("ALTER TABLE floors_new RENAME TO floors")
                connection.execute("ALTER TABLE rooms_new RENAME TO rooms")
                connection.execute(
                    "CREATE UNIQUE INDEX active_floor_number ON floors(hostel_id, floor_number) "
                    "WHERE CAST(active AS TEXT) IN ('1', 'true')"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX active_room_number ON rooms(floor_id, room_number) WHERE active = 1"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (23, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_four = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 24"
            ).fetchone()
            if not migration_twenty_four:
                staff_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()
                }
                if "client_name_ciphertext" not in staff_columns:
                    connection.execute("ALTER TABLE staff ADD COLUMN client_name_ciphertext TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (24, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_five = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 25"
            ).fetchone()
            if not migration_twenty_five:
                staff_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()
                }
                for column, definition in (
                    ("email_ciphertext", "TEXT"),
                    ("email_verified_at", "TEXT"),
                    ("password_reset_required", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if column not in staff_columns:
                        connection.execute(f"ALTER TABLE staff ADD COLUMN {column} {definition}")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (25, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_six = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 26"
            ).fetchone()
            if not migration_twenty_six:
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                if "monthly_rent_paise" not in resident_columns:
                    connection.execute(
                        "ALTER TABLE residents ADD COLUMN monthly_rent_paise INTEGER "
                        "CHECK (monthly_rent_paise IS NULL OR monthly_rent_paise >= 0)"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (26, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_seven = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 27"
            ).fetchone()
            if not migration_twenty_seven:
                staff_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()
                }
                if "email_hash" not in staff_columns:
                    connection.execute("ALTER TABLE staff ADD COLUMN email_hash TEXT")
                if "referral_code" not in staff_columns:
                    connection.execute("ALTER TABLE staff ADD COLUMN referral_code TEXT")
                _backfill_staff_email_hashes(connection)
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS staff_email_hash "
                    "ON staff(email_hash) WHERE email_hash IS NOT NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (27, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_eight = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 28"
            ).fetchone()
            if not migration_twenty_eight:
                staff_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()
                }
                if "owner_referral_code" not in staff_columns:
                    connection.execute("ALTER TABLE staff ADD COLUMN owner_referral_code TEXT")
                if "referred_by_owner_id" not in staff_columns:
                    connection.execute(
                        "ALTER TABLE staff ADD COLUMN referred_by_owner_id TEXT REFERENCES staff(id)"
                    )
                owners = connection.execute(
                    "SELECT id FROM staff WHERE role = 'admin' AND owner_referral_code IS NULL"
                ).fetchall()
                for owner in owners:
                    connection.execute(
                        "UPDATE staff SET owner_referral_code = ? WHERE id = ?",
                        (new_owner_referral_code(connection), owner["id"]),
                    )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS staff_owner_referral_code "
                    "ON staff(owner_referral_code) WHERE owner_referral_code IS NOT NULL"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (28, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_twenty_nine = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 29"
            ).fetchone()
            if not migration_twenty_nine:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS marketing_referral_codes ("
                    "id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                    "influencer_name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1 "
                    "CHECK (active IN (0, 1)), created_by TEXT NOT NULL REFERENCES platform_accounts(id), "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
                staff_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()
                }
                if "marketing_referral_code_id" not in staff_columns:
                    connection.execute(
                        "ALTER TABLE staff ADD COLUMN marketing_referral_code_id TEXT "
                        "REFERENCES marketing_referral_codes(id)"
                    )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS marketing_referral_code_active "
                    "ON marketing_referral_codes(active, created_at DESC)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (29, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_thirty = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 30"
            ).fetchone()
            if not migration_thirty:
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                if "planned_checkout_date" not in resident_columns:
                    connection.execute("ALTER TABLE residents ADD COLUMN planned_checkout_date TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (30, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_thirty_one = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 31"
            ).fetchone()
            if not migration_thirty_one:
                staff_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(staff)").fetchall()
                }
                if "subscription_required" not in staff_columns:
                    connection.execute(
                        "ALTER TABLE staff ADD COLUMN subscription_required INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (subscription_required IN (0, 1))"
                    )
                if "trial_started_at" not in staff_columns:
                    connection.execute("ALTER TABLE staff ADD COLUMN trial_started_at TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (31, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            migration_thirty_two = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 32"
            ).fetchone()
            if not migration_thirty_two:
                hostel_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()
                }
                for column, definition in (
                    ("public_listing", "INTEGER NOT NULL DEFAULT 0 CHECK (public_listing IN (0, 1))"),
                    ("latitude", "REAL"),
                    ("longitude", "REAL"),
                ):
                    if column not in hostel_columns:
                        connection.execute(f"ALTER TABLE hostels ADD COLUMN {column} {definition}")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS public_hostel_listing ON hostels(public_listing, active, name)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (32, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 33"
            ).fetchone():
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (33, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 34"
            ).fetchone():
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                for column in ("resident_email_ciphertext", "resident_email_hash"):
                    if column not in resident_columns:
                        connection.execute(f"ALTER TABLE residents ADD COLUMN {column} TEXT")
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS active_resident_email_hash "
                    "ON residents(resident_email_hash) "
                    "WHERE checked_out_at IS NULL AND resident_email_hash IS NOT NULL"
                )
                connection.execute("DROP TABLE IF EXISTS resident_login_rate_limits")
                connection.execute(
                    "CREATE TABLE resident_login_rate_limits ("
                    "scope TEXT NOT NULL CHECK (scope IN ('ip', 'email')), "
                    "subject_hash TEXT NOT NULL, window_start TEXT NOT NULL, "
                    "request_count INTEGER NOT NULL CHECK (request_count > 0), "
                    "PRIMARY KEY (scope, subject_hash, window_start))"
                )
                connection.execute(
                    "CREATE INDEX resident_login_rate_limit_window "
                    "ON resident_login_rate_limits(window_start)"
                )
                connection.execute(
                    "UPDATE resident_login_challenges SET consumed_at = ? WHERE consumed_at IS NULL",
                    (datetime.now(timezone.utc).isoformat(),),
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (34, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 35"
            ).fetchone():
                hostel_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()
                }
                if "terms_text" not in hostel_columns:
                    connection.execute("ALTER TABLE hostels ADD COLUMN terms_text TEXT")
                if "terms_version" not in hostel_columns:
                    connection.execute(
                        "ALTER TABLE hostels ADD COLUMN terms_version INTEGER NOT NULL DEFAULT 1"
                    )
                application_columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(registration_applications)").fetchall()
                }
                if "terms_accepted_text" not in application_columns:
                    connection.execute("ALTER TABLE registration_applications ADD COLUMN terms_accepted_text TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (35, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 36"
            ).fetchone():
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                for column in ("advance_amount_paise", "refundable_amount_paise"):
                    if column not in resident_columns:
                        connection.execute(
                            f"ALTER TABLE residents ADD COLUMN {column} "
                            f"INTEGER NOT NULL DEFAULT 0 CHECK ({column} >= 0)"
                        )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (36, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 37"
            ).fetchone():
                for table in ("residents", "registration_applications"):
                    columns = {
                        row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                    }
                    for column in ("contact_email_ciphertext", "family_member_name_ciphertext"):
                        if column not in columns:
                            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (37, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 38"
            ).fetchone():
                connection.execute(
                    "CREATE TABLE resident_account_entries_v38 ("
                    "id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, "
                    "resident_ref TEXT NOT NULL, resident_id TEXT REFERENCES residents(id) ON DELETE SET NULL, "
                    "hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                    "entry_type TEXT NOT NULL CHECK (entry_type IN "
                    "('charge', 'payment', 'refund', 'adjustment', 'opening_balance')), "
                    "amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0), "
                    "balance_delta_paise INTEGER NOT NULL, effective_date TEXT NOT NULL, "
                    "billing_period TEXT NOT NULL, resident_name_ciphertext TEXT NOT NULL, "
                    "resident_mobile_ciphertext TEXT NOT NULL, floor_number INTEGER NOT NULL, "
                    "room_number TEXT NOT NULL, bed_number INTEGER NOT NULL, payment_due_date TEXT NOT NULL, "
                    "description TEXT NOT NULL, created_by TEXT REFERENCES staff(id) ON DELETE SET NULL, "
                    "created_at TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO resident_account_entries_v38 "
                    "(id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
                    "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
                    "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
                    "description, created_by, created_at) "
                    "SELECT id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
                    "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
                    "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
                    "description, created_by, created_at FROM resident_account_entries"
                )
                connection.execute("DROP TABLE resident_account_entries")
                connection.execute(
                    "ALTER TABLE resident_account_entries_v38 RENAME TO resident_account_entries"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS resident_account_hostel_date "
                    "ON resident_account_entries(hostel_id, effective_date, resident_ref)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS resident_account_resident_date "
                    "ON resident_account_entries(resident_ref, effective_date)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS resident_account_created_at "
                    "ON resident_account_entries(created_at)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (38, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 39"
            ).fetchone():
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS hostel_photos ("
                    "id TEXT PRIMARY KEY, hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
                    "encrypted_path TEXT NOT NULL UNIQUE, "
                    "media_type TEXT NOT NULL CHECK (media_type IN ('image/jpeg', 'image/png', 'image/webp')), "
                    "size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760), "
                    "created_at TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS hostel_photos_order "
                    "ON hostel_photos(hostel_id, created_at, id)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (39, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 40"
            ).fetchone():
                resident_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
                }
                if "password_hash" not in resident_columns:
                    connection.execute("ALTER TABLE residents ADD COLUMN password_hash TEXT")
                session_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(resident_login_sessions)").fetchall()
                }
                if "authentication_method" not in session_columns:
                    connection.execute(
                        "ALTER TABLE resident_login_sessions ADD COLUMN authentication_method "
                        "TEXT NOT NULL DEFAULT 'email_code' "
                        "CHECK (authentication_method IN ('email_code', 'password'))"
                    )
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (40, ?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS resident_retention_checkout "
                "ON residents(checked_out_at, retention_purging_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS registration_pending_retention "
                "ON registration_applications(status, submitted_at, retention_purging_at)"
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")


def write_audit(
    connection: sqlite3.Connection,
    staff_id: str | None,
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    details: dict[str, object] | None = None,
) -> None:
    connection.execute(
        "INSERT INTO audit_log (staff_id, action, entity_type, entity_id, details_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            staff_id,
            action,
            entity_type,
            entity_id,
            json.dumps(details or {}, separators=(",", ":")),
            datetime.now(timezone.utc).isoformat(),
        ),
    )